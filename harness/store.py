"""PostgreSQL decisions, boundary traces, and durable ERP write intents."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

_MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "001_harness.sql"
_ACTION_TOOLS = {
    "primary": {"place_hold", "place_rejection", "submit_for_approval"},
    "draft": {"draft_vendor_email"},
}


class IntentConflict(RuntimeError):
    """The invoice action slot already has a different plan or receipt."""


class ERPResetPending(RuntimeError):
    """An operator reset has not been confirmed in both systems."""


def trace_digest(events: list[dict[str, Any]]) -> str:
    evidence = [
        event for event in events
        if (event["kind"], event["name"]) != ("workflow", "outcome")
    ]
    payload = json.dumps(evidence, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


class Store:
    def __init__(self, dsn: str):
        self.dsn = dsn

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(self.dsn, row_factory=dict_row)

    def migrate(self) -> None:
        with self._connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('zenp2p-schema', 0))")
            conn.execute(_MIGRATION.read_text(encoding="utf-8"))

    @contextmanager
    def erp_lock(self, erp_url: str, *, exclusive: bool = False) -> Iterator[None]:
        """Allow concurrent runs while keeping a trusted ERP reset exclusive."""
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            operation = (
                "SELECT pg_advisory_lock(hashtextextended(%s, 0))"
                if exclusive
                else "SELECT pg_advisory_lock_shared(hashtextextended(%s, 0))"
            )
            conn.execute(operation, (f"zenp2p-erp:{erp_url}",))
            yield

    def scope_epoch(self, erp_url: str) -> str:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT epoch, reset_pending FROM harness_erp_epochs WHERE erp_url = %s",
                (erp_url,),
            ).fetchone()
            if row is None:
                return ""
            if row["reset_pending"]:
                raise ERPResetPending("ERP reset is pending. Re-run make erp-reset to confirm it.")
            return row["epoch"]

    def begin_scope_reset(self, erp_url: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO harness_erp_epochs (erp_url, reset_pending) VALUES (%s, true)
                   ON CONFLICT (erp_url) DO UPDATE SET reset_pending = true""",
                (erp_url,),
            )

    def reset_scope(self, erp_url: str) -> None:
        """Advance the action scope after the caller confirms that the ERP reset succeeded."""
        with self._connect() as conn:
            row = conn.execute(
                """UPDATE harness_erp_epochs SET epoch = %s, reset_pending = false
                   WHERE erp_url = %s AND reset_pending RETURNING epoch""",
                (uuid4().hex, erp_url),
            ).fetchone()
            if row is None:
                raise ERPResetPending("No pending ERP reset to confirm.")

    def open_batch(self, batch_key: str, *, effect_scope: str = "default") -> str:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO harness_batches (run_id, effect_scope, batch_key)
                   VALUES (%s, %s, %s) ON CONFLICT (effect_scope, batch_key) DO NOTHING""",
                (f"run_{uuid4().hex}", effect_scope, batch_key),
            )
            row = conn.execute(
                "SELECT run_id FROM harness_batches WHERE effect_scope = %s AND batch_key = %s",
                (effect_scope, batch_key),
            ).fetchone()
            return row["run_id"]

    @contextmanager
    def batch_lock(self, run_id: str) -> Iterator[None]:
        """Serialize concurrent processes resuming a batch without holding a transaction."""
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (run_id,))
            yield

    def get_final(self, run_id: str, invoice_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            return self._read_final(conn, run_id, invoice_id)

    @staticmethod
    def _read_final(conn: psycopg.Connection, run_id: str, invoice_id: str) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT decision FROM harness_decisions WHERE run_id = %s AND invoice_id = %s",
            (run_id, invoice_id),
        ).fetchone()
        return row["decision"] if row else None

    def finish(
        self,
        run_id: str,
        invoice_id: str,
        decision: dict[str, Any],
        *,
        outcome: dict[str, Any] | None = None,
    ) -> None:
        """Store the decision and its optional replay outcome in one transaction."""
        if decision.get("run_id") != run_id or decision.get("invoice_id") != invoice_id:
            raise ValueError("Decision identity must match the invoice and run")
        with self._connect() as conn:
            changed = conn.execute(
                """INSERT INTO harness_decisions (run_id, invoice_id, decision) VALUES (%s, %s, %s)
                   ON CONFLICT (run_id, invoice_id) DO UPDATE SET decision = EXCLUDED.decision
                   WHERE harness_decisions.decision->>'status' = 'failed'
                         AND harness_decisions.decision IS DISTINCT FROM EXCLUDED.decision
                   RETURNING run_id""",
                (run_id, invoice_id, Jsonb(decision)),
            ).fetchone()
            if changed is not None:
                if outcome is not None:
                    result = {**outcome, "trace_sha256": trace_digest(self._read_events(conn, run_id, invoice_id))}
                    self._append_trace(conn, run_id, invoice_id, "workflow", "outcome", {}, result)
                return
            row = conn.execute(
                """SELECT decision = %s AS matches FROM harness_decisions
                   WHERE run_id = %s AND invoice_id = %s""",
                (Jsonb(decision), run_id, invoice_id),
            ).fetchone()
            if not row["matches"]:
                raise ValueError("An invoice decision is already stored for this run")

    def trace(
        self,
        run_id: str,
        invoice_id: str,
        kind: str,
        name: str,
        request: Any,
        result: Any,
    ) -> None:
        """Persist an ordered event. The caller supplies already-redacted JSON data."""
        with self._connect() as conn:
            self._append_trace(conn, run_id, invoice_id, kind, name, request, result)

    @staticmethod
    def _append_trace(
        conn: psycopg.Connection,
        run_id: str,
        invoice_id: str,
        kind: str,
        name: str,
        request: Any,
        result: Any,
    ) -> None:
        conn.execute(
            """INSERT INTO harness_events (run_id, invoice_id, kind, name, request, result)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (run_id, invoice_id, kind, name, Jsonb(request), Jsonb(result)),
        )

    def events(self, run_id: str, invoice_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return self._read_events(conn, run_id, invoice_id)

    @staticmethod
    def _read_events(conn: psycopg.Connection, run_id: str, invoice_id: str) -> list[dict[str, Any]]:
        return conn.execute(
            """SELECT kind, name, request, result FROM harness_events
               WHERE run_id = %s AND invoice_id = %s ORDER BY sequence""",
            (run_id, invoice_id),
        ).fetchall()

    def replay_state(
        self, run_id: str, invoice_id: str
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """Read both pieces of replay state as of the same PostgreSQL snapshot."""
        with self._connect() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            return self._read_events(conn, run_id, invoice_id), self._read_final(conn, run_id, invoice_id)

    def intent(
        self, run_id: str, invoice_id: str, slot: str, tool: str, args: dict[str, Any]
    ) -> str:
        """Commit an immutable write plan before the caller can dispatch it to the ERP."""
        if tool not in _ACTION_TOOLS.get(slot, ()) or args.get("invoice_id") != invoice_id:
            raise ValueError("Invalid write tool, slot, or invoice identity")
        # Match the ERP's canonical JSON, including distinctions such as 1 and 1.0.
        payload = json.dumps(args, sort_keys=True, allow_nan=False)
        with self._connect() as conn:
            batch = conn.execute(
                "SELECT effect_scope FROM harness_batches WHERE run_id = %s", (run_id,)
            ).fetchone()
            if batch is None:
                raise ValueError("Unknown run")
            scope = batch["effect_scope"]
            identity = json.dumps([scope, invoice_id, slot], separators=(",", ":")).encode()
            key = f"zenp2p-{hashlib.sha256(identity).hexdigest()}"
            conn.execute(
                """INSERT INTO harness_intents (effect_scope, invoice_id, slot, tool, args, key)
                   VALUES (%s, %s, %s, %s, %s::json, %s)
                   ON CONFLICT (effect_scope, invoice_id, slot) DO NOTHING""",
                (scope, invoice_id, slot, tool, payload, key),
            )
            row = conn.execute(
                """SELECT key, tool = %s AND args::text = %s AS matches FROM harness_intents
                   WHERE effect_scope = %s AND invoice_id = %s AND slot = %s""",
                (tool, payload, scope, invoice_id, slot),
            ).fetchone()
            if not row["matches"]:
                raise IntentConflict(f"Different write already planned for invoice {invoice_id}, slot {slot}")
            return row["key"]

    def intents(self, run_id: str, invoice_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return conn.execute(
                """SELECT i.slot, i.tool, i.args, i.key, i.receipt FROM harness_intents AS i
                   JOIN harness_batches AS b ON b.effect_scope = i.effect_scope
                   WHERE b.run_id = %s AND i.invoice_id = %s
                   ORDER BY CASE i.slot WHEN 'primary' THEN 0 ELSE 1 END""",
                (run_id, invoice_id),
            ).fetchall()

    def record_receipt(self, run_id: str, invoice_id: str, slot: str, receipt: str) -> None:
        if not receipt:
            raise ValueError("Action receipt is required")
        with self._connect() as conn:
            row = conn.execute(
                """UPDATE harness_intents AS i SET receipt = %s FROM harness_batches AS b
                   WHERE b.effect_scope = i.effect_scope AND b.run_id = %s
                         AND i.invoice_id = %s AND i.slot = %s
                         AND (i.receipt IS NULL OR i.receipt = %s)
                   RETURNING i.key""",
                (receipt, run_id, invoice_id, slot, receipt),
            ).fetchone()
            if row is None:
                raise IntentConflict(f"Missing intent or different receipt for invoice {invoice_id}, slot {slot}")
