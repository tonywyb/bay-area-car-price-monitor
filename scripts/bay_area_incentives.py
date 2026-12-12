"""Fetch live California / Bay Area dealer manufacturer incentives.

Dealer.com dealership websites expose regional OEM offers (APR, customer cash,
conquest cash, lease offers, and expiration dates) inside public
`/global-incentives/index.htm` or `/global-incentives-search/index.htm` pages.

Guardrails:
- Normal public HTTP GET only; never bypasses CAPTCHAs or bot walls.
- If a feed returns 403/429/timeout, records status='blocked' or 'error' cleanly.
"""
from __future__ import annotations

import json
import re
import sys
import urllib.request
from dataclasses import dataclass, asdict

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")


@dataclass
class IncentiveOffer:
    feed_id: str
    make: str
    dealer: str
    source_url: str
    model_year: str
    offer_type: str  # apr | cash | conquest | lease | other
    apr_pct: float | None
    term_months: int | None
    cash_usd: int | None
    lease_monthly_usd: int | None
    lease_das_usd: int | None
    short_title: str
    details: str
    expiration: str


def _fetch(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def _classify_offer(title: str, details: str) -> tuple[str, float | None, int | None, int | None, int | None, int | None]:
    text = f"{title} {details}"
    tl = text.lower()

    apr_pct = None
    term_mo = None
    cash_usd = None
    lease_mo = None
    lease_das = None

    # Lease
    if "lease" in tl or "/mo" in tl or "/month" in tl or "a month for" in tl:
        m_mo = re.search(r'\$([\d,]+)\s*(?:/\s*mo|/month|a month|per month)', text, re.I)
        m_tm = re.search(r'(?:for\s+)?(\d{2})\s*(?:mos?|months?)', text, re.I)
        m_das = re.search(r'\$([\d,]+)\s*(?:due at|down)', text, re.I)
        if m_mo:
            lease_mo = int(m_mo.group(1).replace(",", ""))
        if m_tm:
            term_mo = int(m_tm.group(1))
        if m_das:
            lease_das = int(m_das.group(1).replace(",", ""))
        if lease_mo is not None:
            return "lease", None, term_mo, None, lease_mo, lease_das

    # APR
    m_apr = re.search(r'(\d+(?:\.\d+)?)\s*%\s*APR', text, re.I)
    if m_apr:
        apr_pct = float(m_apr.group(1))
        m_tm = re.search(r'(?:for\s+(?:up to\s+)?|term of\s+)(\d{2})\s*(?:mos?|months?)', text, re.I)
        if m_tm:
            term_mo = int(m_tm.group(1))
        return "apr", apr_pct, term_mo, None, None, None

    # Conditional offers (do NOT count as universal cash)
    if any(w in tl for w in ("military", "college", "grad", "first responder", "mobility", "loyalty", "owner loyalty", "certificate")):
        m_cash = re.search(r'\$([\d,]+)', text)
        if m_cash:
            cash_usd = int(m_cash.group(1).replace(",", ""))
        return "conditional", None, None, cash_usd, None, None

    # Conquest (applies to Toyota Corolla owner switching brands!)
    m_cash = re.search(r'\$([\d,]+)', text)
    if m_cash and "conquest" in tl:
        cash_usd = int(m_cash.group(1).replace(",", ""))
        return "conquest", None, None, cash_usd, None, None
    if m_cash and any(w in tl for w in ("cash", "bonus", "rebate", "offer")):
        cash_usd = int(m_cash.group(1).replace(",", ""))
        return "cash", None, None, cash_usd, None, None

    return "other", apr_pct, term_mo, cash_usd, lease_mo, lease_das


def parse_feed(feed: dict) -> tuple[str, list[IncentiveOffer]]:
    """Return (status_str, list_of_offers) for one dealer incentive feed."""
    url = feed["url"]
    keywords = [k.lower() for k in feed.get("keywords", [])]
    try:
        html_text = _fetch(url)
    except Exception as e:
        return f"error: {type(e).__name__}: {e}", []

    offers: list[IncentiveOffer] = []
    seen: set[tuple[str, str]] = set()

    for mt in re.finditer(r'"i18NShortTitle"\s*:\s*"([^"]+)"', html_text):
        title = mt.group(1).strip()
        chunk = html_text[max(0, mt.start() - 500): mt.end() + 1000]
        if keywords and not any(k in chunk.lower() for k in keywords):
            continue
        # Skip certified used / service offers
        if any(bad in chunk.lower() for bad in ("certified used", "tcuv", "tire event", "oil change")):
            continue

        det_m = re.search(r'"i18NOfferDetails"\s*:\s*"([^"]{0,320})"', chunk)
        details = det_m.group(1).strip() if det_m else ""
        if not details:
            desc_m = re.search(r'"description"\s*:\s*"([^"]{0,320})"', chunk)
            if desc_m:
                details = desc_m.group(1).strip()

        exp_m = re.search(r'"expirationDate"\s*:\s*"(\d{4}-\d{2}-\d{2})', chunk)
        exp = exp_m.group(1) if exp_m else ""
        if not exp:
            exp_txt = re.search(r'through\s+([A-Z][a-z]+\s+\d{1,2},\s*\d{4}|\d{2}/\d{2}/\d{4})', details)
            if exp_txt:
                exp = exp_txt.group(1)

        # Extract VEHICLE model year (avoid matching expiration date like "January 4, 2027")
        text_no_exp = re.sub(r'(?:through|ends?|exp(?:ires?)?)\s+[A-Z][a-z]+\s+\d{1,2},?\s*\d{4}', '', f"{title} {details}", flags=re.I)
        yr_m = re.search(r'\b(?:new|select)\s+(202[567])\b', text_no_exp, re.I) or re.search(r'\b(202[567])\b', text_no_exp)
        yr = yr_m.group(1) if yr_m else ""

        key = (title, details[:80])
        if key in seen:
            continue
        seen.add(key)

        otype, apr, term, cash, lmo, ldas = _classify_offer(title, details)
        if otype in ("other", "conditional"):
            continue

        offers.append(IncentiveOffer(
            feed_id=feed["id"],
            make=feed["make"],
            dealer=feed["dealer"],
            source_url=url,
            model_year=yr,
            offer_type=otype,
            apr_pct=apr,
            term_months=term,
            cash_usd=cash,
            lease_monthly_usd=lmo,
            lease_das_usd=ldas,
            short_title=title,
            details=details,
            expiration=exp,
        ))

    return "ok", offers


if __name__ == "__main__":
    cfg = json.load(open(sys.argv[1]))
    for f in cfg["incentive_feeds"]:
        st, offs = parse_feed(f)
        print(f"=== {f['dealer']} ({st}, {len(offs)} offers) ===")
        for o in offs[:10]:
            print(" ", json.dumps(asdict(o), ensure_ascii=False))
