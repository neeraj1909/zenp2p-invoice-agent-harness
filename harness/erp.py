"""The only HTTP operations available to the invoice harness."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import re
import time

import httpx
from jsonschema import Draft202012Validator

from harness.pacing import Pacer, PaceTimeout


_TEXT = {"type": "string", "minLength": 1, "pattern": r"\S"}
_INVOICE_ID = {"type": "string", "pattern": r"^INV-[A-Z0-9]+\Z"}
_VENDOR_ID = {"type": "string", "pattern": r"^V-[0-9]{3}\Z"}
_PO_NUMBER = {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z"}
_HOLD_REASON = {"enum": [
    "bank_change", "vendor_unknown", "no_po", "po_closed", "price_mismatch",
    "qty_exceeds_grn", "tax_mismatch", "total_mismatch", "needs_human",
]}
_REJECTION_REASON = {"enum": ["duplicate", "vendor_inactive"]}
_RETRYABLE_STATUSES = {429, 500, 502, 503, 504}
_MAX_ATTEMPTS = 7
_ATTEMPT_TIMEOUT = 3.0
_MAX_EXPONENTIAL_DELAY = 2.0
Trace = Callable[[str, dict, dict], None]


def _arguments(required: dict, optional: dict | None = None) -> Draft202012Validator:
    return Draft202012Validator({
        "type": "object",
        "properties": {**required, **(optional or {})},
        "required": list(required),
        "additionalProperties": False,
    })


@dataclass(frozen=True)
class Tool:
    method: str
    path: str
    description: str
    arguments: Draft202012Validator
    result_list: str | None = None
    action: tuple[str, str] | None = None


TOOLS = {
    "search_vendors": Tool(
        "GET", "/vendors", "Find candidate vendors by name or GSTIN.",
        _arguments({"q": _TEXT}), result_list="results",
    ),
    "get_vendor": Tool(
        "GET", "/vendors/{vendor_id}", "Look up a specific vendor.",
        _arguments({"vendor_id": _VENDOR_ID}),
    ),
    "get_po": Tool(
        "GET", "/pos/{po_number}", "Look up a purchase order and its lines.",
        _arguments({"po_number": _PO_NUMBER}),
    ),
    "get_grns": Tool(
        "GET", "/grns", "Look up goods receipts for a purchase order.",
        _arguments({"po_number": _PO_NUMBER}), result_list="grns",
    ),
    "get_invoice_history": Tool(
        "GET", "/invoices", "Read a vendor's prior invoices.",
        _arguments({"vendor_id": _VENDOR_ID}), result_list="invoices",
    ),
    "place_hold": Tool(
        "POST", "/holds", "Record a hold for human follow-up.",
        _arguments({"invoice_id": _INVOICE_ID, "reason": _HOLD_REASON}, {"note": _TEXT}),
        action=("hold", "H"),
    ),
    "place_rejection": Tool(
        "POST", "/rejections", "Record an invoice rejection.",
        _arguments({"invoice_id": _INVOICE_ID, "reason": _REJECTION_REASON}),
        action=("rejection", "R"),
    ),
    "submit_for_approval": Tool(
        "POST", "/approvals", "Queue an invoice for approval by a person.",
        _arguments({
            "invoice_id": _INVOICE_ID, "vendor_id": _VENDOR_ID, "po_number": _PO_NUMBER,
            "amount": {"type": "number", "minimum": 0},
        }),
        action=("approval", "A"),
    ),
    "draft_vendor_email": Tool(
        "POST", "/emails/drafts", "Save an unsent email to the vendor.",
        _arguments({
            "invoice_id": _INVOICE_ID, "vendor_id": _VENDOR_ID,
            "subject": _TEXT, "body": _TEXT,
        }),
        action=("email_draft", "E"),
    ),
}


class ERPError(RuntimeError):
    """A safe error code and whether an action may already have reached the ERP."""

    def __init__(
        self, code: str, *, status: int | None = None, retryable: bool = False,
        ambiguous: bool = False,
    ) -> None:
        self.code = code
        self.status = status
        self.retryable = retryable
        self.ambiguous = ambiguous
        super().__init__(code if status is None else f"{code} (HTTP {status})")


def _retry_after(value: str | None) -> float:
    if not value:
        return 0.0
    value = value.strip()
    if value.isascii() and value.isdigit():
        return min(float(value), 1e9)
    try:
        target = parsedate_to_datetime(value)
    except (ValueError, TypeError, OverflowError):
        return 0.0
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return max(0.0, (target - datetime.now(timezone.utc)).total_seconds())


def _decode_response(tool: Tool, response: httpx.Response) -> dict | None:
    status = response.status_code
    writing = tool.method == "POST"
    if status == 404 and not writing:
        return None
    if status not in ((200, 201) if writing else (200,)):
        raise ERPError(
            "http_error", status=status, retryable=status in _RETRYABLE_STATUSES,
            ambiguous=writing and 500 <= status < 600 and status != 503,
        )

    body = None
    try:
        body = response.json()
    except ValueError:
        pass
    if isinstance(body, dict):
        if tool.action:
            action_type, prefix = tool.action
            action_id = body.get("id")
            if (
                body.get("type") == action_type and isinstance(action_id, str)
                and re.fullmatch(rf"{prefix}-[0-9a-f]+", action_id)
            ):
                return body
        elif tool.result_list is None:
            return body
        else:
            items = body.get(tool.result_list)
            if isinstance(items, list) and all(isinstance(item, dict) for item in items):
                return body
    raise ERPError("invalid_response", status=status, retryable=writing, ambiguous=writing)


class ERP:
    def __init__(
        self, base_url: str, *, transport: httpx.BaseTransport | None = None,
        requests_per_second: int = 0,
    ) -> None:
        try:
            url = httpx.URL(base_url)
        except httpx.InvalidURL:
            raise ERPError("invalid_erp_url") from None
        if url.scheme not in {"http", "https"} or not url.host or (
            url.userinfo or url.query or url.fragment
        ):
            raise ERPError("invalid_erp_url")
        self._http = httpx.Client(
            base_url=url, transport=transport, follow_redirects=False, trust_env=False,
        )
        self._pacer = Pacer(1 / requests_per_second) if requests_per_second else None

    def __enter__(self) -> ERP:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def call(
        self, name: str, args: dict, *, deadline: float, key: str | None = None,
        trace: Trace | None = None,
    ) -> dict | None:
        tool = TOOLS.get(name) if isinstance(name, str) else None
        if tool is None:
            raise ERPError("unknown_tool")
        if not tool.arguments.is_valid(args):
            raise ERPError("invalid_arguments")
        if "amount" in args:
            amount = args["amount"]
            if type(amount) not in (int, float) or (type(amount) is float and not math.isfinite(amount)):
                raise ERPError("invalid_arguments")
        args = dict(args)
        writing = tool.method == "POST"
        if writing and (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", key)):
            raise ERPError("invalid_idempotency_key")
        params = None
        path = tool.path
        if not writing:
            if "{" in path:
                # Path arguments have already been restricted to ASCII identifiers.
                path = path.format(**args)
            else:
                params = {"po": args["po_number"]} if name == "get_grns" else args
        headers = {"Idempotency-Key": key} if writing else None
        last_error = None
        ambiguous = False

        for attempt in range(1, _MAX_ATTEMPTS + 1):
            if self._pacer is not None:
                try:
                    self._pacer.wait(deadline)
                except PaceTimeout:
                    raise ERPError("deadline_exceeded", ambiguous=ambiguous) from None
            started = time.monotonic()
            remaining = deadline - started
            if remaining <= 0:
                raise ERPError("deadline_exceeded", ambiguous=ambiguous) from None
            retry_after = 0.0
            try:
                dispatch_ns = time.monotonic_ns()
                response = self._http.request(
                    tool.method, path, params=params, headers=headers,
                    json=args if writing else None, timeout=min(_ATTEMPT_TIMEOUT, remaining),
                )
                body = _decode_response(tool, response)
            except ERPError as error:
                last_error = error
                retry_after = _retry_after(response.headers.get("Retry-After"))
            except httpx.TransportError as error:
                last_error = ERPError(
                    "timeout" if isinstance(error, httpx.TimeoutException) else "transport_error",
                    retryable=True, ambiguous=writing,
                )
            else:
                last_error = None

            elapsed_ms = round((time.monotonic() - started) * 1000)
            if last_error is None:
                result = {"status": response.status_code, "elapsed_ms": elapsed_ms, "body": body}
            else:
                ambiguous = ambiguous or last_error.ambiguous
                last_error.ambiguous = ambiguous
                result = {
                    "status": last_error.status, "elapsed_ms": elapsed_ms, "error": last_error.code,
                    "ambiguous": ambiguous, "retry_after_seconds": retry_after,
                }
            if trace:
                request = {
                    "method": tool.method, "path": path, "args": dict(args),
                    "attempt": attempt, "dispatch_ns": dispatch_ns,
                }
                if writing:
                    request["idempotency_key"] = key
                trace(name, request, result)
            if last_error is None:
                return body
            if not last_error.retryable or attempt == _MAX_ATTEMPTS:
                raise last_error from None
            delay = max(min(0.1 * 2 ** (attempt - 1), _MAX_EXPONENTIAL_DELAY), retry_after)
            if delay >= deadline - time.monotonic():
                raise ERPError("deadline_exceeded", status=last_error.status, ambiguous=ambiguous) from None
            time.sleep(delay)
