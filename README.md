# Insider Buying Terminal

An automated, zero-backend static HTML equity research dashboard that ingests SEC EDGAR Form 4 open-market stock purchases (`Transaction Code P`, excluding Rule `10b5-1` plans), enriches every company with live market/valuation analytics and cached business descriptions, computes a 0–100 Composite Opportunity Score, and updates every trading weekday at **5:00 PM ET** via GitHub Actions.

## Architecture

| Component | Path | Responsibility |
| :--- | :--- | :--- |
| **Form 4 XML Ingestion** | `scripts/fetch_form4.py` | Discovers Form 4/4A buys via OpenInsider (`xp=1`) + same-day SEC EDGAR EFTS (`efts.sec.gov`), fetches raw SEC Form 4 XML directly (`<= 7.5 req/s`), retains strictly `Code P` non-10b5-1 buys, deduplicates `4/A` amendments, aggregates same-day multi-tranche fills, and caches XML in `data/form4_xml_cache.json`. |
| **Market & Profile Enrichment** | `scripts/enrich_market_data.py` | Pulls price, daily % change, 52W range, 1M/3M/YTD returns, 20D ADV via Yahoo Finance (`v8/finance/chart`), valuation & catalyst stats via `yfinance`, and caches business profiles in `data/company_profiles.json` (with SEC EDGAR SIC fallback). |
| **Scoring & Payload Builder** | `scripts/build_dashboard.py` | Groups buys across `Today / 24H`, `7 Days`, and `30 Days`, computes cluster counts, executive tier flags, insider VWAP & entry spread, 0–100 Composite Opportunity Score, and writes `data/latest.json` + `data/history/YYYY-MM-DD.json`. |
| **Static Terminal UI** | `index.html`, `styles.css`, `app.js` | Bloomberg-style dark terminal (`#0A0C10` obsidian, `#11141B` panels, `#F5A623` amber, `#00C896` emerald, `#FF4D4F` crimson, `JetBrains Mono` tabular numerals) with KPI strip, lookback tabs, filter pills, sortable table, and expandable company tear-sheets. |
| **Daily 5:00 PM ET Automation** | `.github/workflows/daily_update.yml` | Runs M–F at 5:00 PM `America/New_York` (dual 21:00/22:00 UTC cron with DST hour guard + `workflow_dispatch`), committing updated `data/` to redeploy GitHub Pages. |

## Local Usage

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 scripts/run_pipeline.py
python3 -m http.server 8000
```

## GitHub Pages Deployment

1. Create repository `jlk610git/insider-buying-terminal` on GitHub.
2. Push the `main` branch (`git push -u origin main`).
3. In repository **Settings → Pages**, set Source to **Deploy from a branch** → `main` / `/ (root)`.
