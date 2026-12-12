# Retail Sentiment Tracker

Hourly retail long/short positioning ratios for 9 FX pairs and Gold (XAUUSD), collected and
published entirely on GitHub: GitHub Actions collects, a CSV in this repo
stores the history, GitHub Pages displays it. No server or PC required.

Pairs: USDJPY, EURJPY, GBPJPY, AUDJPY, EURUSD, GBPUSD, AUDUSD,
EURAUD, GBPAUD, XAUUSD (Gold).

## How it works

- `.github/workflows/collect.yml` runs `collector.py` every hour
  (cron `5 * * * *` UTC) and on manual dispatch.
- `collector.py` (Python standard library only) fetches:
  - **Myfxbook Community Outlook** long % from the official API (login required)
    (credentials via MYFXBOOK_EMAIL / MYFXBOOK_PASSWORD repo secrets; skipped when unset).
  - **Dukascopy SWFX Sentiment Index** long % from the widget API
    (liquidity consumers). All 10 instruments include the long/short
    breakdown.
  - **Latest completed H1 close (bid)** computed from Dukascopy
    tick data (`.bi5` files). On weekends / market closures this is
    the last traded hour's close, repeated until trading resumes.
- One row per pair is appended to `data/sentiment.csv`, and the
  workflow commits it back to this repo if it changed.
- `index.html` (GitHub Pages) reads the CSV and shows, per pair,
  three panels — average of available sources / Myfxbook / Dukascopy —
  as long-% bars (last 72 hourly rows) with the price line overlaid
  on a secondary axis. Latest long/short % are shown as text.
  The average is a simple mean; if a source is missing, the average
  uses the remaining source(s) and the source count is shown.
  Missing values are empty fields in the CSV and gaps in the charts;
  nothing is interpolated.

CSV columns: `timestamp_jst` (actual fetch time, ISO 8601, +09:00),
`pair`, `myfxbook_long_pct`, `dukascopy_long_pct`, `price_close`.

## Setup

1. Create a **public** GitHub repository and push these files to the
   `main` branch.
2. In the repo, open **Settings → Pages** and set the source to
   **Deploy from a branch**, branch `main`, folder `/ (root)`.
3. In **Settings → Actions → General**, make sure Actions are enabled
   and workflow permissions allow read/write (the workflow also
   declares `permissions: contents: write`).
4. Optionally trigger the first run manually:
   **Actions → collect → Run workflow**. After it finishes,
   `data/sentiment.csv` should contain the first 9 rows and the
   Pages site should render the charts.

## Caveats

- **Schedule drift**: GitHub Actions scheduled runs are best-effort
  and can start minutes to tens of minutes late (occasionally a run
  is dropped). `timestamp_jst` is the actual fetch time, so bars are
  not exactly on the hour.
- **Myfxbook API**: set MYFXBOOK_EMAIL and MYFXBOOK_PASSWORD as repository secrets;
  without them, Myfxbook fields stay empty.
  is unverified until the first Actions run. If it is blocked,
  `myfxbook_long_pct` will be empty and the average falls back to
  Dukascopy only. (Fallback plan if that happens: run the collector
  on an always-on PC instead of Actions.)
- **Dukascopy widget key**: the sentiment API key is read from the
  public widget shell page on each run, so key rotation should not
  break collection. A `Referer` header is required by the endpoint.
- **Public data**: this repo and its CSV are public by design.
- **Weekend prices**: `price_close` repeats the last traded H1 close
  while the market is closed.

## Local run

```sh
python3 collector.py
```

Appends one set of rows to `data/sentiment.csv` and prints a summary.
Per-source failures are logged to stderr and recorded as missing
values; the script still exits 0.
