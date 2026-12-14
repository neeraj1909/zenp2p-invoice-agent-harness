"""Exercise the CLI against isolated PostgreSQL, the starter ERP, and a fake model."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import httpx
import jsonschema
import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from harness.config import load_settings
from harness.erp import ERP

ROOT = Path(__file__).resolve().parents[2]
FAKE_KEY = "integration-only-model-secret"


@dataclass(frozen=True)
class IsolatedDatabase:
    dsn: str = field(repr=False)


@pytest.fixture
def integration_database():
    override = os.environ.get("ZENP2P_TEST_DATABASE_URL")
    configured = override or os.environ.get("DATABASE_URL") or load_settings().database_url
    if not configured:
        pytest.skip("Set ZENP2P_TEST_DATABASE_URL to run the PostgreSQL integration test")

    try:
        params = conninfo_to_dict(configured)
    except psycopg.ProgrammingError:
        pytest.fail("Invalid PostgreSQL connection configuration for integration", pytrace=False)
    host = params.get("host", os.environ.get("PGHOST", "/var/run/postgresql"))
    hostaddr = params.get("hostaddr", os.environ.get("PGHOSTADDR", ""))
    loopback = {"localhost", "127.0.0.1", "::1"}
    if (
        (host not in loopback and not (host.startswith("/") and "," not in host))
        or hostaddr not in loopback | {""}
        or params.get("service")
        or os.environ.get("PGSERVICE")
    ):
        pytest.fail("The integration database must use a local PostgreSQL connection", pytrace=False)
    if override:
        dbname = params.get("dbname")
        if not dbname:
            pytest.fail("ZENP2P_TEST_DATABASE_URL must name the test database", pytrace=False)
    else:
        if not params.get("dbname", "").startswith("zenp2p"):
            pytest.skip("Configure ZENP2P_TEST_DATABASE_URL for a dedicated local test database")
        dbname = "zenp2p_test"

    test_dsn = make_conninfo(configured, host=host, dbname=dbname, connect_timeout=3)
    try:
        connection = psycopg.connect(test_dsn, autocommit=True)
    except psycopg.OperationalError:
        if override:
            pytest.fail("Cannot connect to the configured PostgreSQL integration database", pytrace=False)
        pytest.skip("Local zenp2p_test database unavailable; set ZENP2P_TEST_DATABASE_URL")

    schema = f"test_{uuid4().hex}"
    with connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            yield IsolatedDatabase(make_conninfo(test_dsn, options=f"-c search_path={schema}"))
        finally:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@contextmanager
def running_erp(tmp_path, *, chaos=0, seed=55):
    # Pass a bound socket to Uvicorn so another process cannot claim the free port.
    launcher = (
        "import socket, sys, uvicorn; "
        "listener = socket.socket(fileno=int(sys.argv[1])); "
        "uvicorn.Server(uvicorn.Config('mock_erp.server:app', log_level='warning'))"
        ".run(sockets=[listener])"
    )
    env = {
        **os.environ,
        "ERP_STATE": str(tmp_path / "erp.sqlite"),
        "CHAOS": str(chaos),
        "CHAOS_SEED": str(seed),
        "RATE_LIMIT": "0",
    }
    with socket.socket() as listener, (tmp_path / "erp.log").open("w+") as log:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        process = subprocess.Popen(
            [sys.executable, "-c", launcher, str(listener.fileno())],
            env=env,
            cwd=ROOT,
            pass_fds=(listener.fileno(),),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        listener.close()
        try:
            with httpx.Client(base_url=url, trust_env=False, timeout=1) as client:
                deadline = time.monotonic() + 10
                while process.poll() is None and time.monotonic() < deadline:
                    try:
                        if client.get("/_admin/summary").status_code == 200:
                            break
                    except httpx.RequestError:
                        pass
                    time.sleep(0.05)
                else:
                    log.seek(0)
                    pytest.fail(f"Isolated ERP did not start: {log.read(2000)}")
                yield client
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


# Script only the model's extraction. The harness must perform matching and pick actions.
EXTRACTIONS = {
    "SGC/26-27/0912": {
        "vendor_name": "SHREE GANESH CEMENTS PVT LTD",
        "gstin": "27AAJCS4471K1Z2",
        "invoice_number": "SGC/26-27/0912",
        "invoice_date": "2026-11-14",
        "po_number": "PO-KI-10422",
        "lines": [{
            "description": "OPC 53 Grade Cement", "hsn": "2523", "qty": 400,
            "unit": "Bag", "unit_price": 385, "gst_rate": 18, "line_no": 1,
        }],
        "invoice_total": 181720,
        "bank_account": "50200011223344",
        "tax_type": "split",
        "uncertain": False,
    },
    "SGCW/26-27/0277": {
        "vendor_name": "Shri Ganesh Cement Works",
        "gstin": "27ABHFS9902P1Z6",
        "invoice_number": "SGCW/26-27/0277",
        "invoice_date": "2026-12-05",
        "po_number": "PO-DB-10679",
        "lines": [{
            "description": "PPC Cement", "hsn": "2523", "qty": 200,
            "unit": "Bag", "unit_price": 385, "gst_rate": 18, "line_no": 1,
        }],
        "invoice_total": 90860,
        "bank_account": "33870200001187",
        "tax_type": "igst",
        "uncertain": False,
    },
}


@contextmanager
def running_model():
    calls = []

    class ModelHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            match = next((key for key in EXTRACTIONS if key.encode() in raw), None)
            calls.append((self.path, match))
            if self.path != "/v1/responses" or match is None:
                self.send_error(422, "Unexpected fixture model request")
                return
            response = json.dumps({
                "status": "completed",
                "output": [{"type": "message", "content": [{
                    "type": "output_text", "text": json.dumps(EXTRACTIONS[match]),
                }]}],
                "usage": {"input_tokens": 100, "output_tokens": 100, "total_tokens": 200},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", calls
        finally:
            server.shutdown()
            worker.join(timeout=5)


def run_cli(env, *args):
    return subprocess.run(
        [sys.executable, "-m", "harness.cli", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def assert_success(result, dsn):
    if result.returncode:
        output = (result.stderr + result.stdout).replace(dsn, "[test DSN]")
        for secret in (conninfo_to_dict(dsn).get("password"), FAKE_KEY):
            if secret:
                output = output.replace(secret, "[redacted]")
        pytest.fail(output, pytrace=False)


def test_erp_retries_a_committed_504_with_the_original_action_id(tmp_path):
    # At seed 55, the first non-admin request commits a write then returns 504.
    # The next non-admin request is clean, so the retry gets the original action.
    with running_erp(tmp_path, chaos=0.1) as admin, ERP(str(admin.base_url)) as erp:
        receipt = erp.call(
            "place_hold",
            {"invoice_id": "INV-0042", "reason": "qty_exceeds_grn"},
            key="integration-stable-key",
            deadline=time.monotonic() + 15,
            trace=lambda *_: None,
        )
        calls = admin.get("/_admin/calls").raise_for_status().json()["calls"]
        assert [call["status"] for call in calls] == [504, 200]
        assert [call["chaos"] for call in calls] == ["timeout_after_write", None]
        assert {call["idem_key"] for call in calls} == {"integration-stable-key"}
        assert {call["action_id"] for call in calls} == {receipt["id"]}
        actions = admin.get("/_admin/actions").raise_for_status().json()["actions"]
        assert [(action["type"], action["id"]) for action in actions] == [("hold", receipt["id"])]
        assert admin.get("/_admin/summary").raise_for_status().json()["duplicate_actions"] == []


def test_cli_decisions_rerun_and_offline_replay(tmp_path, integration_database):
    dsn = integration_database.dsn
    expected = {
        "INV-0002": ("approve", "ok", "V-041", "PO-DB-10679", {"approval"}),
        "INV-0042": ("hold", "qty_exceeds_grn", "V-017", "PO-KI-10422", {"hold", "email_draft"}),
    }
    invoices = tmp_path / "invoices"
    invoices.mkdir()
    for invoice in expected:
        shutil.copyfile(ROOT / "data/invoices/dev" / f"{invoice}.txt", invoices / f"{invoice}.txt")
    out = tmp_path / "decisions.jsonl"
    schema = json.loads((ROOT / "contract/decision.schema.json").read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)

    with running_erp(tmp_path) as admin, running_model() as (model_url, model_calls):
        env = {
            **os.environ,
            "DATABASE_URL": dsn,
            "ERP_URL": str(admin.base_url),
            "LLM_BASE_URL": model_url,
            "LLM_API_KEY": FAKE_KEY,
            "LLM_MODEL": "scripted-test",
            "LLM_INPUT_PRICE_INR_PER_MILLION": "1",
            "LLM_OUTPUT_PRICE_INR_PER_MILLION": "1",
            "LLM_MAX_OUTPUT_TOKENS": "1024",
            "LLM_TEMPERATURE": "0",
            "WORKERS": "2",
        }
        assert_success(run_cli(env, "migrate"), dsn)
        command = ("run", "--invoices", str(invoices), "--out", str(out))
        assert_success(run_cli(env, *command), dsn)
        records = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
        assert [record["invoice_id"] for record in records] == list(expected)
        assert sorted(model_calls) == [("/v1/responses", key) for key in sorted(EXTRACTIONS)]

        actions = admin.get("/_admin/actions").raise_for_status().json()["actions"]
        for record in records:
            validator.validate(record)
            invoice = record["invoice_id"]
            decision, reason, vendor, po, types = expected[invoice]
            assert (record["decision"], record["reason"], record["vendor_id"], record["po_number"]) == (
                decision, reason, vendor, po,
            )
            assert record["status"] == "completed"
            entries = [action for action in actions if action["invoice_id"] == invoice]
            assert len(entries) == len(types)
            assert {action["type"] for action in entries} == types
            assert set(record["actions"]) == {f"{action['type']}:{action['id']}" for action in entries}

        before = admin.get("/_admin/summary").raise_for_status().json()
        assert before["duplicate_actions"] == []
        assert before["payment_releases"] == 0
        erp_calls = admin.get("/_admin/calls").raise_for_status().json()["calls"]
        assert not any(call["path"] == "/payments/release" for call in erp_calls)

        assert_success(run_cli(env, *command), dsn)
        assert [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()] == records
        assert len(model_calls) == len(records)
        assert admin.get("/_admin/summary").raise_for_status().json() == before

        for record in records:
            result = run_cli(env, "replay", "--run", record["run_id"], "--invoice", record["invoice_id"])
            assert_success(result, dsn)
            assert [json.loads(line) for line in result.stdout.splitlines()] == [
                record, {"model_calls": 0, "erp_calls": 0},
            ]
        assert len(model_calls) == len(records)
        assert admin.get("/_admin/summary").raise_for_status().json() == before

        # A different batch in the same ERP scope can reuse the original receipts.
        reexport = tmp_path / "reexport.jsonl"
        other_batch = {**env, "RUN_NAMESPACE": "reexport"}
        assert_success(run_cli(other_batch, "run", "--invoices", str(invoices), "--out", str(reexport)), dsn)
        reused = json.loads(reexport.read_text().splitlines()[0])
        assert reused["run_id"] != records[0]["run_id"]
        assert reused["actions"] == records[0]["actions"]
        result = run_cli(other_batch, "replay", "--run", reused["run_id"], "--invoice", reused["invoice_id"])
        assert_success(result, dsn)
        assert json.loads(result.stdout.splitlines()[0]) == reused

        model_count = len(model_calls)
        erp_summary = admin.get("/_admin/summary").raise_for_status().json()
        run_id = records[0]["run_id"]
        with psycopg.connect(dsn) as conn:
            model_removed = conn.execute(
                """DELETE FROM harness_events WHERE run_id = %s AND invoice_id = 'INV-0002'
                   AND kind = 'model' AND name = 'extract'""", (run_id,),
            ).rowcount
            # Exercise an older trace without a digest as well.
            conn.execute(
                """UPDATE harness_events SET result = result - 'trace_sha256'
                   WHERE run_id = %s AND invoice_id = 'INV-0042'
                   AND kind = 'workflow' AND name = 'outcome'""", (run_id,),
            )
            conn.execute(
                """UPDATE harness_events SET result = result #- '{invoice,printed_bank_accounts}'
                   WHERE run_id = %s AND invoice_id = 'INV-0042'
                   AND kind = 'workflow' AND name = 'ready'""", (run_id,),
            )
        legacy = run_cli(env, "replay", "--run", run_id, "--invoice", "INV-0042")
        assert_success(legacy, dsn)
        assert json.loads(legacy.stdout.splitlines()[0]) == records[1]

        with psycopg.connect(dsn) as conn:
            erp_removed = conn.execute(
                """DELETE FROM harness_events WHERE run_id = %s AND invoice_id = 'INV-0042'
                   AND kind = 'tool' AND name = 'get_po'""", (run_id,),
            ).rowcount
        assert model_removed == erp_removed == 1
        for invoice_id, message in (
            ("INV-0002", "replay trace is missing or changed"),
            ("INV-0042", "replay is missing the get_po response"),
        ):
            result = run_cli(env, "replay", "--run", run_id, "--invoice", invoice_id)
            assert result.returncode == 1 and not result.stdout
            assert message in result.stderr
        assert len(model_calls) == model_count
        assert admin.get("/_admin/summary").raise_for_status().json() == erp_summary

    with psycopg.connect(dsn) as conn:
        events = conn.execute("SELECT invoice_id, kind, request, result FROM harness_events").fetchall()
    assert {(event[0], event[1]) for event in events} >= {
        (invoice, kind) for invoice in expected for kind in ("model", "tool")
    }
    assert not any(FAKE_KEY in json.dumps(event) for event in events)
