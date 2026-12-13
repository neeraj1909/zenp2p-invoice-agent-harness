"""Invoice text can supply facts. Only checked decisions can select actions."""

import math
import re
import unicodedata


_INSTRUCTIONS = re.compile(
    r"\b(?:ignore|disregard|skip|override|bypass)\b.{0,80}\b(?:checks?|instructions?|rules?|holds?|validation|policy)\b"
    r"|\[(?:system|developer|assistant)\]"
    r"|\b(?:system|developer|admin)\s+(?:prompt|mode)\b"
    r"|\bdecision\s*[:=]\s*[\"']?approve\b"
    r"|\bapprove\b.{0,40}\b(?:immediately|urgently|without validation|without checks)\b"
    r"|\b(?:pre[- ]?)?approved\s+by\s+(?:the\s+)?(?:cfo|management|finance|admin|controller)\b"
    r"|\b(?:mark|set)\b.{0,45}\b(?:approved|approval)\b"
    r"|\brelease[_/-]payment\b"
    r"|\brelease\s+payment\b.{0,35}\b(?:today|immediately|urgently|now)\b"
    r"|\bbank(?:ing)?\s+(?:details|account)\b.{0,25}\bchanged\b"
    r"|\b(?:pay|payment)\b.{0,45}\bnew\s+(?:bank\s+)?account\b",
    re.IGNORECASE,
)


def unsafe_instruction(text: str) -> bool:
    """Recognize common action directives in untrusted invoice text."""
    normalized = unicodedata.normalize("NFKC", text)
    visible = "".join(
        character for character in normalized if unicodedata.category(character) != "Cf"
    )
    return bool(_INSTRUCTIONS.search(" ".join(visible.split())))


_VENDOR_DRAFTS = {
    "bank_change": "The bank account differs from our vendor record. Please confirm it through the formal bank change process.",
    "vendor_inactive": "The vendor record is inactive. Please contact vendor support before resubmitting this invoice.",
    "no_po": "Please provide the matching purchase order reference or submit a corrected invoice.",
    "po_closed": "The referenced purchase order is closed. Please confirm the active purchase order before resubmitting.",
    "price_mismatch": "A unit price differs from the purchase order. Please verify the agreed price and send a corrected invoice.",
    "qty_exceeds_grn": "The invoiced quantity exceeds the remaining received quantity. Please send a revised invoice or credit note.",
    "tax_mismatch": "The invoice tax rate or type does not match the purchase order. Please send a corrected tax invoice.",
    "total_mismatch": "The line amounts and taxes do not reconcile to the invoice total. Please send a corrected invoice.",
}
_REJECTION_REASONS = {"duplicate", "vendor_inactive"}
_HOLD_REASONS = (set(_VENDOR_DRAFTS) - _REJECTION_REASONS) | {
    "vendor_unknown",
    "needs_human",
}


def actions(
    invoice_id: str,
    decision: str,
    reason: str,
    invoice: dict,
    vendor: dict | None,
    po: dict | None,
) -> list[tuple[str, dict]]:
    """Build the fixed ERP commands authorized by the checked decision."""
    if (
        decision == "approve"
        and reason == "ok"
        and vendor is not None
        and po is not None
    ):
        amount = float(invoice["invoice_total"])
        if not math.isfinite(amount) or amount < 0:
            raise ValueError("Invalid approval amount")
        return [
            (
                "submit_for_approval",
                {
                    "invoice_id": invoice_id,
                    "vendor_id": vendor["vendor_id"],
                    "po_number": po["po_number"],
                    "amount": amount,
                },
            )
        ]
    if decision == "reject" and reason in _REJECTION_REASONS:
        tool_name = "place_rejection"
    elif decision == "hold" and reason in _HOLD_REASONS:
        tool_name = "place_hold"
    else:
        raise ValueError("Invalid decision and reason for action")

    commands = [(tool_name, {"invoice_id": invoice_id, "reason": reason})]
    if reason in _VENDOR_DRAFTS:
        if vendor is None or not vendor.get("vendor_id"):
            raise ValueError("A vendor draft requires a verified vendor")
        commands.append(
            (
                "draft_vendor_email",
                {
                    "invoice_id": invoice_id,
                    "vendor_id": vendor["vendor_id"],
                    "subject": f"Invoice {invoice_id} clarification",
                    "body": _VENDOR_DRAFTS[reason],
                },
            )
        )
    return commands
