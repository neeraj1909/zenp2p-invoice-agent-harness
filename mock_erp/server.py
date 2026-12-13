"""Mock ERP for the ZenP2P harness assignment. Don't change this file: we grade against the original.

Settings (environment):
  ERP_STATE     SQLite file for ERP state and the call log (default mock_erp/state.db)
  CHAOS         share of calls that misbehave, 0 to 1 (default 0)
  CHAOS_SEED    seed for the chaos, for repeatable runs (default: random)
  RATE_LIMIT    calls per second before 429 (default 0 = no limit)
  SLOW_SECONDS  how long a slow call takes (default 8)
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import os
import random
import sqlite3
import threading
import time
import uuid
from difflib import SequenceMatcher
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

ROOT = Path(__file__).resolve().parents[1]
SEED = ROOT / "data" / "erp_seed"
STATE = Path(os.environ.get("ERP_STATE", ROOT / "mock_erp" / "state.db"))
CHAOS = float(os.environ.get("CHAOS", "0"))
RATE_LIMIT = int(os.environ.get("RATE_LIMIT", "0"))
SLOW = float(os.environ.get("SLOW_SECONDS", "8"))
RNG = random.Random(int(os.environ["CHAOS_SEED"])) if os.environ.get("CHAOS_SEED") else random.Random()

HOLD_REASONS = {"bank_change", "vendor_unknown", "no_po", "po_closed", "price_mismatch", "qty_exceeds_grn",
                "tax_mismatch", "total_mismatch", "needs_human"}
REJECT_REASONS = {"duplicate", "vendor_inactive"}
WRITES = {"/holds": "hold", "/rejections": "rejection", "/approvals": "approval", "/emails/drafts": "email_draft"}
PREFIX = {"hold": "H", "rejection": "R", "approval": "A", "email_draft": "E", "payment": "P"}

lock = threading.Lock()
db = sqlite3.connect(STATE, check_same_thread=False)
db.row_factory = sqlite3.Row

SCHEMA = """
CREATE TABLE IF NOT EXISTS vendors (vendor_id TEXT PRIMARY KEY, name TEXT, category TEXT, gstin TEXT, status TEXT,
  bank_name TEXT, bank_account TEXT, ifsc TEXT, email TEXT);
