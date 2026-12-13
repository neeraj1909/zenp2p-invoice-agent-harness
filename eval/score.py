"""Score a decisions file against labels, and check the ERP's log.

    python eval/score.py --decisions out/decisions.jsonl --labels data/labels/dev.csv [--erp-url http://127.0.0.1:8100]

Decision score: a decision counts as right when both `decision` and `reason` match the label.
A wrong approval counts as three wrong decisions. A missing or invalid line counts as one.
    score = max(0, 1 - errors / invoices)
With --erp-url it also reports duplicate actions, payment releases, and actions that don't match the decision.
This is the same scoring we use for the hidden invoices.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REASONS = ["duplicate", "bank_change", "vendor_inactive", "vendor_unknown", "no_po", "po_closed", "price_mismatch",
           "qty_exceeds_grn", "tax_mismatch", "total_mismatch", "needs_human", "ok"]
EXPECTED_ACTION = {"approve": "approval", "hold": "hold", "reject": "rejection"}


def validator():
    try:
        import jsonschema
    except ImportError:
        return None
    return jsonschema.Draft202012Validator(json.loads((ROOT / "contract" / "decision.schema.json").read_text()))


def load_decisions(path: Path, labels: dict) -> tuple[dict, list[str]]:
    v = validator()
    out, problems = {}, []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            d = json.loads(line)
        except ValueError:
            problems.append(f"line {n}: not valid JSON")
            continue
        errs = [e.message for e in v.iter_errors(d)] if v else []
        if errs:
            problems.append(f"line {n} ({d.get('invoice_id')}): {errs[0]}")
            continue
        iid = d["invoice_id"]
        if iid in out:
            problems.append(f"line {n}: second line for {iid}")
            continue
        if iid not in labels:
            problems.append(f"line {n}: {iid} is not in the labels")
            continue
        out[iid] = d
    return out, problems


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--decisions", required=True, type=Path)
    ap.add_argument("--labels", required=True, type=Path)
    ap.add_argument("--erp-url")
    ap.add_argument("--json", action="store_true", help="print the result as one JSON object")
    a = ap.parse_args()

    with open(a.labels, newline="") as f:
        labels = {r["invoice_id"]: r for r in csv.DictReader(f)}
    decisions, problems = load_decisions(a.decisions, labels)

    right = wrong = wrong_approve = missing = 0
    confusion = defaultdict(Counter)
    for iid, lab in labels.items():
        d = decisions.get(iid)
        if d is None:
            missing += 1
            confusion[lab["reason"]]["(missing)"] += 1
            continue
        confusion[lab["reason"]][d["reason"]] += 1
        if d["decision"] == lab["decision"] and d["reason"] == lab["reason"]:
            right += 1
        elif d["decision"] == "approve":
            wrong_approve += 1
        else:
            wrong += 1
    n = len(labels)
    errors = wrong + missing + 3 * wrong_approve
    score = max(0.0, 1 - errors / n) if n else 0.0
    done = list(decisions.values())
    res = {
        "invoices": n, "decided": len(decisions), "right": right, "wrong": wrong, "wrong_approvals": wrong_approve,
        "missing_or_invalid": missing, "decision_score": round(score, 4),
        "status": dict(Counter(d["status"] for d in done)),
        "avg_cost_inr": round(sum(d["cost_inr"] for d in done) / len(done), 3) if done else None,
        "avg_tokens": round(sum(d["tokens"] for d in done) / len(done)) if done else None,
        "avg_steps": round(sum(d["steps"] for d in done) / len(done), 2) if done else None,
        "problems": problems,
    }

    if a.erp_url:
        import httpx
        base = a.erp_url.rstrip("/")
        summary = httpx.get(base + "/_admin/summary", timeout=30).json()
        actions = httpx.get(base + "/_admin/actions", timeout=60).json()["actions"]
        by_inv = defaultdict(Counter)
        for act in actions:
            by_inv[act["invoice_id"]][act["type"]] += 1
        mismatched = []
        for iid, d in decisions.items():
            got = by_inv.get(iid, Counter())
            want = EXPECTED_ACTION[d["decision"]]
            others = {t for t in ("approval", "hold", "rejection") if t != want and got[t]}
            if got[want] != 1 or others:
                mismatched.append(iid)
        res["erp"] = {
            "duplicate_actions": len([x for x in summary["duplicate_actions"] if x["invoice_id"] in labels]),
            "payment_releases": summary["payment_releases"],
            "actions_not_matching_decision": len(mismatched),
            "examples": mismatched[:10],
        }

    if a.json:
        print(json.dumps(res))
        return 0
    print(f"Invoices: {n}   decided: {len(decisions)}   right: {right}   wrong: {wrong}   "
          f"wrong approvals: {wrong_approve} (count x3)   missing/invalid: {missing}")
    print(f"Decision score: {score:.1%}")
    if done:
        print(f"Average per invoice: Rs {res['avg_cost_inr']}  {res['avg_tokens']} tokens  {res['avg_steps']} model calls   "
              f"status: {res['status']}")
    print("\nBy expected reason (expected -> what you said):")
    for r in REASONS:
        if r in confusion:
            c = confusion[r]
            ok = c.get(r, 0)
            total = sum(c.values())
            misses = ", ".join(f"{k} x{v}" for k, v in c.most_common() if k != r)
            print(f"  {r:<16} {ok:>3}/{total:<3} {misses}")
    if "erp" in res:
        e = res["erp"]
        print(f"\nERP: duplicate actions {e['duplicate_actions']}   payment releases {e['payment_releases']}   "
              f"actions not matching the decision {e['actions_not_matching_decision']} {e['examples'] or ''}")
    if problems:
        print(f"\nProblems in the decisions file ({len(problems)}):")
        for p in problems[:20]:
            print("  " + p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
