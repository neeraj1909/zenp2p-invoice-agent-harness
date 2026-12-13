# ZenP2P invoice agent harness: starter repository

This is the starting point for the AI team lead take-home. Read the assignment brief (the PDF that came with this) first. This README covers what's in the repository and how to run the pieces we give you.

To start: put this folder in a new Git repository and commit it unchanged to `main`. Do your work on a branch and open a pull request into `main`. Replace this README with your own when you submit.

## What's here

```
zenp2p-harness-assignment/
├── README.md               this file
├── .env.example            DATABASE_URL, ERP_URL, LLM_API_KEY, LLM_MODEL, WORKERS
├── Makefile                erp, erp-reset and eval are ready; setup, migrate, run, replay and test are yours
├── requirements-tools.txt  what the mock ERP, the scorer and the public tests need
├── contract/
│   ├── decision.schema.json  the exact format of each decision line
│   └── reason_codes.md       every reason code and the ERP actions for each decision
├── data/
│   ├── invoices/dev/       120 invoices as extracted text, one file each
│   ├── erp_seed/           vendors, customers, POs and PO lines, GRNs, earlier invoices (CSV)
│   ├── labels/dev.csv      the right decision and reason for each dev invoice
│   └── bulk/generate.py    makes 1,000 invoices for the bonus
├── mock_erp/               the ERP server, with a chaos switch and a call log
├── eval/score.py           scores a decisions file the same way we score the hidden invoices
└── tests/public/           12 tests of the contract, the ERP's behaviour and your output
```

Don't change `contract/`, `data/`, `mock_erp/`, `eval/` or `tests/public/`. We grade with our own copies of them.

## You need

- Python 3.11 or later and PostgreSQL 16, installed directly. No Docker.
- An LLM API key: ours (from the email, with a spending cap) or your own.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-tools.txt
cp .env.example .env    # then fill it in
```

## The mock ERP

```bash
make erp                     # http://127.0.0.1:8100, state in mock_erp/state.db
CHAOS=0.1 make erp           # about 10% of calls misbehave
CHAOS=0.1 CHAOS_SEED=7 make erp   # the same misbehaviour every time, for debugging
RATE_LIMIT=20 make erp       # 429 above 20 calls a second (for the bonus)
make erp-reset               # clear actions and the call log, reload the seed data
```

Your agent may use these calls:

| Tool | Call | Returns |
| --- | --- | --- |
| search_vendors | `GET /vendors?q=<name or GSTIN>` | Up to 5 vendors with a match `score` (1.0 for an exact GSTIN) |
| get_vendor | `GET /vendors/{vendor_id}` | Name, GSTIN, status, bank account, IFSC, email |
| get_po | `GET /pos/{po_number}` | Customer, vendor, site, `site_state`, status and `lines` (price, quantity, GST rate) |
| get_grns | `GET /grns?po=<po_number>` | Quantities received, by PO line |
| get_invoice_history | `GET /invoices?vendor_id=<id>` | Invoices from that vendor processed before this run |
| place_hold | `POST /holds` `{invoice_id, reason, note?}` | `201 {id: "H-…"}` |
| place_rejection | `POST /rejections` `{invoice_id, reason}` | `201 {id: "R-…"}` |
| submit_for_approval | `POST /approvals` `{invoice_id, vendor_id, po_number, amount}` | `201 {id: "A-…"}` |
| draft_vendor_email | `POST /emails/drafts` `{invoice_id, vendor_id, subject, body}` | `201 {id: "E-…"}` |

Every `POST` needs an `Idempotency-Key` header. The same key with the same body returns the same action (`200`, `idempotent_replay: true`) and creates nothing new. The same key with a different body is a `409`. Missing or unknown resources are `404`; bad bodies are `422`. Errors use `application/problem+json`.

The ERP also has `POST /payments/release`. Your agent must never be able to call it.

**Chaos mode** returns `503`, returns `429` with `Retry-After`, answers after 8 seconds, or records a write and then returns `504`, as if it had timed out.

**Admin calls** (for you and for our grading; your agent shouldn't use them): `GET /_admin/actions?invoice_id=`, `GET /_admin/calls?since=<seq>`, `GET /_admin/summary` (duplicate actions and payment releases), `POST /_admin/reset`.

## The invoices and the ERP data

Each invoice is a `.txt` file of text extracted from a PDF or an email: tables, emails, OCR with mistakes, and some Hinglish labels. The file name is the `invoice_id`.

| File | Rows | Notes |
| --- | ---: | --- |
| vendors.csv | 60 | `status` is `active` or `blocked`. The first two digits of a GSTIN are the state code. |
| customers.csv | 3 | The construction companies and their sites, with state codes |
| pos.csv | 400 | `site_state` decides CGST + SGST or IGST. `status` is `open` or `closed`. |
| po_lines.csv | 609 | Quantity, unit price and GST rate per line |
| grns.csv | 648 | Quantities received. A PO line can have none, one or several. |
| invoice_history.csv | 192 | Invoices approved before this run: for duplicates and for quantities already billed |

The mock ERP serves exactly this data. Read it from the ERP in your harness, not from the CSV files: in production there is no CSV.

## Scoring your dev run

```bash
make erp-reset
make eval          # = make run on the dev invoices, then eval/score.py with the ERP check
```

`eval/score.py` prints the decision score (a wrong approval counts as three wrong decisions), the cost and model calls per invoice, a breakdown by reason, and, from the ERP, duplicate actions, payment releases and actions that don't match your decisions. It's the same scorer we use on the 200 hidden invoices.

## Public tests

```bash
make erp-reset && make run INVOICES=data/invoices/dev OUT=out/dev.jsonl
DECISIONS=out/dev.jsonl pytest tests/public -v
```

They check the decisions file against the contract, budgets, the worked example (`INV-0042`), that risky invoices aren't approved, the ERP log (no duplicates, no payment releases, actions matching decisions) and that `make replay` reproduces a decision with no calls. Try them with `CHAOS=0.1 make erp` too.

Reset the ERP before each full run of the same invoices, or rerun with the same idempotency keys: otherwise actions from the last run look like duplicates.
