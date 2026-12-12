#!/usr/bin/env python3
"""Record the fixture the engine tests replay, from the live API (about ten GETs).

    python3 community/hyperodds-outcomes/tests/record_fixture.py OUT.json --full 58247 --full 62055 --full 62046

Reads each coin's listing, the settlement rules of its open price markets, and the whole answer for
each --full market (for the `market` tests). Answers keep the API's shape with only the fields the
engine reads, and no nulls. BTC keeps every market; the other coins keep their PER_KIND most traded
touch markets and PER_KIND most traded others, plus FOREIGN rows of other underlyings the search
also matched. Tests replay the file and never import this script.
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))

from hyperodds_api import HyperoddsAPI  # noqa: E402

COINS = ("BTC", "HYPE", "CL", "DOGE")
EVERY_MARKET = ("BTC",)
PER_KIND = 3
FOREIGN = 2
PRICE_KINDS = ("price_binary", "price_touch", "price_bucket")

ROW = ("outcome", "questionId", "role", "deployerName", "kind", "title", "subcategory", "timing", "status",
       "bid", "ask", "bookTs", "mid", "volume24h", "fair", "settlementRisk")
FULL_ROW = ROW + ("sideLabels", "settledSide", "trades24h")
FOREIGN_ROW = ("outcome", "role", "kind", "title", "subcategory", "status")
FAIR = ("p", "method", "singleSource", "confidence", "flags")
FULL_FAIR = FAIR + ("lo", "hi")
RISK = ("settledBy", "level")
FULL_RISK = RISK + ("stakeHype", "pastDelays", "note")
SOURCE = ("name", "venue", "label", "p", "weight", "ageMs")
BOOK_LEVELS = 3


def compact(v):
    if isinstance(v, dict):
        return {k: compact(x) for k, x in v.items() if x is not None}
    if isinstance(v, list):
        return [compact(x) for x in v]
    return v


def pick(d, keys):
    return {k: d[k] for k in keys if isinstance(d, dict) and k in d}


def row(s, full=False):
    out = pick(s, FULL_ROW if full else ROW)
    out["timing"] = pick(s.get("timing"), ("settles", "by"))
    if isinstance(s.get("fair"), dict):
        out["fair"] = pick(s["fair"], FULL_FAIR if full else FAIR)
    if isinstance(s.get("settlementRisk"), dict):
        out["settlementRisk"] = pick(s["settlementRisk"], FULL_RISK if full else RISK)
        if full and isinstance(out["settlementRisk"].get("pastDelays"), dict):
            out["settlementRisk"]["pastDelays"] = pick(out["settlementRisk"]["pastDelays"], ("medianMs",))
    return out


def rules(r):
    out = pick(r, ("source", "sourceText", "threshold", "range", "window", "voidRule"))
    for key, keep in (("threshold", ("value", "inclusive")), ("range", ("lo", "hi")), ("window", ("seconds",))):
        if isinstance(out.get(key), dict):
            out[key] = pick(out[key], keep)
    return out


def full_detail(d):
    fair = d.get("fair")
    question = d.get("question")
    return {
        "summary": row(d["summary"], full=True),
        "rules": rules(d["rules"]),
        "fair": fair and {**pick(fair, FULL_FAIR), "sources": [pick(s, SOURCE) for s in fair.get("sources") or []]},
        "book": {side: [pick(lv, ("px", "sz")) for lv in (d.get("book") or {}).get(side, [])[:BOOK_LEVELS]]
                 for side in ("bids", "asks")},
        "question": question and {"title": question.get("title"),
                                  "outcomes": [row(o) for o in question.get("outcomes") or []]},
    }


def own(s, base):
    return s.get("subcategory") == base and s.get("kind") in PRICE_KINDS


def readable(s, base):
    """A market the engine reads the rules of."""
    return own(s, base) and s.get("status") == "open" and s.get("role") != "fallback"


def kept(rows, base):
    """The rows of one coin's listing the fixture keeps, in the API's order."""
    mine = [s for s in rows if own(s, base)]
    if base not in EVERY_MARKET:
        busiest = sorted((s for s in mine if s.get("role") != "fallback"),
                         key=lambda s: (-(s.get("volume24h") or 0), s["outcome"]))
        touch = [s for s in busiest if s["kind"] == "price_touch"][:PER_KIND]
        other = [s for s in busiest if s["kind"] != "price_touch"][:PER_KIND]
        ids = {s["outcome"] for s in touch + other}
        mine = [s for s in mine if s["outcome"] in ids]
    ids = {s["outcome"] for s in mine} | {s["outcome"] for s in [s for s in rows if not own(s, base)][:FOREIGN]}
    return [s for s in rows if s["outcome"] in ids]


def build(now_ms, listings, details, full):
    """The fixture from raw answers: {base: markets.list data} and {id: markets.get data}."""
    listing = {}
    for base, rows in listings.items():
        listing[base] = [row(s) if own(s, base) else pick(s, FOREIGN_ROW) for s in kept(rows, base)]
    read = {s["outcome"] for base, rows in listing.items() for s in rows if readable(s, base)}
    detail = {str(i): full_detail(d) if i in full else {"rules": rules(d["rules"])}
              for i, d in sorted(details.items()) if i in read or i in full}
    return compact({"recorded_utc": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(now_ms / 1000)),
                    "now_ms": now_ms, "listing": listing, "detail": detail})


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("out")
    ap.add_argument("--full", type=int, action="append", default=[], help="a market id kept in full")
    args = ap.parse_args()
    api = HyperoddsAPI(deadline_s=60)
    now_ms = int(time.time() * 1000)
    listings = {base: api.query("markets.list", {"q": base}) for base in COINS}
    ids = {s["outcome"] for base, rows in listings.items() for s in kept(rows, base) if readable(s, base)}
    ids = sorted(ids | set(args.full))
    details = {}
    for i, d in zip(ids, api.batch("markets.get", [{"outcome": i} for i in ids])):
        if isinstance(d, Exception):
            sys.exit(f"markets.get {i}: {d}")
        details[i] = d
    fixture = build(now_ms, listings, details, set(args.full))
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(json.dumps(fixture, ensure_ascii=False, separators=(",", ":")) + "\n")
    print(f"{args.out}: {len(fixture['detail'])} details, {api.requests} requests, {os.path.getsize(args.out)} bytes")


if __name__ == "__main__":
    main()
