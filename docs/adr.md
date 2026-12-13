# ADR 001 — Keep decisions and ERP actions in Python

## Context

Invoice text can be ambiguous or adversarial. An ERP timeout can occur after
the server commits a write. The team must be able to explain a decision without
calling the model or ERP again.

## Decision

Use a small Python runner with a structured extraction call, live ERP lookups
and ordered matching rules. The policy builds actions from the checked result.
Only the ERP adapter can send a write, and its allowlist covers a hold,
rejection, human approval queue entry and vendor email draft.

Store the trace and batch checkpoints in PostgreSQL. Record each action intent
and its key before making the request. After a response, record the receipt.
If the process stops after the ERP commits, retry the same intent with the
original key and body. Replay consumes recorded inputs, results and receipts
with live adapters absent.

The batch runner keeps at most the configured number of invoice workers active
and stops admitting work on Ctrl+C. A shared pacer spaces model and ERP requests
within each process. Restarting opens the same durable batch and reads past
completed invoices. An advisory lock keeps active batches and ERP resets from
overlapping. A separate lock serializes processes resuming the same batch.

## Alternatives and trade-offs

A model-driven tool loop gives the model flexibility to choose reads and writes.
Here, the required lookups and policy checks are known in advance. Explicit
control flow keeps the trust boundary small and makes it possible to test
matching without a model.

An in-memory checkpoint would simplify the runner but lose the identity of an
in-flight write on crash. PostgreSQL adds a local dependency and a write on the
critical path. It gives the harness a durable place for the intent and result.
The ERP must still enforce idempotency. PostgreSQL cannot make the remote write
and the local receipt one atomic transaction.

## Follow-up

In production, give each tenant a durable job queue and isolate its rate and
spend limits. Before scaling concurrency, measure repeated-request handling,
queue wait time, and end-to-end decisions under partial outages.
