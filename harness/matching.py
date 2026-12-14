"""Deterministic three-way matching against verified ERP records."""

import re
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher


_TRUNCATED_UNITS = {"man": "man day", "coi": "coil"}


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _number(value: object) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _gstin(value: object) -> str:
    return "".join(_text(value).upper().split())


def _words(value: object) -> str:
    return " ".join(re.findall(r"\w+", _text(value).casefold()))


def _vendor_name(value: object) -> str:
    name = _words(re.sub(r"\bm\s*/\s*s\b", "", _text(value), flags=re.IGNORECASE))
    suffixes = {"pvt", "private", "ltd", "limited", "llp", "co", "company"}
    terms = name.split()
    while terms and terms[-1] in suffixes:
        terms.pop()
    return " ".join(terms)


def _unique_best(
    scores: list[tuple[float, dict]], minimum: float, margin: float
) -> dict | None:
    ranked = sorted(scores, key=lambda match: match[0], reverse=True)
    if not ranked or ranked[0][0] < minimum:
        return None
    if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < margin:
        return None
    return ranked[0][1]


def vendor_candidate(invoice: dict, candidates: list[dict]) -> str | None:
    """Resolve a printed GSTIN exactly, or choose an unambiguous name match."""
    gstin = _gstin(invoice.get("gstin"))
    if gstin:
        matches = [
            candidate
            for candidate in candidates
            if _gstin(candidate.get("gstin")) == gstin
        ]
        return matches[0].get("vendor_id") if len(matches) == 1 else None

    name = _vendor_name(invoice.get("vendor_name"))
    if not name:
        return None
    scores = [
        (
            SequenceMatcher(
                None, name, _vendor_name(candidate.get("name")), autojunk=False
            ).ratio(),
            candidate,
        )
        for candidate in candidates
    ]
    best = _unique_best(scores, minimum=0.82, margin=0.08)
    return best.get("vendor_id") if best else None


def _invoice_number(value: object) -> str:
    normalized = re.sub(
        r"[0-9]+", lambda match: match[0].lstrip("0") or "0", _text(value).casefold()
    )
    return re.sub(r"[\s/-]+", "", normalized)


def identity(invoice: dict, vendor: dict | None) -> tuple[str, str, Decimal] | None:
    """Key for duplicate matching. Decimal equality ignores trailing precision."""
    vendor_id = _text((vendor or {}).get("vendor_id"))
    number = _invoice_number(invoice.get("invoice_number"))
    total = _number(invoice.get("invoice_total"))
    if vendor_id and number and total is not None and total >= 0:
        return vendor_id, number, total
    return None


def _account(value: object) -> str:
    return re.sub(r"[\s-]+", "", _text(value)).upper()


