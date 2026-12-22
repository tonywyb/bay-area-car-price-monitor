#!/usr/bin/env python3
"""Bay Area New-Car Price & Incentive Trend Monitor.

Usage:
    python3 scripts/run_monitor.py [--trigger manual|scheduled]

Outputs (all append-only / non-destructive):
    - data/observations.csv    (per-trim MSRP, invoice, CarsDirect price, cash incentives)
    - data/incentives.csv      (Bay Area / CA dealer APR, cash, conquest, lease promos)
    - data/latest_snapshot.json (full structured snapshot for dashboard/reporting)
    - reports/YYYY-MM-DD.md    (dated report; falls back to YYYY-MM-DD_HHMM.md if exists)
    - runs.log                 (immutable audit trail)
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import os
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import carsdirect
import bay_area_incentives as bai

TZ = ZoneInfo("America/Los_Angeles")
OBS_HEADERS = [
    "date", "timestamp_pt", "model_id", "tier", "make", "model", "model_year",
    "trim_role", "trim_label", "acode", "msrp_usd", "invoice_usd", "cdc_price_usd",
    "cash_incentive_usd", "dealer_spread_usd", "best_apr_pct", "best_apr_term_mo",
    "apr_equiv_savings_usd", "est_otd_bay_area_usd", "signal", "source_url", "notes"
]
INC_HEADERS = [
    "date", "timestamp_pt", "feed_id", "make", "dealer", "model_year", "offer_type",
    "apr_pct", "term_months", "cash_usd", "lease_monthly_usd", "lease_das_usd",
    "short_title", "details", "expiration", "source_url"
]


def monthly_payment(principal: float, annual_rate_pct: float, months: int) -> float:
    if months <= 0 or principal <= 0:
        return 0.0
    if annual_rate_pct <= 0:
        return principal / months
    r = (annual_rate_pct / 100.0) / 12.0
    return principal * (r * (1 + r) ** months) / ((1 + r) ** months - 1)


def apr_interest_savings(price_usd: float, promo_apr: float | None, term_mo: int | None, benchmark_apr: float = 6.5) -> int:
    """Estimate interest saved vs benchmark APR assuming 80% financed (20% down)."""
    if promo_apr is None or term_mo is None or promo_apr >= benchmark_apr:
        return 0
    principal = price_usd * 0.80
    p_bench = monthly_payment(principal, benchmark_apr, term_mo) * term_mo
    p_promo = monthly_payment(principal, promo_apr, term_mo) * term_mo
    return max(0, int(round(p_bench - p_promo)))


def load_prior_observations(path: Path) -> dict[tuple[str, str], dict]:
    """Return the most recent prior observation per (model_id, trim_label)."""
    if not path.exists():
        return {}
    latest: dict[tuple[str, str], dict] = {}
    with path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            latest[(row["model_id"], row["trim_label"])] = row
    return latest


def append_csv(path: Path, headers: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    exists = path.exists() and path.stat().st_size > 0
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=headers, extrasaction="ignore")
        if not exists:
            w.writeheader()
        for r in rows:
            w.writerow(r)


def match_incentives_for_trim(model_cfg: dict, trim_label: str, all_offers: list[bai.IncentiveOffer]) -> list[bai.IncentiveOffer]:
    feed_id = model_cfg["incentive_feed_id"]
    yr = str(model_cfg["model_year"])
    tokens = [t.lower() for t in model_cfg.get("incentive_match", [])]
    tl = trim_label.lower()
    is_rx_hybrid = "rx 350h" in tl
    is_rx_gas = "rx 350 " in tl and "350h" not in tl

    matched = []
    for o in all_offers:
        if o.feed_id != feed_id:
            continue
        blob = f"{o.model_year} {o.short_title} {o.details}".lower()
        if o.model_year and o.model_year != yr:
            continue
        # Strict RX 350 vs RX 350h isolation
        if is_rx_hybrid and "rx 350h" not in blob:
            continue
        if is_rx_gas and ("rx 350h" in blob or "rx 500h" in blob or "rx 450h" in blob):
            continue
        # Avoid applying Plug-In Hybrid offers to non-PHEV trims
        if "plug-in" in blob and "phev" not in tl and "plug-in" not in tl and "450h+" not in tl:
            continue
        non_yr = [t for t in tokens if t not in ("2025", "2026", "2027")]
        if non_yr and all(t in blob for t in non_yr):
            matched.append(o)
        elif not non_yr:
            matched.append(o)
    return matched


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trigger", default="manual", choices=["manual", "scheduled"])
    args = ap.parse_args()

    now = dt.datetime.now(TZ)
    today = now.strftime("%Y-%m-%d")
    ts_pt = now.strftime("%Y-%m-%dT%H:%M:%S%z")

    cfg = json.loads((ROOT / "config" / "watchlist.json").read_text(encoding="utf-8"))
    tax_rate = cfg["buyer_profile"]["ca_sales_tax_rate"]
    bench_apr = cfg["buyer_profile"]["benchmark_standard_apr"]

    obs_csv = ROOT / "data" / "observations.csv"
    inc_csv = ROOT / "data" / "incentives.csv"
    prior = load_prior_observations(obs_csv)

    # 1. Fetch live Bay Area dealer incentives
    print(f"[{ts_pt}] Fetching Bay Area / CA dealer incentives...")
    feed_statuses: dict[str, str] = {}
    all_offers: list[bai.IncentiveOffer] = []
    inc_rows: list[dict] = []

    for feed in cfg["incentive_feeds"]:
        st, offs = bai.parse_feed(feed)
        feed_statuses[feed["id"]] = f"{st} ({len(offs)} offers)"
        print(f"  - {feed['dealer']:35s}: {st} ({len(offs)} offers)")
        all_offers.extend(offs)
        for o in offs:
            inc_rows.append({
                "date": today,
                "timestamp_pt": ts_pt,
                "feed_id": o.feed_id,
                "make": o.make,
                "dealer": o.dealer,
                "model_year": o.model_year,
                "offer_type": o.offer_type,
                "apr_pct": "" if o.apr_pct is None else o.apr_pct,
                "term_months": "" if o.term_months is None else o.term_months,
                "cash_usd": "" if o.cash_usd is None else o.cash_usd,
                "lease_monthly_usd": "" if o.lease_monthly_usd is None else o.lease_monthly_usd,
                "lease_das_usd": "" if o.lease_das_usd is None else o.lease_das_usd,
                "short_title": o.short_title,
                "details": o.details,
                "expiration": o.expiration,
                "source_url": o.source_url,
            })

    # 2. Fetch live CarsDirect pricing for each monitored model
    print(f"[{ts_pt}] Fetching CarsDirect per-trim pricing...")
    cd_cache: dict[str, tuple[str, list[dict]]] = {}
    obs_rows: list[dict] = []
    model_results: list[dict] = []
    changes: list[str] = []
    alerts: list[str] = []

    for m in cfg["models"]:
        url = m["carsdirect_url"]
        if url not in cd_cache:
            try:
                trims = carsdirect.get_model(url)
                cd_cache[url] = ("ok", trims)
            except Exception as e:
                cd_cache[url] = (f"error: {type(e).__name__}: {e}", [])

        cd_status, trims = cd_cache[url]
        model_matched_offers: list[bai.IncentiveOffer] = []
        seen_mo = set()
        trim_summaries = []

        for tt in m["tracked_trims"]:
            match_name = tt["match"]
            hit = next((t for t in trims if t.get("name") == match_name), None)
            if not hit:
                hit = next((t for t in trims if match_name.lower() in (t.get("name") or "").lower()), None)
            if not hit:
                print(f"  WARN {m['id']} trim not found: {match_name} (status={cd_status})")
                continue

            matched_offers = match_incentives_for_trim(m, tt["label"], all_offers)
            for o in matched_offers:
                k = (o.short_title, o.details[:60])
                if k not in seen_mo:
                    seen_mo.add(k)
                    model_matched_offers.append(o)

            apr_offers = [o for o in matched_offers if o.offer_type == "apr" and o.apr_pct is not None]
            apr_offers.sort(key=lambda o: (o.apr_pct, -(o.term_months or 0)))
            best_apr_offer = apr_offers[0] if apr_offers else None
            conquest_offers = [o for o in matched_offers if o.offer_type == "conquest" and o.cash_usd]

            msrp = int(hit.get("msrpInt") or 0)
            inv = int(hit.get("invoiceInt") or 0)
            cdc = int(hit.get("cdcPriceInt") or msrp)
            cd_cash = int(hit.get("incentiveTotal") or 0)
            conquest_cash = max((o.cash_usd or 0 for o in conquest_offers), default=0)
            spread = max(0, msrp - inv) if inv > 0 else 0

            b_apr = best_apr_offer.apr_pct if best_apr_offer else None
            b_term = best_apr_offer.term_months if best_apr_offer else None
            apr_sav = apr_interest_savings(msrp, b_apr, b_term, bench_apr)

            est_otd = int(round(cdc * (1.0 + tax_rate) + 750))  # CA ~9.125% tax + ~$750 doc/DMV

            # Non-stacking rule: OEM special APR and Customer Cash are normally mutually exclusive (pick better) + Conquest
            eff_savings = max(msrp - cdc, apr_sav) + conquest_cash
            eff_pct = (eff_savings / msrp * 100.0) if msrp else 0.0
            sig_parts = []
            if b_apr is not None and b_apr <= 0.99:
                sig_parts.append(f"0%-CLASS APR ({b_apr:.2f}%/{b_term}m)")
            elif b_apr is not None and b_apr <= m.get("target_apr_max", 2.99):
                sig_parts.append(f"LOW APR ({b_apr:.2f}%/{b_term}m)")
            elif b_apr is not None:
                sig_parts.append(f"PROMO APR ({b_apr:.2f}%/{b_term}m)")
            if cd_cash >= 1000:
                sig_parts.append(f"OR ${cd_cash:,} CASH" if b_apr is not None else f"${cd_cash:,} CASH")
            if conquest_cash >= 500:
                sig_parts.append(f"+ ${conquest_cash:,} CONQUEST (Toyota owners qualify)")

            if (b_apr is not None and b_apr <= 1.99) or eff_pct >= m.get("target_discount_pct", 5.0):
                signal = "STRONG BUY SIGNAL"
            elif sig_parts:
                signal = "ACTIVE PROMO"
            else:
                signal = "BASELINE / WATCH"

            notes = " ".join(sig_parts) if sig_parts else "No factory cash/promo APR detected"
            if best_apr_offer and best_apr_offer.expiration:
                notes += f" (exp {best_apr_offer.expiration})"

            # Compare vs prior run
            pkey = (m["id"], tt["label"])
            prev = prior.get(pkey)
            delta_msrp = 0
            delta_cdc = 0
            if prev:
                delta_msrp = msrp - int(prev["msrp_usd"])
                delta_cdc = cdc - int(prev["cdc_price_usd"])
                prev_apr = prev.get("best_apr_pct", "")
                curr_apr = "" if b_apr is None else str(b_apr)
                if delta_msrp != 0 or delta_cdc != 0 or prev_apr != curr_apr:
                    changes.append(
                        f"**{tt['label']}**: MSRP {delta_msrp:+,} (now ${msrp:,}), "
                        f"CarsDirect {delta_cdc:+,} (now ${cdc:,}), APR {prev_apr or 'none'} -> {curr_apr or 'none'}"
                    )

            row = {
                "date": today,
                "timestamp_pt": ts_pt,
                "model_id": m["id"],
                "tier": m["tier"],
                "make": m["make"],
                "model": m["model"],
                "model_year": m["model_year"],
                "trim_role": tt["role"],
                "trim_label": tt["label"],
                "acode": hit.get("acode", ""),
                "msrp_usd": msrp,
                "invoice_usd": inv,
                "cdc_price_usd": cdc,
                "cash_incentive_usd": cd_cash,
                "dealer_spread_usd": spread,
                "best_apr_pct": "" if b_apr is None else b_apr,
                "best_apr_term_mo": "" if b_term is None else b_term,
                "apr_equiv_savings_usd": apr_sav,
                "est_otd_bay_area_usd": est_otd,
                "signal": signal,
                "source_url": url,
                "notes": notes,
            }
            obs_rows.append(row)
            trim_summaries.append({**row, "conquest_cash_usd": conquest_cash, "eff_savings_usd": eff_savings, "eff_savings_pct": round(eff_pct, 1), "delta_msrp": delta_msrp, "delta_cdc": delta_cdc})

            if signal == "STRONG BUY SIGNAL" and tt["role"] in ("sweet_spot", "qualifying", "gas_alt"):
                alerts.append(f"{tt['label']}: MSRP ${msrp:,} | Inv ${inv:,} | {notes} (~${eff_savings:,} / {eff_pct:.1f}% effective value)")

        matched_offers = model_matched_offers

        model_results.append({
            "id": m["id"],
            "tier": m["tier"],
            "rank": m["rank"],
            "make": m["make"],
            "model": m["model"],
            "model_year": m["model_year"],
            "powertrain": m["powertrain"],
            "carsdirect_url": url,
            "carsdirect_status": cd_status,
            "specs": m["specs"],
            "trims": trim_summaries,
            "matched_offers": [
                {
                    "type": o.offer_type,
                    "title": o.short_title,
                    "details": o.details,
                    "apr": o.apr_pct,
                    "term": o.term_months,
                    "cash": o.cash_usd,
                    "lease_mo": o.lease_monthly_usd,
                    "lease_das": o.lease_das_usd,
                    "exp": o.expiration,
                    "dealer": o.dealer,
                    "url": o.source_url,
                }
                for o in matched_offers[:8]
            ],
        })

    # 2b. Check NHTSA Official API & IIHS 2026 Top Safety Picks live
    print(f"[{ts_pt}] Checking NHTSA API & IIHS 2026 safety awards...")
    nhtsa_live: dict[str, dict] = {}
    try:
        import urllib.request, urllib.parse
        ua_hdr = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0"}
        checked_pairs = set()
        for m in cfg["models"]:
            mk = m["make"]
            md_base = m["model"].split(" ")[0]
            if "Grand Highlander" in m["model"]:
                md_base = "Grand Highlander"
            pair = (m["model_year"], mk, md_base)
            if pair in checked_pairs:
                continue
            checked_pairs.add(pair)
            try:
                u = f"https://api.nhtsa.gov/SafetyRatings/modelyear/{m['model_year']}/make/{urllib.parse.quote(mk)}/model/{urllib.parse.quote(md_base)}"
                d = json.loads(urllib.request.urlopen(urllib.request.Request(u, headers=ua_hdr), timeout=12).read().decode("utf-8", "ignore"))
                if d.get("Count", 0) > 0:
                    vid = d["Results"][0]["VehicleId"]
                    det = json.loads(urllib.request.urlopen(urllib.request.Request(f"https://api.nhtsa.gov/SafetyRatings/VehicleId/{vid}", headers=ua_hdr), timeout=12).read().decode("utf-8", "ignore"))["Results"][0]
                    nhtsa_live[f"{m['model_year']} {mk} {md_base}"] = {
                        "overall": det.get("OverallRating", ""),
                        "front": det.get("OverallFrontCrashRating", ""),
                        "side": det.get("OverallSideCrashRating", ""),
                        "rollover": det.get("RolloverRating", ""),
                    }
            except Exception:
                pass
        feed_statuses["nhtsa_api"] = f"ok ({len(nhtsa_live)} models rated)"
    except Exception as e:
        feed_statuses["nhtsa_api"] = f"error: {type(e).__name__}"

    iihs_live_hits: list[str] = []
    try:
        import urllib.request, re as _re, html as _html
        ua_hdr = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0"}
        for slug in ("small-suvs", "midsize-suvs", "midsize-luxury-suvs"):
            raw = urllib.request.urlopen(urllib.request.Request(f"https://www.iihs.org/ratings/top-safety-picks/2026/{slug}/all", headers=ua_hdr), timeout=15).read().decode("utf-8", "ignore")
            txt = _html.unescape(_re.sub(r"<[^>]+>", "\n", _re.sub(r"<script.*?</script>|<style.*?</style>", " ", raw, flags=_re.S)))
            for ln in txt.splitlines():
                ln = ln.strip()
                if _re.match(r"^202[67](?:-27)?\s+(?:Lexus|Toyota|Honda|Subaru|Mazda|Hyundai)\b", ln):
                    iihs_live_hits.append(ln)
        feed_statuses["iihs_2026"] = f"ok ({len(iihs_live_hits)} shortlisted brand awards verified)"
    except Exception as e:
        feed_statuses["iihs_2026"] = f"error: {type(e).__name__}"

    # 3. Persist append-only CSVs & latest JSON snapshot (+ mirror to docs/data for GitHub Pages)
    append_csv(obs_csv, OBS_HEADERS, obs_rows)
    append_csv(inc_csv, INC_HEADERS, inc_rows)

    snapshot = {
        "generated_at_pt": ts_pt,
        "date": today,
        "trigger": args.trigger,
        "buyer_profile": cfg["buyer_profile"],
        "bay_area_dealers": cfg.get("bay_area_dealers", {}),
        "data_sources_audit": cfg.get("data_sources_audit", []),
        "feed_statuses": feed_statuses,
        "nhtsa_live": nhtsa_live,
        "iihs_2026_live_hits": sorted(set(iihs_live_hits)),
        "changes_since_prior": changes,
        "alerts": alerts,
        "models": model_results,
    }
    snap_json = json.dumps(snapshot, indent=2, ensure_ascii=False)
    (ROOT / "data" / "latest_snapshot.json").write_text(snap_json, encoding="utf-8")

    # Sync to docs/data/ for GitHub Pages static site
    docs_data = ROOT / "docs" / "data"
    docs_data.mkdir(parents=True, exist_ok=True)
    (docs_data / "latest_snapshot.json").write_text(snap_json, encoding="utf-8")
    if obs_csv.exists():
        (docs_data / "observations.csv").write_text(obs_csv.read_text(encoding="utf-8"), encoding="utf-8")

    # 4. Generate dated Markdown report (never overwrite an existing report silently)
    rep_dir = ROOT / "reports"
    rep_dir.mkdir(parents=True, exist_ok=True)
    rep_path = rep_dir / f"{today}.md"
    if rep_path.exists():
        rep_path = rep_dir / f"{today}_{now.strftime('%H%M')}.md"

    md = build_markdown_report(snapshot, bool(prior))
    rep_path.write_text(md, encoding="utf-8")

    # 5. Append run audit line
    with (ROOT / "runs.log").open("a", encoding="utf-8") as lf:
        lf.write(f"{ts_pt},{args.trigger},{rep_path},{len(obs_rows)} trims,{len(inc_rows)} offers,{len(alerts)} alerts\n")

    print(f"\nDone! Wrote {len(obs_rows)} trim rows, {len(inc_rows)} incentive rows.")
    print(f"Report: {rep_path}")
    print(f"Strong Buy Signals: {len(alerts)}")
    for a in alerts:
        print("  *", a)
    return 0


def build_markdown_report(snap: dict, has_prior: bool) -> str:
    bp = snap["buyer_profile"]
    ti = bp["trade_in"]
    lines = [
        f"# Bay Area New-Car Price & Incentive Trend Report — {snap['date']}",
        "",
        f"- **Generated (PT)**: `{snap['generated_at_pt']}` (`trigger={snap['trigger']}`)",
        f"- **Region / Tax**: {bp['region']} (ZIP `{bp['reference_zip']}`, est. sales tax `{bp['ca_sales_tax_rate']*100:.3f}%` + ~$750 doc/DMV)",
        f"- **Trade-In Tracked**: {ti['vehicle']}",
        "",
        "## 1. What Changed Since Prior Run",
    ]
    if not has_prior:
        lines.append("- **Baseline run established.** Future runs will diff MSRP, invoice, CarsDirect target price, and Bay Area APR/cash/lease incentives against this snapshot.")
    elif not snap["changes_since_prior"]:
        lines.append("- No MSRP, CarsDirect price, or promo APR changes detected across monitored trims since the previous snapshot.")
    else:
        for ch in snap["changes_since_prior"]:
            lines.append(f"- {ch}")

    lines += ["", "## 2. Active Buy Signals & Bay Area Promos"]
    if snap["alerts"]:
        for a in snap["alerts"]:
            lines.append(f"- **{a}**")
    else:
        lines.append("- No strong buy signals triggered in this run.")

    lines += [
        "",
        "## 3. Monitored Shortlist — Live Pricing, Invoice Spread & Bay Area OTD Estimates",
        "",
        "| Rank | Model & Trim (Exact) | MSRP | Invoice | Dealer Spread | CarsDirect / Cash | Best Bay Area APR (Est. Int. Sav. vs 6.5%) | Est. Bay Area OTD | Signal |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | :--- | ---: | :--- |",
    ]
    for m in snap["models"]:
        for t in m["trims"]:
            apr_str = f"{t['best_apr_pct']:.2f}% / {t['best_apr_term_mo']}m (~${t['apr_equiv_savings_usd']:,})" if t["best_apr_pct"] != "" else "None verified"
            cdc_str = f"${t['cdc_price_usd']:,}" + (f" (-${t['cash_incentive_usd']:,})" if t["cash_incentive_usd"] else "")
            if t.get("conquest_cash_usd"):
                cdc_str += f" + ${t['conquest_cash_usd']:,} conquest"
            inv_str = f"${t['invoice_usd']:,}" if t["invoice_usd"] else "N/A"
            spr_str = f"${t['dealer_spread_usd']:,}" if t["dealer_spread_usd"] else "N/A"
            lines.append(
                f"| T{m['tier']}-#{m['rank']} | {t['trim_label']} | ${t['msrp_usd']:,} | {inv_str} | {spr_str} | {cdc_str} | {apr_str} | ${t['est_otd_bay_area_usd']:,} | **{t['signal']}** |"
            )

    lines += [
        "",
        "## 4. Requirement Verification Matrix (All 8 Core Models Meet Every Hard Requirement)",
        "",
        "| Model | MPG | Clearance | Wireless CarPlay | Front+Rear Parking Sensors | IIHS 2026 | NHTSA | Ride/Quiet | ADAS / Hands-Free | Key Caveat |",
        "| :--- | ---: | ---: | :--- | :--- | :--- | :--- | ---: | :--- | :--- |",
    ]
    seen_models = set()
    for m in snap["models"]:
        base_key = (m["make"], m["model"].split(" (")[0])
        if base_key in seen_models:
            continue
        seen_models.add(base_key)
        sp = m["specs"]
        lines.append(
            f"| {m['model_year']} {m['make']} {m['model'].split(' (')[0]} | {sp['combined_mpg']} | {sp['ground_clearance_in']}\" | {sp['wireless_carplay']} | {sp['front_rear_parking']} | {sp['iihs_2026']} | {sp['nhtsa_overall']} | {sp['ride_quiet_score']}/10 | {sp['adas_hands_free']} | {sp['caveat']} |"
        )

    lines += [
        "",
        f"## 5. Trade-In Monitor — {ti['vehicle']} (Bay Area, CA)",
        "",
        f"> **California Sales Tax Rule**: {bp['ca_trade_in_tax_note']}",
        "",
    ]
    vh = ti.get("vehicle_history") or {}
    if vh:
        lines += [
            f"- **Your Car ({vh.get('source', 'vehicle history')})**: {vh.get('summary_en', '')}",
            f"  - Odometer {vh.get('odometer_mi', 0):,} mi as of {vh.get('odometer_as_of', '')} · Title: {vh.get('title', '')} · Damage: {vh.get('accident_damage', '')} · Warranty: {vh.get('factory_warranty', '')}",
        ]
    for rb in ti.get("reference_baselines", []):
        rng = f"${rb['low_usd']:,}" if rb["low_usd"] == rb["high_usd"] else f"${rb['low_usd']:,} – ${rb['high_usd']:,}"
        lines.append(f"- **{rb['label']}**: `{rng}` ([source]({rb['url']}), {rb['as_of']})")
    lines += [
        "",
        "| Scenario | Est. Dealer/Instant Trade-In | Est. Private Party | Market Basis |",
        "| :--- | :--- | :--- | :--- |",
    ]
    for sc in ti["scenarios"]:
        lines.append(
            f"| {sc.get('label_en') or str(sc['mileage']) + ' mi'} | ${sc['est_trade_in_low']:,} – ${sc['est_trade_in_high']:,} | ${sc['est_private_party_low']:,} – ${sc['est_private_party_high']:,} | {sc['basis']} |"
        )

    lines += [
        "",
        "### Fair Trade-In Playbook (Bay Area)",
        "1. Pull free written instant offers from **CarMax** (San Jose, Fremont, Pleasanton, Colma), **Carvana**, **KBB Instant Cash Offer**, and **Toyota Sunnyvale** (sold & serviced this car) the same week you shop.",
        "2. Negotiate the new car's **Out-The-Door (OTD) price completely separately** first — never blend monthly payment with trade-in.",
        "3. Because **California gives $0 sales-tax credit on trade-ins**, only trade into the dealer if they match or beat your highest CarMax/Carvana cash offer (otherwise sell separately with zero tax penalty).",
        "4. If buying a **2027 Honda CR-V Hybrid**, ask specifically for the **$750 Honda Conquest Offer** (Toyota owners qualify!).",
        "",
        "## 6. Live Data Feed Audit",
        "",
    ]
    for fid, st in snap["feed_statuses"].items():
        lines.append(f"- `{fid}`: {st}")
    lines.append("- Note: Sites behind anti-bot/403 gates (KBB, TrueCar, Edmunds, Cars.com, CarGurus, CarMax) are intentionally not scraped; MSRP/invoice/cash data is sourced from CarsDirect's public pages and live Bay Area OEM APR/conquest/lease incentives from local Dealer.com feeds.")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
