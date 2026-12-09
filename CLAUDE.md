# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

PaidiX (PayBitNex) backend: payments (foreign payments paid out in PKR), invoicing, dispatch, reconciliation and
reports. Django + Django REST Framework, SimpleJWT, PostgreSQL on the server, Redis, Celery (worker + beat).
App code lives in `myapp/` (`Models/`, `Views/`, `serializers/`, `Urls/`, `Services/`, `Utils/`, `tests/`).
The frontend is a separate repo (`Paidix_frontend`).

## Hard rules: what NOT to do

### Git
- Do NOT change code or docs before running `git branch --show-current` and `git status --short`.
- Do NOT work, commit or push on `main`. If you are on `main`, create a `feat/`, `fix/`, `refactor/`, `test/`
  or `docs/` branch first. If you are already on a work branch, ask whether to continue there or switch.
- Do NOT run `git commit` or `git push` in the same step as `git checkout`/`git checkout -b`: check
  `git branch --show-current` again right before every commit.
- Do NOT commit, push, merge or open a PR without explicit approval.
- Do NOT force-push (`--force`, `-f`) or rewrite pushed history. If something reaches `main` by mistake, stop and
  ask the senior how to handle it (revert or review).
- Do NOT discard or overwrite someone's uncommitted changes.

### Secrets and data
- Do NOT print, log, paste or commit secrets, `.env` values, tokens, passwords or customer data. Only `.env.example`
  is in the repo. Do NOT rename env variables.
- Do NOT read, create, edit or delete anything on the live/production database, live server, S3 bucket or live CMS.
  Test only on a local or sandbox database.
- Do NOT put screenshots or logs that show Bearer tokens or customer data into PRs or chat.

### Scope
- Do NOT start a new issue before it is discussed with the senior. Read the issue's row in
  `Paidix_Dev_Feature__Missing_Items_Checklist.xlsx` first and do only what it (or the senior) asks.
- Do NOT add unrequested changes. If something extra is needed, say why and reference the checklist row.
- Do NOT change the DB schema, add migrations, change an API contract (request/response fields, status codes,
  URLs) or the architecture without approval. Adding a response field is an API change too.
- Do NOT remove existing behaviour, endpoints or fields that the frontend or the Android app may use.
- Do NOT touch these (senior's decision, 10 Dec 2026):
  - UBL import and payment verification: `Services/UBL_scrapper*.py`, `Services/ubl_statement_sync.py`,
    `Services/ubl_reconciliation.py`, `management/commands/verify_ubl_transfers.py`, `Services/email_matcher.py`,
    the bank-email matching views.
  - Which bank accounts get statement import.
  - The closing report logic (`Views/Closing_report_views.py`): totals, profit rules, tabs.
  - Parked items: fee engine / rate service (#19, #65, #66, #67), #23.

### Code
- Do NOT filter timestamps with `__date` lookups or `TruncDate` in a WHERE clause (`created_at__date__gte`, ...).
  They cast every row and skip the index. Use `myapp/Utils/date_range.py` (`local_day_start`,
  `local_day_end_exclusive`: half-open, Asia/Karachi). It comes with the #8/#12 PR (`fix/8-12-performance`).
- Do NOT show customers internal figures: the provisional/live-market rate before verification
  (`customer_visible_rate`), `real_exchange_rate`, `rate_spread_profit_pkr`, partner shares.
- Do NOT build CSVs by hand. Use the helpers in `Views/Transaction_views.py` (`_csv_stream_response`, `_csv_text`,
  `_csv_id`, `_csv_date`, `_csv_datetime`); they block formula injection and add the Excel BOM.
- Do NOT change a rule in one place only. A rule on invoices also applies to dispatch → invoice
  (`Dispatch_views.py`, `Dispatch_serializers.py`), the default-company endpoint, CSV exports, the invoice PDF
  (`Utils/invoice_pdf.py`) and both create and edit-draft paths.
- Do NOT duplicate helpers or error strings that already exist; reuse them.

### Testing and reporting
- Do NOT say "it works" or "fixed" without proof: test output, a browser check, or measured numbers.
- Do NOT add a fix without a test that fails on the old code (for pure refactors, prove the output is identical).
- Do NOT report numbers from memory, and do NOT present local timings as live timings.
- Do NOT run tests against Redis or the real email/S3 backends. Run them like this:
  `DEBUG=True USE_LOCMEM_CACHE=True USE_INMEMORY_CHANNEL_LAYER=True python manage.py test myapp`
  (on Windows PowerShell set the same variables with `$env:NAME="value"` first).
- Do NOT treat the naive-datetime `RuntimeWarning` from migration `0066_outgoingpkrtransfer_bank_verification`
  as a failure; it is old and harmless.

## Commits and PRs
- Commit title: a concise Conventional Commit (`fix(#2): ...`), a blank line, then one bullet per significant change.
- One issue per branch and PR. The PR description lists the issues resolved, the cause, the fix, how it was
  verified, and what is not included.
- PR comments and replies go in the GitHub comment box, not in a terminal.
- When a customer-facing API changes, update the API document for the app developer
  (`PaidiX-Customer-Invoicing-API` / `PaidiX-Customer-Payments-API`).

## Read when relevant
- `deploy/systemd/README.md`: before touching Celery, beat or scheduled tasks (exactly one beat, fleet-wide).
- `README_S3_MIGRATION.md`, `S3_REGION_FIX.md`: before touching file storage.
- `REALTIME_NOTIFICATIONS_DOCUMENTATION.md`, `FCM_PUSH_AND_KYC_DOCUMENTATION.md`: before touching notifications.
- `SETTLEMENT_REPORT.md`: before touching settlement or reports.
