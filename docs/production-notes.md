# Production notes

Fifty tenants at 5,000 invoices each generate 250,000 invoices per month.
Measure month-end arrival rates before sizing workers. Put a durable queue in
front of the harness with per-tenant concurrency limits and separate model and
ERP rate budgets. Lease jobs to workers and return expired leases to the queue.
Scope invoice identity, write keys, ERP credentials and approval queues by
tenant.

During a provider outage, pause extraction and keep accepting work into the
queue. Retry with backoff and jitter after recovery. Keep ambiguous ERP writes
in a reconciliation queue that reuses the saved intent. Route expired or unsafe
work to human review. Track confirmed ERP receipts and compare them with local
decisions.

Monitor backlog age, throughput, p95 completion time, cost per invoice, reason
mix, wrong approvals sampled by reviewers, retries, duplicates and unreconciled
writes. Alert immediately on blocked payment attempts or duplicate confirmed
actions. Compare model and prompt changes on independently labelled invoices
before canary rollout. Monitor reason mix and unsafe approvals by version so a
regression is visible even when the queue drains normally.

Encrypt raw invoices and traces, minimize stored bank details, set tenant
retention rules, and audit trace access. Investigate an incident using tenant,
run and invoice identifiers. Replay recorded evidence before deciding whether
to resume, correct or escalate an invoice.
