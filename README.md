# Bay Area New-Car Price & Incentive Monitor

Automated, append-only price and incentive tracker tailored for buying a brand-new SUV/crossover (`<= $100,000`) in the **San Francisco Bay Area, CA**, with trade-in tracking for a **2022 Toyota Corolla LE (22.6k mi, 1 owner)**.

## Requirements Enforced by Watchlist
- **Comfort & Clearance**: Plush suspension (避震好), quiet cabin (隔音好), high ground clearance (底盘高)
- **Safety & Parking**: Backup camera, Blind Spot Monitoring (BSM), **Front AND Rear Parking Sensors**, strong crash ratings (IIHS / NHTSA)
- **Convenience & Connectivity**: Keyless entry (Smart Key / Digital Key), **Wireless Apple CarPlay (no cable)**
- **Ownership Economics**: Reputable brand, slow depreciation, low insurance & after-market parts cost, fair trade-in workflow for 2022 Toyota Corolla LE

## Directory Layout
- `config/watchlist.json` — Monitored models, exact qualifying & sweet-spot trims, Bay Area dealer incentive feeds, target alert thresholds, and 2022 Corolla LE trade-in scenarios.
- `scripts/carsdirect.py` — Parses public CarsDirect `__NUXT_DATA__` payloads for per-trim MSRP, invoice, CarsDirect price, and factory cash incentives.
- `scripts/bay_area_incentives.py` — Parses public Bay Area / CA Dealer.com `global-incentives` pages for live regional APR, cash, conquest, and lease promos.
- `scripts/run_monitor.py` — Runs a full live sweep, diffs against the previous run, appends immutable records to CSVs/logs, and writes a dated Markdown report.
- `data/observations.csv` — Append-only historical log of per-trim prices, dealer spreads, APRs, and Bay Area OTD estimates.
- `data/incentives.csv` — Append-only historical log of live Bay Area OEM incentives.
- `data/latest_snapshot.json` — Structured JSON output of the latest run.
- `reports/YYYY-MM-DD.md` — Dated monitoring reports (never overwritten; same-day reruns save as `YYYY-MM-DD_HHMM.md`).
- `runs.log` — Audit log of every execution.

## How to Run an Update
```bash
python3 /home/antigravity/car-price-monitor/scripts/run_monitor.py --trigger manual
```
Or ask Antigravity in any future session to run the `bay-area-car-price-monitor` skill.

## Guardrails
- **No fabrication**: Missing or blocked sources are reported explicitly.
- **No CAPTCHA/bot-wall bypass**: Sites returning 403/406 (KBB, TrueCar, Edmunds, CarGurus, Cars.com) are never scraped programmatically.
- **No silent overwrites**: All CSV logs and dated reports are preserved for true trend tracking over weeks/months.
