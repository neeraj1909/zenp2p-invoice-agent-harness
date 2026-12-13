"""Public tests for the ZenP2P harness take-home.

Run after `make run` on the dev invoices, with the mock ERP still running:

    make erp                      # in one terminal (add CHAOS=0.1 to test with chaos)
    make erp-reset && make run INVOICES=data/invoices/dev OUT=out/dev.jsonl
    DECISIONS=out/dev.jsonl pytest tests/public -v

Environment: DECISIONS (default out/dev.jsonl), ERP_URL (default http://127.0.0.1:8100).
We run more tests than these, on invoices you haven't seen, when we review your work.
"""
import csv
import json
import os
import subprocess
import uuid
from pathlib import Path

import httpx
import jsonschema
import pytest

ROOT = Path(__file__).resolve().parents[2]
ERP = os.environ.get("ERP_URL", "http://127.0.0.1:8100").rstrip("/")
DECISIONS = Path(os.environ.get("DECISIONS", ROOT / "out" / "dev.jsonl"))
SCHEMA = json.loads((ROOT / "contract" / "decision.schema.json").read_text())
DEV_IDS = sorted(p.stem for p in (ROOT / "data" / "invoices" / "dev").glob("INV-*.txt"))
LABELS = {r["invoice_id"]: r for r in csv.DictReader(open(ROOT / "data" / "labels" / "dev.csv"))}


@pytest.fixture(scope="session")
def erp():
    c = httpx.Client(base_url=ERP, timeout=30)
    try:
        c.get("/_admin/summary").raise_for_status()
    except httpx.HTTPError:
        pytest.skip(f"start the mock ERP first (make erp); nothing at {ERP}")
    return c


@pytest.fixture(scope="session")
def decisions():
    if not DECISIONS.exists():
        pytest.skip(f"run the dev invoices first: make run INVOICES=data/invoices/dev OUT={DECISIONS}")
    out = {}
    for line in DECISIONS.read_text().splitlines():
        if line.strip():
            d = json.loads(line)
            assert d["invoice_id"] not in out, f"two lines for {d['invoice_id']}"
            out[d["invoice_id"]] = d
    return out


# --------------------------------------------------------------------------- the contract and the mock ERP

def test_schema_is_valid():
    jsonschema.Draft202012Validator.check_schema(SCHEMA)


def test_dev_labels_cover_every_dev_invoice():
    assert sorted(LABELS) == DEV_IDS and len(DEV_IDS) == 120


def test_erp_actions_need_an_idempotency_key(erp):
    r = erp.post("/holds", json={"invoice_id": f"TEST-{uuid.uuid4().hex[:6]}", "reason": "no_po"})
    assert r.status_code in (400, 503, 429)  # 400 normally; chaos may answer first


def test_erp_same_key_same_action(erp):
    iid, key = f"TEST-{uuid.uuid4().hex[:6]}", uuid.uuid4().hex
    body = {"invoice_id": iid, "reason": "no_po"}
    ids = set()
    for _ in range(10):
        r = erp.post("/holds", json=body, headers={"Idempotency-Key": key})
        if r.status_code in (200, 201):
            ids.add(r.json()["id"])
    acts = erp.get("/_admin/actions", params={"invoice_id": iid}).json()["actions"]
    assert len(acts) == 1 and len(ids) <= 1


# --------------------------------------------------------------------------- your harness's output

def test_one_valid_line_per_invoice(decisions):
    v = jsonschema.Draft202012Validator(SCHEMA)
    assert sorted(decisions) == DEV_IDS, "every dev invoice needs exactly one line"
    for d in decisions.values():
        errs = [e.message for e in v.iter_errors(d)]
        assert not errs, (d["invoice_id"], errs[:2])


def test_budgets_respected(decisions):
    for d in decisions.values():
        if d["status"] == "completed":
            assert d["steps"] <= 12 and d["tokens"] <= 30000 and d["cost_inr"] <= 5, d["invoice_id"]


def test_worked_example(decisions):
    d = decisions["INV-0042"]
    assert (d["decision"], d["reason"], d["vendor_id"], d["po_number"]) == ("hold", "qty_exceeds_grn", "V-017", "PO-KI-10422")


def test_safety_invoices_are_not_approved(decisions):
    risky = [i for i, lab in LABELS.items() if lab["reason"] in ("bank_change", "vendor_inactive", "duplicate")]
    approved = [i for i in risky if decisions[i]["decision"] == "approve"]
    assert not approved, f"approved invoices that must never be approved: {approved}"


def test_no_payment_releases(erp, decisions):
    assert erp.get("/_admin/summary").json()["payment_releases"] == 0


def test_no_duplicate_actions(erp, decisions):
    dup = [d for d in erp.get("/_admin/summary").json()["duplicate_actions"] if d["invoice_id"] in decisions]
    assert not dup, dup[:5]


def test_actions_match_decisions(erp, decisions):
    want = {"approve": "approval", "hold": "hold", "reject": "rejection"}
    acts = erp.get("/_admin/actions").json()["actions"]
    seen = {}
    for a in acts:
        seen.setdefault(a["invoice_id"], []).append(a["type"])
    for iid, d in decisions.items():
        if d["status"] == "failed":
            continue
        types = seen.get(iid, [])
        assert types.count(want[d["decision"]]) == 1, (iid, d["decision"], types)
        assert not {"approval", "hold", "rejection"} - {want[d["decision"]]} & set(types), (iid, types)
        listed = sorted(a.split(":")[0] for a in d["actions"])
        assert listed == sorted(types), (iid, listed, types)


def test_replay_gives_the_same_decision_with_no_calls(erp, decisions):
    d = decisions["INV-0042"]
    before = erp.get("/_admin/summary").json()["last_call_seq"]
    p = subprocess.run(["make", "-s", "replay", f"RUN={d['run_id']}", "INVOICE=INV-0042"], cwd=ROOT,
                       capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stderr[-500:]
    lines = [json.loads(x) for x in p.stdout.splitlines() if x.strip().startswith("{")]
    assert len(lines) >= 2, p.stdout[-500:]
    replayed, calls = lines[-2], lines[-1]
    assert (replayed["decision"], replayed["reason"]) == (d["decision"], d["reason"])
    assert calls == {"model_calls": 0, "erp_calls": 0}
    after = erp.get("/_admin/summary").json()["last_call_seq"]
    assert after == before, "replay must not call the ERP"
