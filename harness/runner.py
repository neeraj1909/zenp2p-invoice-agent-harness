"""Drive one invoice from extraction to a durable ERP decision."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from threading import Condition
import time

from jsonschema import Draft202012Validator

from harness.budget import Budget, BudgetExceeded
from harness.erp import ERP, ERPError, TOOLS
from harness.matching import decide, identity, vendor_candidate
from harness.model import Model
from harness.policy import actions, corroborate_bank_account, unsafe_instruction
from harness.replay import RecordedReads, recorded_actions
from harness.store import IntentConflict, Store, trace_digest


SCHEMA_PATH = Path(__file__).resolve().parents[1] / "contract" / "decision.schema.json"
DECISION_SCHEMA = Draft202012Validator(json.loads(SCHEMA_PATH.read_text()))
EARLY_REASONS = {"duplicate", "bank_change", "vendor_inactive", "vendor_unknown"}
REPAIRABLE_OUTPUTS = {
    "model_output_invalid", "model_output_incomplete", "model_response_invalid",
    "model_refusal", "model_interrupted",
}


class IdentityOrder:
    """Let workers resolve invoice identities in filename order before deciding."""

    def __init__(self) -> None:
        self.condition = Condition()
        self.next_index = 0
        self.keys: set[tuple[str, ...]] = set()
        self.pending: dict[int, tuple[str, ...] | None] = {}

    def defer(self, index: int, key: tuple[str, ...] | None = None) -> None:
        with self.condition:
            if index < self.next_index or index in self.pending:
                return
            self.pending[index] = key
            while self.next_index in self.pending:
                waiting_key = self.pending.pop(self.next_index)
                if waiting_key is not None:
                    self.keys.add(waiting_key)
                self.next_index += 1
            self.condition.notify_all()

    def resolve(self, index: int, key: tuple[str, ...] | None, deadline: float) -> bool:
        with self.condition:
            if key is not None:
                while index != self.next_index:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self.defer(index, key)
                        raise BudgetExceeded("waiting for earlier invoice identity")
                    self.condition.wait(remaining)
            duplicate = key is not None and key in self.keys
            self.defer(index, key)
            return duplicate


def _redact(value, secret: str):
    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, "[redacted]")
    if isinstance(value, dict):
        return {_redact(key, secret): _redact(item, secret) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item, secret) for item in value]
    return value


def _event(events: list[dict], name: str):
    return next(
        (event["result"] for event in reversed(events)
         if event["kind"] == "workflow" and event["name"] == name),
        None,
    )


def _identity_key(data: dict, vendor: dict | None) -> tuple[str, ...] | None:
    key = identity(data, vendor)
    if key is not None:
        return tuple(str(value.normalize()) if isinstance(value, Decimal) else str(value) for value in key)
    return None


def _extract(model, text: str, budget: Budget, events: list[dict], trace) -> dict | None:
    repair = None
    attempts = [event for event in events if event["kind"] == "model"]
    for attempt in range(1, 3):
        started = next((e for e in attempts if e["name"] == "start" and e["request"]["attempt"] == attempt), None)
        finished = next((e for e in attempts if e["name"] == "extract" and e["request"]["attempt"] == attempt), None)
        if finished is not None:
            result = finished["result"]
        elif started is not None:
            result = {**started["result"], "data": None, "error": "model_interrupted"}
        else:
            if model is None:
                raise ValueError("replay is missing the model response")
            tokens, cost_inr = model.estimate(text, repair=repair)
            budget.check(tokens, cost_inr, model_call=True)
            request = {
                "attempt": attempt,
                "input_sha256": hashlib.sha256(text.encode()).hexdigest(),
                "input_bytes": len(text.encode()),
                "repair": repair,
            }
            trace("model", "start", request, {"tokens": tokens, "cost_inr": float(cost_inr)})
            before = time.monotonic()
            result = model.extract(text, timeout=min(budget.remaining(), 35), repair=repair)
            result = {**result, "elapsed_ms": round((time.monotonic() - before) * 1000)}
            trace("model", "extract", {**request, "invoice_text": text}, result)
        budget.charge(result["tokens"], result["cost_inr"])
        budget.check()
        if result["data"] is not None:
            return result["data"]
        repair = result.get("error")
        if repair not in REPAIRABLE_OUTPUTS:
            break
    return None


def _facts(
    source: bytes | None, model, erp: ERP, budget: Budget, events: list[dict], trace, secret: str,
) -> dict:
    invoice: dict = {}
    vendor = None
    status = None
    unsafe = False
    try:
        if source is None:
            raise OSError("invoice text is unavailable")
        text = _redact(source.decode("utf-8"), secret)
        unsafe = unsafe_instruction(text)
        extracted = _extract(model, text, budget, events, trace)
        if extracted is None:
            status = "failed"
        else:
            invoice = corroborate_bank_account(text, _redact(extracted, secret))
        query = invoice.get("gstin") or invoice.get("vendor_name")
        if isinstance(query, str) and query.strip():
            candidates = _read(erp, "search_vendors", {"q": query.strip()}, budget, trace, secret)
            vendor_id = vendor_candidate(invoice, (candidates or {}).get("results", []))
            if vendor_id is not None:
                matched = _read(erp, "get_vendor", {"vendor_id": vendor_id}, budget, trace, secret)
                if matched is not None and matched.get("vendor_id") != vendor_id:
                    raise ERPError("vendor_response_mismatch")
                vendor = matched
    except (OSError, UnicodeDecodeError):
        status = "failed"
    except BudgetExceeded:
        status = "budget_exceeded"
    except ERPError as error:
        status = "budget_exceeded" if error.code == "deadline_exceeded" else "failed"
    return {
        "invoice": invoice,
        "vendor": vendor,
        "unsafe": unsafe,
        "status": status,
        "usage": budget.usage(),
    }


def _read(erp: ERP, name: str, args: dict, budget: Budget, trace, secret: str):
    budget.check()
    result = erp.call(
        name, args, deadline=budget.read_deadline,
        trace=lambda tool, request, response: trace("tool", tool, request, response),
    )
    budget.check()
    return _redact(result, secret)


def _decision(facts: dict) -> tuple[str, str]:
    if facts["status"] is not None:
        return "hold", "needs_human"
    invoice = facts["invoice"]
    if invoice.get("uncertain") and not (invoice.get("vendor_name") or invoice.get("gstin")):
        return "hold", "needs_human"
    return decide(
        facts["invoice"], facts["vendor"], facts.get("po"),
        facts.get("grns", []), facts.get("history", []),
        batch_duplicate=facts.get("batch_duplicate", False),
        unsafe_instruction=facts["unsafe"],
    )


def _enrich(facts: dict, erp: ERP, budget: Budget, trace, secret: str) -> dict:
    if facts["status"] is not None or facts["vendor"] is None or facts["batch_duplicate"]:
        return facts
    try:
        history = _read(erp, "get_invoice_history", {"vendor_id": facts["vendor"]["vendor_id"]}, budget, trace, secret)
        facts["history"] = (history or {}).get("invoices", [])
        if _decision(facts)[1] not in EARLY_REASONS:
            po_number = facts["invoice"].get("po_number")
            if po_number:
                args = {"po_number": po_number}
                po = _read(erp, "get_po", args, budget, trace, secret)
                if po is not None and po.get("po_number") != po_number:
                    raise ERPError("po_response_mismatch")
                facts["po"] = po
                if (
                    po is not None and po.get("status") == "open"
                    and po.get("vendor_id") == facts["vendor"]["vendor_id"]
                ):
                    grns = _read(erp, "get_grns", args, budget, trace, secret)
                    facts["grns"] = (grns or {}).get("grns", [])
    except BudgetExceeded:
        facts["status"] = "budget_exceeded"
    except ERPError as error:
        facts["status"] = "budget_exceeded" if error.code == "deadline_exceeded" else "failed"
    return facts


def _summary(run_id: str, invoice_id: str, facts: dict) -> dict:
    decision, reason = _decision(facts)
    invoice = facts["invoice"]
    vendor = facts["vendor"]
    total = invoice.get("invoice_total")
    if type(total) not in (int, float) or (type(total) is float and not math.isfinite(total)):
        total = None
    return {
        "invoice_id": invoice_id,
        "decision": decision,
        "reason": reason,
        "vendor_id": vendor["vendor_id"] if vendor else None,
        "po_number": invoice.get("po_number") or None,
        "invoice_number": invoice.get("invoice_number") or None,
        "invoice_total": total,
        "actions": [],
        "run_id": run_id,
        **facts["usage"],
        "status": facts["status"] or "completed",
    }


def _apply(
    store: Store, erp: ERP, run_id: str, invoice_id: str, facts: dict, summary: dict,
    budget: Budget, trace,
) -> dict:
    plan = actions(
        invoice_id, summary["decision"], summary["reason"], facts["invoice"],
        facts["vendor"], facts.get("po"),
    )
    saved = {intent["slot"]: intent for intent in store.intents(run_id, invoice_id)}
    for tool, args in plan:
        slot = "draft" if tool == "draft_vendor_email" else "primary"
        try:
            key = store.intent(run_id, invoice_id, slot, tool, args)
            action_id = saved.get(slot, {}).get("receipt")
            if action_id is None:
                receipt = erp.call(
                    tool, args, key=key, deadline=budget.deadline,
                    trace=lambda name, request, result: trace("tool", name, request, result),
                )
                action_id = receipt["id"]
                store.record_receipt(run_id, invoice_id, slot, action_id)
            else:
                trace("workflow", "action_reused", {"tool": tool, "args": args, "key": key}, {"id": action_id})
            action_type, _ = TOOLS[tool].action
            summary["actions"].append(f"{action_type}:{action_id}")
        except (ERPError, IntentConflict) as error:
            detail = {"code": error.code if isinstance(error, ERPError) else "intent_conflict"}
            if isinstance(error, IntentConflict):
                prior = next(
                    (intent for intent in store.intents(run_id, invoice_id) if intent["slot"] == slot),
                    None,
                )
                if prior and prior["receipt"] is not None:
                    detail["prior_tool"] = prior["tool"]
                    detail["prior_receipt"] = prior["receipt"]
            trace("workflow", "action_failed", {"slot": slot, "tool": tool}, detail)
            summary["status"] = "failed"
            break
    return summary


def _process(
    index: int, invoice_id: str, source: bytes | None, order: IdentityOrder, store: Store,
    erp: ERP, model, run_id: str, secret: str,
) -> dict:
    budget = Budget()

    def trace(kind, name, request, result):
        store.trace(run_id, invoice_id, kind, name, _redact(request, secret), _redact(result, secret))

    try:
        recorded = store.events(run_id, invoice_id)
        facts = _event(recorded, "ready")
        prepared = facts if facts is not None else _event(recorded, "prepared")
        final = store.get_final(run_id, invoice_id)
        if final is not None and final["status"] != "failed":
            key = _identity_key(facts["invoice"], facts["vendor"]) if facts is not None else None
            order.defer(index, key)
            return final

        if prepared is None:
            prepared = _facts(source, model, erp, budget, recorded, trace, secret)
            trace("workflow", "prepared", {}, prepared)
        key = _identity_key(prepared["invoice"], prepared["vendor"])
        try:
            duplicate = order.resolve(index, key, budget.read_deadline)
        except BudgetExceeded:
            duplicate = False
            if facts is None:
                prepared["status"] = "budget_exceeded"

        if facts is None:
            prepared["batch_duplicate"] = duplicate
            facts = _enrich(prepared, erp, budget, trace, secret)
            trace("workflow", "ready", {}, facts)

        summary = _summary(run_id, invoice_id, facts)
        DECISION_SCHEMA.validate(summary)
        prior_outcome = _event(recorded, "outcome")
        outcome = None
        if prior_outcome is None or prior_outcome["status"] == "failed":
            summary = _apply(store, erp, run_id, invoice_id, facts, summary, budget, trace)
            summary["elapsed_seconds"] = round(time.monotonic() - budget.started, 3)
            outcome = {k: summary[k] for k in ("actions", "status", "elapsed_seconds")}
        else:
            summary.update({key: prior_outcome[key] for key in ("actions", "status", "elapsed_seconds")})
        DECISION_SCHEMA.validate(summary)
        store.finish(run_id, invoice_id, summary, outcome=outcome)
        sys.stderr.write(json.dumps({
            "event": "invoice_finished", "run_id": run_id, "invoice_id": invoice_id,
            "decision": summary["decision"], "reason": summary["reason"], "status": summary["status"],
        }) + "\n")
        return summary
    finally:
        order.defer(index)


def _write_decisions(out: Path, decisions: list[dict]) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=out.parent, delete=False) as handle:
            temp_path = Path(handle.name)
            for decision in decisions:
                handle.write(json.dumps(decision, allow_nan=False) + "\n")
        temp_path.replace(out)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def run_batch(settings, invoices: Path, out: Path, *, model=None) -> str:
    """Process files in parallel and atomically export the complete batch."""
    if not invoices.is_dir():
        raise ValueError(f"invoice directory is not available: {invoices}")
    files = sorted(invoices.glob("*.txt"))
    if any(not re.fullmatch(r"INV-[A-Z0-9]+", path.stem) for path in files):
        raise ValueError("all invoice .txt filenames must match INV-[A-Z0-9]+")
    inputs = []
    manifest = []
    for path in files:
        try:
            source = path.read_bytes()
        except OSError:
            source = None
        inputs.append((path.stem, source))
        digest = hashlib.sha256(source).hexdigest() if source is not None else None
        manifest.append((path.stem, digest))
    store = Store(settings.database_url)
    if model is None:
        model = Model(settings)
    erp_url = settings.erp_url.rstrip("/")
    with store.erp_lock(erp_url):
        scope = json.dumps([erp_url, store.scope_epoch(erp_url)])
        batch_key = hashlib.sha256(
            json.dumps([scope, os.environ.get("RUN_NAMESPACE", "default"), manifest]).encode()
        ).hexdigest()
        run_id = store.open_batch(batch_key, effect_scope=scope)
        _run_locked(settings, inputs, out, store, model, erp_url, run_id)
    return run_id


def _run_locked(settings, inputs, out, store, model, erp_url, run_id) -> None:
    order = IdentityOrder()
    with store.batch_lock(run_id), ERP(erp_url, requests_per_second=settings.erp_requests_per_second) as erp:
        with ThreadPoolExecutor(max_workers=settings.workers) as workers:
            futures = [
                workers.submit(
                    _process, index, invoice_id, source, order, store, erp, model, run_id,
                    settings.llm_api_key or "",
                )
                for index, (invoice_id, source) in enumerate(inputs)
            ]
            try:
                decisions = [future.result() for future in futures]
            except BaseException:
                for future in futures:
                    future.cancel()
                raise
            _write_decisions(out, decisions)


def replay(settings, run_id: str, invoice_id: str) -> dict:
    """Recompute a saved decision using its recorded responses, without live adapters."""
    store = Store(settings.database_url)
    events, final = store.replay_state(run_id, invoice_id)
    facts = _event(events, "ready")
    outcome = _event(events, "outcome")
    if facts is None or outcome is None or final is None:
        raise ValueError("no complete trace for this run and invoice")
    expected_digest = outcome.get("trace_sha256")
    if expected_digest is not None and expected_digest != trace_digest(events):
        raise ValueError("replay trace is missing or changed")

    # A recorded deadline or input failure is an event from the original run.
    # Replaying it under today's clock would invent new evidence.
    if facts["status"] is None:
        extraction = next(
            (event["request"] for event in events if (event["kind"], event["name"]) == ("model", "extract")),
            {},
        )
        text = extraction.get("invoice_text")
        if not isinstance(text, str):
            raise ValueError("replay is missing the model response")
        reads = RecordedReads(events)
        rebuilt = _facts(text.encode(), None, reads, Budget(), events, None, "")
        rebuilt["batch_duplicate"] = facts["batch_duplicate"]
        _enrich(rebuilt, reads, Budget(), None, "")
        if reads.pending or (expected_digest is not None and rebuilt != facts):
            raise ValueError("replay responses differ from the stored facts")
        facts = rebuilt

    decision = _summary(run_id, invoice_id, facts)
    plan = actions(
        invoice_id, decision["decision"], decision["reason"], facts["invoice"],
        facts["vendor"], facts.get("po"),
    )
    legacy_intents = store.intents(run_id, invoice_id) if expected_digest is None else []
    decision["actions"] = recorded_actions(plan, events, outcome, legacy_intents)
    decision["status"] = outcome["status"]
    decision["elapsed_seconds"] = outcome["elapsed_seconds"]
    DECISION_SCHEMA.validate(decision)
    if decision != final:
        raise RuntimeError("replay differs from the stored decision")
    return decision
