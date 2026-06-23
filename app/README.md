# Ledger — local finance tracker

A single-process web app to import bank CSVs, auto-categorise transactions with
wildcard rules, and visualise income/spending as a Sankey. All data lives in one
SQLite file you can keep in a Google Drive folder.

## Stack
- **FastAPI** + Jinja + a little HTMX/vanilla JS — one Python process, no build step
- **SQLite** via SQLAlchemy 2.0 — one `.db` file, no server
- **Plotly.js** Sankey (CDN) for the flow chart

## Run
```bash
pip install -r requirements.txt

# Point the DB straight at a Drive folder (optional). Default is ./finance.db
export FINANCE_DB="$HOME/Google Drive/finance/finance.db"

python -m app.main          # http://127.0.0.1:8000
```

## Workflow
1. **Import CSV** (top-right). Format: `Date,Amount,Description,Balance`,
   dates `DD/MM/YYYY`, positive = income, negative = expense. Re-uploading an
   overlapping export is safe — duplicate rows are skipped via a content hash.
2. **Categories** — create them with a type (income/expense/transfer) and colour.
3. **Rules** — wildcard patterns matched against the description:
   - `*CHEESECAKE*` contains "cheesecake"
   - `ZLR*` starts with "ZLR"
   - `WOOLWORTHS` (no wildcard) → treated as "contains"
   - As you type, it previews how many existing transactions match.
   - *Apply automatically on import* runs the rule on every future upload.
   - *Apply to existing now* back-fills current transactions.
   - Lower **priority** number wins when several rules match; first match per row.
4. **Flow** — pick a date range; the Sankey shows income sources → total → spending
   categories, with whatever's left flowing to *Net saved*.

## ⚠️ Google Drive + SQLite caveat
SQLite is a single file, which syncs cleanly — **but only when nothing is writing
to it.** Don't run the app while Drive is mid-sync on another machine, or you risk a
corrupted/conflicted copy. Safe pattern: run the app on one machine at a time, quit
it, let Drive finish syncing, then open elsewhere. (The app uses rollback-journal
mode, not WAL, specifically so there's just the one file to sync — no `-wal`/`-shm`
side files.) For multi-device concurrent use you'd want a real DB server instead.

## Layout
```
app/
  models.py     # tables + DB init (Transaction, Category, Rule)
  services.py   # CSV import + dedup, wildcard matching, Sankey aggregation
  main.py       # FastAPI routes
  templates/    # dashboard, transactions, rules, categories
  static/       # styles.css
```

`services.py` has no web dependencies, so the import/rules/Sankey logic is unit-testable
on its own.
