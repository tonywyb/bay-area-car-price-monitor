"""Fetch per-trim pricing from public CarsDirect model pages.

CarsDirect model pages (https://www.carsdirect.com/<make>/<model>/<year>) embed a
Nuxt "devalue" payload (<script id="__NUXT_DATA__">) that contains, per trim:
MSRP, invoice, the CarsDirect price ("cdcPrice"), incentive totals and MPG.
This module resolves that payload into plain dicts. It only reads the public page
with a normal HTTP GET; if the site returns an error or a bot wall, it gives up
and reports the failure (never tries to bypass it).
"""
from __future__ import annotations

import json
import re
import sys
import urllib.request

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")

TRIM_KEYS = ("acode", "name", "realTrimName", "msrpInt", "invoiceInt", "cdcPriceInt",
             "incentiveTotal", "driveType", "engine", "cityMpgInt", "hwyMpgInt",
             "fuelType", "isAvailableAsNew", "year")


def fetch(url: str, timeout: int = 30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def _resolve(data: list, idx, depth: int = 0, seen=None):
    """Resolve a Nuxt devalue reference (shallow enough for trim objects)."""
    if depth > 6:
        return None
    if not isinstance(idx, int) or idx < 0 or idx >= len(data):
        return idx
    v = data[idx]
    if isinstance(v, dict):
        return {k: _resolve(data, i, depth + 1) for k, i in v.items()}
    if isinstance(v, list):
        if v and isinstance(v[0], str) and v[0] in ("Reactive", "ShallowReactive", "Ref", "ShallowRef"):
            return _resolve(data, v[1], depth + 1)
        return [_resolve(data, i, depth + 1) for i in v]
    return v


def parse_trims(page: str) -> list[dict]:
    m = re.search(r'<script[^>]*id="__NUXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if not m:
        raise ValueError("__NUXT_DATA__ payload not found (page layout changed or blocked)")
    data = json.loads(m.group(1))
    trims, seen = [], set()
    for i, v in enumerate(data):
        if isinstance(v, dict) and "msrpInt" in v and "acode" in v and "invoiceInt" in v:
            raw = {k: _resolve(data, v[k]) for k in TRIM_KEYS if k in v}
            acode = raw.get("acode")
            if acode in seen:
                continue
            seen.add(acode)
            trims.append(raw)
    return trims


def get_model(url: str) -> list[dict]:
    return parse_trims(fetch(url))


if __name__ == "__main__":
    for u in sys.argv[1:]:
        for t in get_model(u):
            print(json.dumps(t, ensure_ascii=False))