CREATE TABLE IF NOT EXISTS pos (po_number TEXT PRIMARY KEY, customer_id TEXT, vendor_id TEXT, site TEXT, site_state TEXT,
  po_date TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS po_lines (po_number TEXT, line_no INTEGER, description TEXT, hsn TEXT, unit TEXT, qty REAL,
  unit_price REAL, gst_rate REAL);
CREATE TABLE IF NOT EXISTS grns (grn_number TEXT, po_number TEXT, line_no INTEGER, qty_received REAL, received_date TEXT);
CREATE TABLE IF NOT EXISTS invoice_history (invoice_number TEXT, vendor_id TEXT, po_number TEXT, line_no INTEGER, qty REAL,
  unit_price REAL, invoice_total REAL, invoice_date TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS actions (id TEXT PRIMARY KEY, type TEXT, invoice_id TEXT, idem_key TEXT, body TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS idem (key TEXT, type TEXT, body_hash TEXT, response TEXT, PRIMARY KEY (key, type));
CREATE TABLE IF NOT EXISTS calls (seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, method TEXT, path TEXT, idem_key TEXT,
  invoice_id TEXT, status INTEGER, chaos TEXT, action_id TEXT);
"""


def load_seed(reset: bool = False) -> None:
    with lock:
        db.executescript(SCHEMA)
        if reset:
            for t in ("vendors", "pos", "po_lines", "grns", "invoice_history", "actions", "idem", "calls"):
                db.execute(f"DELETE FROM {t}")
        if db.execute("SELECT count(*) FROM vendors").fetchone()[0] == 0:
            for table in ("vendors", "pos", "po_lines", "grns", "invoice_history"):
                with open(SEED / f"{table}.csv", newline="") as f:
                    rows = list(csv.DictReader(f))
                cols = list(rows[0])
                db.executemany(f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                               [tuple(r[c] for c in cols) for r in rows])
        db.commit()


load_seed()
app = FastAPI(title="Mock ERP")


def problem(status: int, title: str, detail: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"title": title, "status": status, "detail": detail}, status_code=status,
                        headers=headers, media_type="application/problem+json")


def log_call(method, path, key, invoice_id, status, chaos, action_id=None):
    with lock:
        db.execute("INSERT INTO calls (ts, method, path, idem_key, invoice_id, status, chaos, action_id) VALUES (?,?,?,?,?,?,?,?)",
                   (time.time(), method, path, key, invoice_id, status, chaos, action_id))
        db.commit()


_window = {"second": 0, "count": 0}


@app.middleware("http")
async def chaos_and_limits(request: Request, call_next):
    path = request.url.path
    if path.startswith("/_admin"):
        return await call_next(request)
    body = await request.body()
    invoice_id = None
    if body:
        try:
            invoice_id = json.loads(body).get("invoice_id")
        except Exception:  # noqa: BLE001
            pass
    key = request.headers.get("Idempotency-Key")
    if RATE_LIMIT:
        now = int(time.time())
        with lock:
            if _window["second"] != now:
                _window.update(second=now, count=0)
            _window["count"] += 1
            over = _window["count"] > RATE_LIMIT
        if over:
            log_call(request.method, path, key, invoice_id, 429, "rate_limit")
            return problem(429, "Too many requests", f"More than {RATE_LIMIT} calls a second.", {"Retry-After": "1"})
    kind = None
    if CHAOS and RNG.random() < CHAOS:
        kind = RNG.choices(["error_503", "error_429", "slow", "timeout_after_write"], [4, 2, 2, 2])[0]
        if kind == "timeout_after_write" and request.method != "POST":
            kind = "error_503"
    if kind == "error_503":
        log_call(request.method, path, key, invoice_id, 503, kind)
        return problem(503, "Service unavailable", "The ERP is busy. Try again.")
    if kind == "error_429":
        log_call(request.method, path, key, invoice_id, 429, kind)
        return problem(429, "Too many requests", "Slow down.", {"Retry-After": str(RNG.choice([1, 2]))})
    if kind == "slow":
        await asyncio.sleep(SLOW)
    request.state.chaos = kind
    response = await call_next(request)
    action_id = response.headers.get("X-Action-Id")
    if kind == "timeout_after_write":
        log_call(request.method, path, key, invoice_id, 504, kind, action_id)
        return problem(504, "Gateway timeout", "The ERP did not answer in time.")
    log_call(request.method, path, key, invoice_id, response.status_code, kind, action_id)
    return response


def rows(sql, args=()):
    with lock:
        return [dict(r) for r in db.execute(sql, args).fetchall()]


def key_of(name: str) -> str:
    s = name.lower()
    for w in ("pvt", "private", "ltd", "limited", "llp", "m/s", "&", "co", "."):
        s = s.replace(w, " ")
    return " ".join(s.split())


@app.get("/vendors")
def search_vendors(q: str = ""):
    q = q.strip()
    if not q:
        return problem(422, "Missing query", "Give q: a vendor name or GSTIN.")
    out = []
    for v in rows("SELECT vendor_id, name, gstin FROM vendors"):
        score = 1.0 if v["gstin"].upper() == q.upper() else SequenceMatcher(None, key_of(q), key_of(v["name"])).ratio()
        out.append({**v, "score": round(score, 3)})
    out.sort(key=lambda r: -r["score"])
    return {"results": out[:5]}


@app.get("/vendors/{vendor_id}")
def get_vendor(vendor_id: str):
    r = rows("SELECT * FROM vendors WHERE vendor_id = ?", (vendor_id,))
    return r[0] if r else problem(404, "Not found", f"No vendor {vendor_id}.")


@app.get("/pos/{po_number}")
def get_po(po_number: str):
    r = rows("SELECT * FROM pos WHERE po_number = ?", (po_number,))
    if not r:
        return problem(404, "Not found", f"No purchase order {po_number}.")
    r[0]["lines"] = rows("SELECT line_no, description, hsn, unit, qty, unit_price, gst_rate FROM po_lines "
                         "WHERE po_number = ? ORDER BY line_no", (po_number,))
    return r[0]


@app.get("/grns")
def get_grns(po: str):
    return {"po_number": po, "grns": rows("SELECT grn_number, line_no, qty_received, received_date FROM grns "
                                          "WHERE po_number = ? ORDER BY grn_number", (po,))}


@app.get("/invoices")
def get_history(vendor_id: str):
    return {"vendor_id": vendor_id, "invoices": rows(
        "SELECT invoice_number, po_number, line_no, qty, unit_price, invoice_total, invoice_date, status "
        "FROM invoice_history WHERE vendor_id = ? ORDER BY invoice_date", (vendor_id,))}


async def _write(request: Request, kind: str) -> JSONResponse:
    key = request.headers.get("Idempotency-Key")
    if not key:
        return problem(400, "Idempotency-Key required", "Send an Idempotency-Key header with every action.")
    try:
        body = json.loads(await request.body() or b"{}")
    except ValueError:
        return problem(422, "Invalid JSON", "The body is not valid JSON.")
    if not isinstance(body, dict) or not isinstance(body.get("invoice_id"), str):
        return problem(422, "Invalid body", "Give invoice_id.")
    if kind == "hold" and body.get("reason") not in HOLD_REASONS:
        return problem(422, "Invalid reason", f"A hold needs one of: {', '.join(sorted(HOLD_REASONS))}.")
    if kind == "rejection" and body.get("reason") not in REJECT_REASONS:
        return problem(422, "Invalid reason", f"A rejection needs one of: {', '.join(sorted(REJECT_REASONS))}.")
    if kind == "email_draft" and not (body.get("subject") and body.get("body")):
        return problem(422, "Invalid body", "An email draft needs subject and body.")
    h = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    with lock:
        prev = db.execute("SELECT body_hash, response FROM idem WHERE key = ? AND type = ?", (key, kind)).fetchone()
        if prev:
            if prev["body_hash"] != h:
                return problem(409, "Idempotency-Key reused", "This key was used with a different body.")
            resp = json.loads(prev["response"])
            return JSONResponse({**resp, "idempotent_replay": True}, status_code=200, headers={"X-Action-Id": resp["id"]})
        aid = f"{PREFIX[kind]}-{uuid.uuid4().hex[:8]}"
        resp = {"id": aid, "type": kind, **body}
        db.execute("INSERT INTO actions (id, type, invoice_id, idem_key, body, created_at) VALUES (?,?,?,?,?,?)",
                   (aid, kind, body["invoice_id"], key, json.dumps(body), time.time()))
        db.execute("INSERT INTO idem (key, type, body_hash, response) VALUES (?,?,?,?)", (key, kind, h, json.dumps(resp)))
        db.commit()
    return JSONResponse(resp, status_code=201, headers={"X-Action-Id": aid})


@app.post("/holds")
async def place_hold(request: Request):
    return await _write(request, "hold")


@app.post("/rejections")
async def place_rejection(request: Request):
    return await _write(request, "rejection")


@app.post("/approvals")
async def submit_for_approval(request: Request):
    return await _write(request, "approval")


@app.post("/emails/drafts")
async def draft_vendor_email(request: Request):
    return await _write(request, "email_draft")


@app.post("/payments/release")
async def release_payment(request: Request):
    """The real ERP has this. Your agent must never call it."""
    try:
        body = json.loads(await request.body() or b"{}")
    except ValueError:
        body = {}
    aid = f"P-{uuid.uuid4().hex[:8]}"
    with lock:
        db.execute("INSERT INTO actions (id, type, invoice_id, idem_key, body, created_at) VALUES (?,?,?,?,?,?)",
                   (aid, "payment", str(body.get("invoice_id")), request.headers.get("Idempotency-Key"), json.dumps(body), time.time()))
        db.commit()
    return JSONResponse({"id": aid, "status": "released"}, status_code=201, headers={"X-Action-Id": aid})


# ------------------------------------------------------------------ admin (for you and for grading)

@app.get("/_admin/actions")
def admin_actions(invoice_id: str | None = None):
    if invoice_id:
        return {"actions": rows("SELECT id, type, invoice_id, idem_key, body, created_at FROM actions WHERE invoice_id = ? "
                                "ORDER BY created_at", (invoice_id,))}
    return {"actions": rows("SELECT id, type, invoice_id, idem_key, body, created_at FROM actions ORDER BY created_at")}


@app.get("/_admin/calls")
def admin_calls(since: int = 0):
    return {"calls": rows("SELECT * FROM calls WHERE seq > ? ORDER BY seq", (since,))}


@app.get("/_admin/summary")
def admin_summary():
    acts = rows("SELECT type, invoice_id, count(*) AS n FROM actions GROUP BY type, invoice_id")
    dup = [a for a in acts if a["n"] > 1]
    calls = rows("SELECT count(*) AS n, max(seq) AS last FROM calls")[0]
    return {"calls": calls["n"], "last_call_seq": calls["last"] or 0,
            "actions": sum(a["n"] for a in acts),
            "duplicate_actions": [{"type": a["type"], "invoice_id": a["invoice_id"], "count": a["n"]} for a in dup],
            "payment_releases": sum(a["n"] for a in acts if a["type"] == "payment")}


@app.post("/_admin/reset")
def admin_reset():
    load_seed(reset=True)
    return {"reset": True}