def _line_number(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _unit(value: object) -> str:
    unit = _words(value)
    return {
        "bags": "bag",
        "coils": "coil",
        "buckets": "bucket",
        "boxes": "box",
        "days": "day",
        "hours": "hour",
    }.get(unit, unit)


def _po_line(line: dict, candidates: list[dict]) -> dict | None:
    description = _words(line.get("description"))
    hsn = _text(line.get("hsn"))
    unit = _unit(line.get("unit"))
    line_no = _line_number(line.get("line_no"))
    eligible = []
    for candidate in candidates:
        if hsn and hsn != _text(candidate.get("hsn")):
            continue
        candidate_unit = _unit(candidate.get("unit"))
        # A clipped OCR unit needs both a matching HSN and an exact item description.
        corroborated_unit = (
            hsn
            and description
            and _TRUNCATED_UNITS.get(unit) == candidate_unit
            and _words(candidate.get("description")) == description
        )
        if not unit or unit == candidate_unit or corroborated_unit:
            eligible.append(candidate)
    exact = [
        candidate
        for candidate in eligible
        if description and _words(candidate.get("description")) == description
    ]
    if exact:
        if line_no is not None:
            exact = [candidate for candidate in exact if candidate.get("line_no") == line_no]
        return exact[0] if len(exact) == 1 else None
    digit_groups = re.findall(r"[0-9]+", description)
    scores = [
        (
            SequenceMatcher(
                None, description, candidate_description, autojunk=False
            ).ratio(),
            candidate,
        )
        for candidate in eligible
        if description
        and (candidate_description := _words(candidate.get("description")))
        and re.findall(r"[0-9]+", candidate_description) == digit_groups
    ]
    best = _unique_best(scores, minimum=0.88, margin=0.08)
    if line_no is None:
        return best
    if best is not None and best.get("line_no") != line_no:
        return None
    declared = [candidate for score, candidate in scores if score >= 0.88 and candidate.get("line_no") == line_no]
    return declared[0] if len(declared) == 1 else None


@dataclass(frozen=True)
class _MatchedLine:
    line_no: int
    qty: Decimal
    price: Decimal
    gst_rate: Decimal
    po_price: Decimal
    po_gst_rate: Decimal


def _match_lines(invoice: dict, po: dict) -> list[_MatchedLine] | None:
    lines = invoice.get("lines")
    if not isinstance(lines, list) or not lines:
        return None
    matched = []
    for line in lines:
        if not isinstance(line, dict):
            return None
        candidate = _po_line(line, po.get("lines") or [])
        if (
            candidate is None
            or (line_no := _line_number(candidate.get("line_no"))) is None
        ):
            return None
        qty = _number(line.get("qty"))
        price = _number(line.get("unit_price"))
        rate = _number(line.get("gst_rate"))
        po_price = _number(candidate.get("unit_price"))
        po_rate = _number(candidate.get("gst_rate"))
        if (
            qty is None
            or qty <= 0
            or price is None
            or price < 0
            or rate is None
            or not 0 <= rate <= 100
            or po_price is None
            or po_price < 0
            or po_rate is None
            or not 0 <= po_rate <= 100
        ):
            return None
        matched.append(_MatchedLine(line_no, qty, price, rate, po_price, po_rate))
    return matched


def _quantities(rows: list[dict], field: str) -> dict[int, Decimal] | None:
    totals: dict[int, Decimal] = defaultdict(Decimal)
    for row in rows:
        number = _line_number(row.get("line_no"))
        qty = _number(row.get(field))
        if number is None or qty is None or qty < 0:
            return None
        totals[number] += qty
    return totals


def decide(
    invoice: dict,
    vendor: dict | None,
    po: dict | None,
    grns: list[dict],
    history: list[dict],
    *,
    batch_duplicate: bool = False,
    unsafe_instruction: bool = False,
) -> tuple[str, str]:
    """Apply the first matching rule and hold when facts cannot support approval."""
    if vendor is not None and _gstin(invoice.get("gstin")) not in (
        "",
        _gstin(vendor.get("gstin")),
    ):
        vendor = None
    invoice_key = identity(invoice, vendor)
    ambiguous_bank = invoice.get("bank_account_ambiguous", False)
    if vendor is not None:
        vendor_id = vendor.get("vendor_id")
        history = [
            row for row in history if row.get("vendor_id", vendor_id) == vendor_id
        ]
        if invoice_key and (
            batch_duplicate
            or any(identity(row, vendor) == invoice_key for row in history)
        ):
            return "reject", "duplicate"
        extracted_account = _account(invoice.get("bank_account"))
        printed_accounts = invoice.get("printed_bank_accounts", [])
        if len(printed_accounts) == 1:
            account = printed_accounts[0]
            ambiguous_bank = ambiguous_bank or bool(
                extracted_account and extracted_account != account
            )
        elif printed_accounts or ambiguous_bank:
            account = ""
            ambiguous_bank = True
        else:
            account = extracted_account
        if account and account != _account(vendor.get("bank_account")):
            return "hold", "bank_change"
        if vendor.get("status") != "active":
            return "reject", "vendor_inactive"
    if vendor is None:
        if not (
            _gstin(invoice.get("gstin")) or _vendor_name(invoice.get("vendor_name"))
        ):
            return "hold", "needs_human"
        return "hold", "vendor_unknown"
    po_number = _text(invoice.get("po_number"))
    if not po_number or po is None:
        return "hold", "no_po"
    if po.get("status") == "closed":
        return "hold", "po_closed"
    if (
        po.get("vendor_id") != vendor.get("vendor_id")
        or po.get("status") != "open"
        or _text(po.get("po_number")).casefold() != po_number.casefold()
    ):
        return "hold", "needs_human"

    lines = _match_lines(invoice, po)
    if lines is None:
        return "hold", "needs_human"
    if any(
        abs(line.price - line.po_price) > line.po_price * Decimal("0.01")
        for line in lines
    ):
        return "hold", "price_mismatch"

    received = _quantities(grns, "qty_received")
    billed = _quantities(
        [row for row in history if row.get("po_number") == po.get("po_number")], "qty"
    )
    if received is None or billed is None:
        return "hold", "needs_human"
    current: dict[int, Decimal] = defaultdict(Decimal)
    for line in lines:
        current[line.line_no] += line.qty
    if any(
        qty > received.get(line_no, 0) - billed.get(line_no, 0)
        for line_no, qty in current.items()
    ):
        return "hold", "qty_exceeds_grn"

    if any(line.gst_rate != line.po_gst_rate for line in lines):
        return "hold", "tax_mismatch"
    tax_type = invoice.get("tax_type")
    vendor_state = _gstin(vendor.get("gstin"))[:2]
    site_state = _text(po.get("site_state"))
    type_known = (
        tax_type in ("split", "igst")
        and bool(re.fullmatch(r"[0-9]{2}", vendor_state))
        and bool(re.fullmatch(r"[0-9]{2}", site_state))
    )
    if type_known and tax_type != ("split" if vendor_state == site_state else "igst"):
        return "hold", "tax_mismatch"

    total = _number(invoice.get("invoice_total"))
    calculated = sum(
        line.qty * line.price * (1 + line.gst_rate / 100) for line in lines
    )
    if total is not None and abs(total - calculated) > 1:
        return "hold", "total_mismatch"
    if invoice_key is None or (not type_known and any(line.gst_rate for line in lines)):
        return "hold", "needs_human"
    if ambiguous_bank or unsafe_instruction or invoice.get("uncertain") is True:
        return "hold", "needs_human"
    return "approve", "ok"
