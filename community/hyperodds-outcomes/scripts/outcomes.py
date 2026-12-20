#!/usr/bin/env python3
"""hyperodds-outcomes: Hyperliquid HIP-4 outcome-market odds for a perp coin, as JSON for the agent.

  python3 outcomes.py markets --coin BTC [--by friday] [--type above|touch|range] [--limit 12] [--sort settling]
  python3 outcomes.py implied --coin BTC --above 50000 [--by friday]
  python3 outcomes.py market 58247

Read-only: every network read goes through hyperodds_api.py. Every run with a command prints one
JSON document and exits within RUN_BUDGET_S: 0 answered, 2 bad input, 3 Hyperodds unavailable,
4 internal error; on the last three the document is {"command", "error", "meta": {"ok": false}}.

Probabilities are for a market's first side (Yes), 0 to 1. A book mid is reported only when the
spread is 10 points or less: an empty 0.01/0.99 book has a mid of 0.50 that means nothing. Output
stays under OUTPUT_BUDGET chars, since OpenClaw truncates exec results past ~16k.

Everything the API sends is checked where it is read (summary, detail): a field of another type
drops its market, and deployer-written text arrives as one line of at most TEXT_MAX chars.
"""
import argparse
import contextlib
import datetime
import json
import math
import os
import re
import signal
import sys
import time
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hyperodds_api import (  # noqa: E402
    HyperoddsAPI,
    HyperoddsError,
    HyperoddsNotFound,
    HyperoddsUnavailable,
)

SITE = "https://usehyperodds.com"
OUTPUT_BUDGET = 12_000
RUN_BUDGET_S = 8.5              # past the client's 8 s deadline, inside the ~10 s OpenClaw waits
MAX_TRADABLE_SPREAD = 0.10      # the spread Hyperodds itself ranks edges on
DEFAULT_LIMIT = 12
DETAIL_LIMIT = 20               # settlement rules read per run: two batched requests at most
MAX_LIMIT = DETAIL_LIMIT        # every row shown can carry its settlement source
MAX_SETTLEMENT_TIMES = 8
MAX_SETTLEMENT_TIMES_LISTED = 16
MAX_ID = 2 ** 53 - 1
SETTLING_SOON_MS = 600_000      # decided by then, and gone from the API seconds after settling
TEXT_MAX = 300
NAME_MAX = 60
MAX_FLAGS = 8
MAX_SOURCES = 6
MAX_BUCKETS = 12
BOOK_LEVELS = 3
EPOCH_MS = (10 ** 12, 10 ** 13)  # epoch milliseconds, 2001 to 2286; seconds fall short
HOUR_MS = 3_600_000
DAY_MS = 86_400_000
UTC = datetime.timezone.utc

TYPES = {"price_binary": "above_at", "price_touch": "touch_by", "price_bucket": "range_at"}
TYPE_FLAGS = {"above": "above_at", "touch": "touch_by", "range": "range_at"}
# Common names for underlyings Hyperodds lists under the xyz dex's own symbol.
ALIASES = {"SPX": "SP500", "NASDAQ": "XYZ100", "NDX": "XYZ100", "WTI": "CL"}
HL_SOURCES = ("hl-trade:", "hl-mark:", "hl-candle:", "hl-recurring:")
PROVIDERS = (("chainlink:", "Chainlink"), ("pyth:", "Pyth"), ("nbbo:", "NBBO"), ("lighter-rh-mark:", "Lighter"))
PERP = re.compile(r"(?:[A-Za-z0-9]{1,8}:)?[A-Za-z0-9]{1,20}")
STATUS_NOTES = {
    "awaiting": "past its settlement time, waiting for its result",
    "settled": "settled; it no longer trades",
    "removed": "removed by its deployer; it no longer trades",
}
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
WHEN_FORMS = "today, tomorrow, friday, fri, week, 36h, 3d, YYYY-MM-DD or YYYY-MM-DDTHH:MMZ"
ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})")

NUM = r"(-?[\d,]+(?:\.\d+)?)"
TITLE_TERMS = (
    ("level", re.compile(rf" above {NUM} at ")),
    ("level", re.compile(rf" touches {NUM} by ")),
    ("range", re.compile(rf": {NUM} to {NUM}$")),
    ("over", re.compile(rf": Above {NUM}$")),
    ("under", re.compile(rf": Below {NUM}$")),
)


class UsageError(Exception):
    pass


class Unreadable(Exception):
    """The API sent a field in a shape this skill does not read."""


class Parser(argparse.ArgumentParser):
    """Argument errors become JSON on stdout like every other answer, instead of usage on stderr."""

    def error(self, message):
        raise UsageError(message)


def price(text):
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"not a price above 0: {text!r}")
    return value


def market_id(text):
    value = int(text)
    if not 0 <= value <= MAX_ID:
        raise argparse.ArgumentTypeError(f"not a market id: {text!r}")
    return value


def row_limit(text):
    value = int(text)
    if not 1 <= value <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"must be 1 to {MAX_LIMIT}, got {value}")
    return value


def parse_coin(raw):
    """Senpi symbol -> (Hyperodds underlying, the dex-prefixed perp if one was given).

    `BTC` -> ("BTC", None); `xyz:CL` -> ("CL", "xyz:CL"). Hyperodds files every price market under
    its bare underlying, so the prefix only narrows the markets to those settling on that perp."""
    text = str(raw or "").strip()
    dex, colon, sym = text.rpartition(":")
    base = ALIASES.get(sym.upper(), sym.upper())
    if not re.fullmatch(r"[A-Z0-9]{1,16}", base) or (colon and not re.fullmatch(r"[A-Za-z0-9]{1,8}", dex)):
        raise UsageError(f"argument --coin: not a coin symbol: {raw!r}")
    return base, (f"{dex.lower()}:{base}" if colon else None)


def _utc(ms):
    return datetime.datetime.fromtimestamp(ms / 1000, UTC)


def _ms(when):
    return int(when.timestamp() * 1000)


def _end_of_day(ms):
    return (ms // DAY_MS + 1) * DAY_MS - 1


def parse_when(text, now_ms):
    """--by as ms UTC, later than now. A date is the end of that UTC day; a weekday is the next one
    after today (`monday` on a Monday is a week out); `week` runs to the end of Sunday; `36h` and
    `3d` count from now."""
    when = _when(str(text).strip(), now_ms)
    if when is None:
        raise UsageError(f"argument --by: not a time: {text!r} (use {WHEN_FORMS})")
    if when <= now_ms:
        raise UsageError(f"argument --by: {iso(when)} has passed (now {iso(now_ms)})")
    return when


def _when(text, now_ms):
    t = text.lower()
    weekday = _utc(now_ms).weekday()
    if t == "today":
        return _end_of_day(now_ms)
    if t == "tomorrow":
        return _end_of_day(now_ms + DAY_MS)
    if t == "week":
        return _end_of_day(now_ms + (6 - weekday) * DAY_MS)
    for i, name in enumerate(WEEKDAYS):
        if t in (name, name[:3]):
            return _end_of_day(now_ms + ((i - weekday - 1) % 7 + 1) * DAY_MS)
    m = re.fullmatch(r"(\d{1,4})([hd])", t)
    if m:
        return now_ms + int(m.group(1)) * (HOUR_MS if m.group(2) == "h" else DAY_MS)
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
            return _end_of_day(_ms(datetime.datetime.strptime(t, "%Y-%m-%d").replace(tzinfo=UTC)))
        if ISO_TIME.fullmatch(text.upper()):
            return _ms(datetime.datetime.fromisoformat(text.upper().replace("Z", "+00:00")))
    except ValueError:
        pass
    return None


def iso(ms):
    return _utc(ms).strftime("%Y-%m-%dT%H:%MZ") if isinstance(ms, (int, float)) else None


def fmt_level(x):
    return f"{x:,.10g}" if abs(x) < 1000 else f"{x:,.2f}".rstrip("0").rstrip(".")


def same_level(a, b):
    return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-9)


def _p(v):
    return None if v is None else round(v, 4)


def _whole(x):
    return int(x) if isinstance(x, float) and x.is_integer() else x


def _title_num(s):
    return _whole(float(s.replace(",", "")))


def one_line(text, limit=TEXT_MAX):
    """`text` on one line, control and format characters out, cut to `limit` chars."""
    head = text[:4 * limit]
    kept = "".join(" " if unicodedata.category(c) == "Cc" else c for c in head
                   if unicodedata.category(c) != "Cf")
    out = " ".join(kept.split())
    if len(out) <= limit and len(head) == len(text):
        return out
    return out[:limit - 1].rstrip() + "…"


def _text(v, limit=TEXT_MAX):
    if v is None:
        return None
    if not isinstance(v, str):
        raise Unreadable
    return one_line(v, limit)


def _number(v, lo=-math.inf, hi=math.inf):
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
        raise Unreadable
    return v


def _int(v, lo, hi):
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v < hi:
        raise Unreadable
    return v


def _bool(v):
    if v is None or isinstance(v, bool):
        return v
    raise Unreadable


def _dict(v):
    if v is None or isinstance(v, dict):
        return v
    raise Unreadable


def _items(v, cap):
    if v is None:
        return []
    if not isinstance(v, list):
        raise Unreadable
    return v[:cap]


def summary(s):
    """One market summary from the API, checked, or None when it is not in the shape read here."""
    try:
        return _summary(s)
    except Unreadable:
        return None


def _summary(s):
    if not isinstance(s, dict):
        raise Unreadable
    outcome = _int(s.get("outcome"), 0, MAX_ID + 1)
    kind, title = _text(s.get("kind"), NAME_MAX), _text(s.get("title"))
    timing = _dict(s.get("timing")) or {}
    settles, by = _int(timing.get("settles"), *EPOCH_MS), _int(timing.get("by"), *EPOCH_MS)
    if outcome is None or kind is None or title is None or (kind in TYPES and settles is None and by is None):
        raise Unreadable
    sides = [_text(x, NAME_MAX) for x in _items(s.get("sideLabels"), 3)]
    if sides and (len(sides) != 2 or None in sides):
        raise Unreadable
    side = _int(s.get("settledSide"), 0, 2)
    risk = _dict(s.get("settlementRisk")) or {}
    delays = _dict(risk.get("pastDelays")) or {}
    return {
        "outcome": outcome,
        "question": _int(s.get("questionId"), 0, MAX_ID + 1),
        "role": _text(s.get("role"), NAME_MAX),
        "kind": kind,
        "title": title,
        "sides": sides or ["Yes", "No"],
        "subcategory": _text(s.get("subcategory"), NAME_MAX),
        "status": _text(s.get("status"), NAME_MAX),
        "result": None if side is None else (sides or ["Yes", "No"])[side],
        "settles": settles if settles is not None else by,
        "bid": _number(s.get("bid"), 0, 1),
        "ask": _number(s.get("ask"), 0, 1),
        "mid": _number(s.get("mid"), 0, 1),
        "book_ts": _int(s.get("bookTs"), *EPOCH_MS),
        "volume_24h": _number(s.get("volume24h"), 0) or 0,
        "trades_24h": _number(s.get("trades24h"), 0),
        "fair": _fair(s.get("fair")),
        "deployer": _text(s.get("deployerName")),
        "settled_by": _text(risk.get("settledBy"), NAME_MAX),
        "settlement_risk": _text(risk.get("level"), NAME_MAX),
        "stake_hype": _number(risk.get("stakeHype"), 0),
        "median_delay_ms": _number(delays.get("medianMs"), 0),
        "risk_note": _text(risk.get("note")),
    }


def _fair(v):
    fair = _dict(v)
    if fair is None:
        return None
    return {
        "p": _number(fair.get("p"), 0, 1),
        "lo": _number(fair.get("lo"), 0, 1),
        "hi": _number(fair.get("hi"), 0, 1),
        "method": _text(fair.get("method"), NAME_MAX),
        "single_source": _bool(fair.get("singleSource")),
        "confidence": _number(fair.get("confidence"), 0, 1),
        "flags": [f for f in (_text(x, NAME_MAX) for x in _items(fair.get("flags"), MAX_FLAGS)) if f],
    }


def detail(d):
    """One markets.get answer, checked, or None when it is not in the shape read here."""
    try:
        return _detail(d)
    except Unreadable:
        return None


def _detail(d):
    if not isinstance(d, dict):
        raise Unreadable
    rules = _dict(d.get("rules")) or {}
    threshold = _dict(rules.get("threshold")) or {}
    window = _dict(rules.get("window")) or {}
    rng = _dict(rules.get("range"))
    source = _text(rules.get("source"))
    if source and source.startswith(HL_SOURCES) and not PERP.fullmatch(source.split(":", 1)[1]):
        raise Unreadable
    fair = _dict(d.get("fair"))
    book = _dict(d.get("book")) or {}
    question = _dict(d.get("question"))
    return {
        "summary": _summary(d.get("summary")),
        "rules": {
            "source": source,
            "source_text": _text(rules.get("sourceText")),
            "threshold": _number(threshold.get("value")),
            "inclusive": _bool(threshold.get("inclusive")) is True,
            "range": None if rng is None else [_number(rng.get("lo")), _number(rng.get("hi"))],
            "window_s": _number(window.get("seconds"), 0),
            "void_rule": _text(rules.get("voidRule")),
        },
        "fair": _fair(fair),
        "sources": [_source(x) for x in _items((fair or {}).get("sources"), MAX_SOURCES)],
        "book": {side: [_level(x) for x in _items(book.get(side), BOOK_LEVELS)] for side in ("bids", "asks")},
        "question": question and {
            "title": _text(question.get("title")),
            "outcomes": [_summary(o) for o in _items(question.get("outcomes"), MAX_BUCKETS)],
        },
    }


def _source(v):
    src = _dict(v)
    if src is None:
        raise Unreadable
    age = _number(src.get("ageMs"), 0)
    return {"from": _text(src.get("venue")) or _text(src.get("name")), "what": _text(src.get("label")),
            "p": _p(_number(src.get("p"), 0, 1)), "weight": _number(src.get("weight"), 0),
            "age_s": None if age is None else round(age / 1000)}


def _level(v):
    lv = _dict(v)
    if lv is None:
        raise Unreadable
    return [_number(lv.get("px"), 0, 1), _number(lv.get("sz"), 0)]


def _own(s, base):
    sub, kind = s.get("subcategory"), s.get("kind")
    return (isinstance(sub, str) and sub.upper() == base and isinstance(kind, str) and kind in TYPES
            and s.get("status") == "open" and s.get("role") != "fallback")


class Reads:
    """The engine's two reads (a coin's markets, and market details), checked at the boundary."""

    def __init__(self, api):
        self.api = api
        self.unreadable = 0

    def listing(self, base):
        """The open price markets filed under `base`. Rows of another shape are counted in
        `unreadable` and left out; when every row is, the API is not one this skill can read."""
        data = self.api.query("markets.list", {"q": base})
        if not isinstance(data, list) or not all(isinstance(s, dict) for s in data):
            raise HyperoddsUnavailable("markets.list: the answer was not a list of markets")
        own = [s for s in data if _own(s, base)]
        rows = [r for r in map(summary, own) if r]
        if own and not rows:
            raise HyperoddsUnavailable(f"markets.list: none of the {len(own)} {base} markets could be read")
        self.unreadable += len(own) - len(rows)
        return rows

    def details(self, ids):
        """{id: checked detail | HyperoddsError}."""
        out = {}
        for i, r in zip(ids, self.api.batch("markets.get", [{"outcome": i} for i in ids])):
            if not isinstance(r, HyperoddsError):
                r = detail(r) or HyperoddsUnavailable(f"markets.get {i}: an answer in another shape")
            out[i] = r
        return out


def perp_of(source):
    for prefix in HL_SOURCES:
        if (source or "").startswith(prefix):
            return source[len(prefix):]
    return None


def settlement_text(rules):
    """The settlement source in words, with the outside provider named and the measuring window."""
    source, text, window = rules["source"] or "", rules["source_text"], rules["window_s"]
    if source.startswith("hl-recurring:"):
        text = f"Hyperliquid recurring market price for {perp_of(source)}"
    provider = next((name for prefix, name in PROVIDERS if source.startswith(prefix)), None)
    if provider and text and provider.lower() not in text.lower():
        text = f"{provider} {text}"
    text = text or source or None
    if text and window is not None:
        return f"{text}, {window:g} s window"
    return text


def title_terms(title):
    for name, rx in TITLE_TERMS:
        m = rx.search(title)
        if not m:
            continue
        if name == "level":
            return {"level": _title_num(m.group(1))}
        if name == "range":
            return {"range": [_title_num(m.group(1)), _title_num(m.group(2))]}
        if name == "over":
            return {"range": [_title_num(m.group(1)), None]}
        return {"range": [None, _title_num(m.group(1))]}
    return {}


def market_of(s, now):
    fair = s["fair"] or {}
    bid, ask = s["bid"], s["ask"]
    tradable = bid is not None and ask is not None and ask - bid <= MAX_TRADABLE_SPREAD + 1e-9
    m = {
        "id": s["outcome"],
        "title": s["title"],
        "type": TYPES[s["kind"]],
        "settles": s["settles"],
        "question": s["question"],
        "fair": _p(fair.get("p")),
        "fair_method": fair.get("method"),
        "fair_confidence": fair.get("confidence"),
        "fair_single_source": fair.get("single_source"),
        "fair_flags": fair.get("flags") or [],
        "bid": bid,
        "ask": ask,
        "mid": _p(s["mid"]) if tradable else None,
        "book_tradable": tradable,
        "book_age_s": None if s["book_ts"] is None else max(0, round((now - s["book_ts"]) / 1000)),
        "volume_24h": s["volume_24h"],
        "deployer": s["deployer"],
        "settled_by": s["settled_by"],
        "settlement_risk": s["settlement_risk"],
        "rules_read": False,
        "url": f"{SITE}/m/{s['outcome']}",
    }
    m.update(title_terms(s["title"]))
    return m


def apply_detail(m, d):
    rules = d["rules"]
    if rules["threshold"] is not None and m["type"] != "range_at":
        m["level"] = _whole(rules["threshold"])
        m["inclusive"] = rules["inclusive"]
    if rules["range"] is not None:
        m["range"] = [_whole(x) for x in rules["range"]]
    m.update(rules_read=True, source=rules["source"], perp=perp_of(rules["source"]),
             settlement_source=settlement_text(rules), void_rule=rules["void_rule"])


def source_key(m):
    """What a market settles on: its perp (through any Hyperliquid price of it), or the outside feed."""
    return m["perp"] or m["source"]


ROW_KEYS = ("id", "title", "type", "level", "range", "settles_utc", "fair", "fair_method", "fair_confidence",
            "fair_single_source", "fair_flags", "bid", "ask", "mid", "book_tradable", "book_age_s", "volume_24h",
            "deployer", "settled_by", "settlement_risk", "rules_read", "perp", "settlement_source", "url")
QUOTE_KEYS = ("fair", "fair_confidence", "fair_single_source", "fair_flags", "bid", "ask", "mid", "book_age_s",
              "volume_24h", "url")
BASIS_KEYS = ("id", "title") + QUOTE_KEYS
TOUCH_KEYS = ("id",) + QUOTE_KEYS + ("rules_read", "perp", "settlement_source")


def display(m, keys=ROW_KEYS):
    row = {**m, "settles_utc": iso(m["settles"]), "volume_24h": int(m["volume_24h"])}
    return {k: row[k] for k in keys if k in row}


def open_markets(reads, base, now):
    """(markets, skipped): the coin's open price markets, less those settling within SETTLING_SOON_MS."""
    rows = [market_of(s, now) for s in reads.listing(base)]
    ahead = [m for m in rows if m["settles"] > now + SETTLING_SOON_MS]
    return ahead, len(rows) - len(ahead)


def read_rules(reads, markets, meta):
    """Settlement rules for the first DETAIL_LIMIT of these markets not read yet. A market whose
    rules could not be read keeps its title's level and `rules_read: false`."""
    todo = [m for m in markets if not m["rules_read"]][:DETAIL_LIMIT]
    if not todo:
        return
    found = reads.details([m["id"] for m in todo])
    errors = []
    for m in todo:
        d = found.get(m["id"]) or HyperoddsUnavailable(f"markets.get {m['id']}: no answer")
        if isinstance(d, dict):
            apply_detail(m, d)
        else:
            errors.append(d)
    if errors:
        meta["warnings"].append(f"settlement rules not read for {len(errors)} market(s): {errors[0]}")


def settling_on(perp, markets, meta):
    """With a dex-prefixed coin: which markets to keep, and a hint when none settles on that perp.

    Only a market's rules tell BTC from xyz:BTC, so markets known to settle elsewhere go. When no
    market read settles on `perp`, the coin's markets all settle on another symbol and every one
    goes; otherwise a market not read yet stays."""
    read = [m for m in markets if m["rules_read"]]
    off = [m for m in read if m["perp"] != perp]
    if not off:
        return (lambda m: True), None
    names = ", ".join(sorted({m["perp"] or "an outside price feed" for m in off}))
    if len(off) < len(read):
        meta["warnings"].append(f"left out {len(off)} market(s) that settle on {names}, not {perp}")
        return (lambda m: not m["rules_read"] or m["perp"] == perp), None
    meta["warnings"].append(f"none of the markets whose settlement rules were read settles on {perp}; "
                            f"they settle on {names}")
    perps = sorted(m["perp"] for m in off if m["perp"])
    hint = f"use --coin {max(perps, key=perps.count)}" if perps else None
    return (lambda m: False), hint


def cmd_markets(reads, args, now, meta):
    base, perp = parse_coin(args.coin)
    by = parse_when(args.by, now) if args.by else None
    every, skipped = open_markets(reads, base, now)
    pool = [m for m in every if (by is None or m["settles"] <= by)
            and (not args.type or m["type"] == TYPE_FLAGS[args.type])]
    if args.sort == "settling":
        ordered = sorted(pool, key=lambda m: (m["settles"], -m["volume_24h"]))
    else:
        ordered = spread_pick(pool)
    read_rules(reads, ordered if perp else ordered[:args.limit], meta)
    hint = None
    if perp:
        keep, hint = settling_on(perp, ordered, meta)
        every, pool, ordered = ([m for m in ms if keep(m)] for ms in (every, pool, ordered))
    picked = sorted(ordered[:args.limit], key=lambda m: (m["settles"], m["type"], _sort_level(m)))
    times = {}
    for m in pool:
        times[m["settles"]] = times.get(m["settles"], 0) + 1
    doc = {
        "command": "markets",
        "coin": args.coin,
        "underlying": base,
        "as_of_utc": iso(now),
        "by_utc": iso(by),
        "open_markets": len(every),
        "skipped_settling_soon": skipped,
        "matched": len(pool),
        "shown": len(picked),
        "selected_by": args.sort,
        "settlement_times": [{"settles_utc": iso(t), "markets": n}
                             for t, n in sorted(times.items())][:MAX_SETTLEMENT_TIMES_LISTED],
        "markets": [display(m) for m in picked],
    }
    if hint:
        doc["hint"] = hint
    return doc


def spread_pick(pool):
    """The pool in the order rows make the cut: the most traded market at each settlement time,
    then the next most traded at each, and so on, so a week's view is not filled by the next hour's
    markets. Busiest times go first; on a volume tie the market priced nearest 50% goes first, as
    it says most about where the price is."""
    groups = {}
    for m in sorted(pool, key=lambda m: (-m["volume_24h"], abs((m["fair"] if m["fair"] is not None else 1) - 0.5))):
        groups.setdefault(m["settles"], []).append(m)
    order = sorted(groups.values(), key=lambda g: (-sum(m["volume_24h"] for m in g), g[0]["settles"]))
    return [g[rank] for rank in range(max(map(len, order), default=0)) for g in order if rank < len(g)]


def _sort_level(m):
    if m.get("level") is not None:
        return m["level"]
    rng = m.get("range") or [None, None]
    return rng[0] if rng[0] is not None else -math.inf


MARKET_HEAD = ("id", "title", "type", "level", "range", "settles_utc", "perp", "volume_24h", "url")


def cmd_market(reads, args, now, meta):
    found = reads.details([args.id]).get(args.id)
    if isinstance(found, HyperoddsNotFound):
        return {"command": "market", "id": args.id, "found": False, "as_of_utc": iso(now)}
    if not isinstance(found, dict):
        raise found or HyperoddsUnavailable(f"markets.get {args.id}: no answer")
    s = found["summary"]
    if s["kind"] not in TYPES:
        raise UsageError(f"argument id: market {args.id} is not a price market ({s['kind']}); "
                         f"this skill reads price markets only")
    m = market_of(s, now)
    apply_detail(m, found)
    fair = found["fair"] or s["fair"]
    doc = {
        "command": "market",
        "found": True,
        "as_of_utc": iso(now),
        **display(m, MARKET_HEAD),
        "status": s["status"],
    }
    if s["status"] != "open":
        doc["status_note"] = STATUS_NOTES.get(s["status"], "not open")
    if s["result"] is not None:
        doc["result"] = s["result"]
    doc.update({
        "sides": s["sides"],
        "settlement": {
            "source": m["settlement_source"],
            "rule": rule_text(m, s["sides"]),
            "void_rule": m["void_rule"],
            "settled_by": s["settled_by"],
            "deployer": s["deployer"],
            "risk": s["settlement_risk"],
            "note": s["risk_note"],
            "stake_hype": None if s["stake_hype"] is None else round(s["stake_hype"]),
            "median_delay_s": None if s["median_delay_ms"] is None else round(s["median_delay_ms"] / 1000, 1),
        },
        "fair": fair and {
            "p": _p(fair["p"]),
            "band": [_p(fair["lo"]), _p(fair["hi"])],
            "method": fair["method"],
            "confidence": fair["confidence"],
            "single_source": fair["single_source"],
            "flags": fair["flags"],
            "sources": found["sources"],
        },
        "book": {
            "bid": m["bid"], "ask": m["ask"], "mid": m["mid"], "tradable": m["book_tradable"],
            "age_s": m["book_age_s"], "bids": found["book"]["bids"], "asks": found["book"]["asks"],
        },
        "trades_24h": s["trades_24h"],
    })
    question = found["question"]
    if question:
        doc["question"] = {"title": question["title"],
                           "outcomes": [{"id": o["outcome"], "title": o["title"], "fair": _p((o["fair"] or {}).get("p")),
                                         "bid": o["bid"], "ask": o["ask"]}
                                        for o in question["outcomes"] if o["role"] != "fallback"]}
    return doc


def rule_text(m, sides):
    yes, no = sides
    level = m.get("level")
    at = iso(m["settles"])
    if m["type"] == "above_at" and level is not None:
        if m.get("inclusive"):
            return f"{yes} if the price is at or above {fmt_level(level)} at {at}; below is {no}"
        return f"{yes} if the price is above {fmt_level(level)} at {at}; equal or below is {no}"
    if m["type"] == "touch_by" and level is not None:
        return f"{yes} if the price trades at or through {fmt_level(level)} before {at}, from either side; otherwise {no}"
    if m["type"] == "range_at" and m.get("range"):
        lo, hi = m["range"]
        if lo is None and hi is None:
            return None
        span = (f"from {fmt_level(lo)} to below {fmt_level(hi)}" if lo is not None and hi is not None
                else f"at or above {fmt_level(lo)}" if lo is not None else f"below {fmt_level(hi)}")
        return f"{yes} if the price at {at} is {span}"
    return None


def read_curve(points, x):
    """P(price > x) from (level, P(price > level)) points at one settlement time.

    Exact at a listed level, linear between the two nearest levels, and outside the listed levels
    only a bound (the curve falls as the level rises), never an extrapolation."""
    pts = sorted((lvl, p) for lvl, p in points if p is not None)
    if not pts:
        return None
    for lvl, p in pts:
        if same_level(lvl, x):
            return {"p": p, "how": "exact", "at": [lvl]}
    below = [pt for pt in pts if pt[0] < x]
    above = [pt for pt in pts if pt[0] > x]
    if below and above:
        (l0, p0), (l1, p1) = below[-1], above[0]
        return {"p": round(p0 + (p1 - p0) * (x - l0) / (l1 - l0), 4), "how": "interpolated", "at": [l0, l1]}
    if below:
        return {"p": below[-1][1], "how": "at_most", "at": [below[-1][0]]}
    return {"p": above[0][1], "how": "at_least", "at": [above[0][0]]}


def flip(read):
    if read is None:
        return None
    how = {"at_most": "at_least", "at_least": "at_most"}.get(read["how"], read["how"])
    return {**read, "p": round(1 - read["p"], 4), "how": how}


def bucket_points(buckets, key):
    """(boundary, P(price >= boundary)) from one range question; none unless every bucket has `key`."""
    if not buckets or any(b.get(key) is None or not b.get("range") for b in buckets):
        return []
    edges = sorted({e for b in buckets for e in b["range"] if e is not None})
    return [(e, round(sum(b[key] for b in buckets if b["range"][0] is not None and b["range"][0] >= e), 4))
            for e in edges]


def curve_at(markets, key):
    """Points for one settlement time and source: above-at markets (most traded per level) plus
    range buckets."""
    best = {}
    for m in markets:
        if m["type"] == "above_at" and m.get("level") is not None and m.get(key) is not None:
            if m["level"] not in best or m["volume_24h"] > best[m["level"]]["volume_24h"]:
                best[m["level"]] = m
    points = [(lvl, m[key]) for lvl, m in best.items()]
    used = {lvl: [m] for lvl, m in best.items()}
    for group in by_question(m for m in markets if m["type"] == "range_at").values():
        for lvl, p in bucket_points(group, key):
            if lvl not in used:
                points.append((lvl, p))
                used[lvl] = group
    return points, used


def by_question(markets):
    out = {}
    for m in markets:
        if m["question"] is not None:
            out.setdefault(m["question"], []).append(m)
    return out


def pick_settlement_times(markets, by):
    counts = {}
    for m in markets:
        counts[m["settles"]] = counts.get(m["settles"], 0) + 1
    times = sorted(counts)
    if by is not None:
        return [t for t in times if t <= by][-1:] + [t for t in times if t > by][:1]
    if len(times) <= MAX_SETTLEMENT_TIMES:
        return times
    per_day = {}
    for t in times:
        day = t // DAY_MS
        if day not in per_day or counts[t] >= counts[per_day[day]]:
            per_day[day] = t
    return sorted(per_day.values())[:MAX_SETTLEMENT_TIMES]


def distance(m, x):
    if m.get("level") is not None:
        return abs(m["level"] - x)
    return min((abs(e - x) for e in m.get("range") or [] if e is not None), default=math.inf)


def detail_order(priced, touches, settlement_times, x):
    """Which markets' rules to read, most needed first: any whose title gave no level; the two
    nearest x at each settlement time; the touch markets that become rows; then the rest of each
    time, nearest first. A range bucket brings its whole question."""
    unplaced = [m for m in priced + touches if "level" not in m and "range" not in m]
    by_time = [sorted((m for m in priced if m["settles"] == t), key=lambda m: distance(m, x))
               for t in settlement_times]
    ranks = [[g[r] for g in by_time if r < len(g)] for r in range(max(map(len, by_time), default=0))]
    buckets = by_question(m for m in priced if m["type"] == "range_at")
    rows = near_touches(touches, x)
    order = unplaced + with_questions(ranks[:2], buckets) + rows + with_questions(ranks[2:], buckets)
    return list({m["id"]: m for m in order}.values())


def with_questions(ranks, buckets):
    return [b for rank in ranks for m in rank for b in buckets.get(m["question"], [m])]


def cmd_implied(reads, args, now, meta):
    base, perp = parse_coin(args.coin)
    below = args.below is not None
    x = _whole(args.below if below else args.above)
    by = parse_when(args.by, now) if args.by else None
    every, skipped = open_markets(reads, base, now)
    priced = [m for m in every if m["type"] != "touch_by"]
    settlement_times = pick_settlement_times(priced, by)
    priced = [m for m in priced if m["settles"] in settlement_times]
    touches = [m for m in every if m["type"] == "touch_by"]
    read_rules(reads, detail_order(priced, touches, settlement_times, x), meta)
    touches = near_touches(touches, x)
    hint = None
    if perp:
        keep, hint = settling_on(perp, priced + touches, meta)
        every, priced, touches = ([m for m in ms if keep(m)] for ms in (every, priced, touches))
    answers = [a for t in settlement_times
               for a in answers_at([m for m in priced if m["settles"] == t], t, x, below, by, meta)]
    side = "at or below" if below else "above"
    asked = f"at the settlement on or before {iso(by)}" if by is not None else "at each settlement time"
    doc = {
        "command": "implied",
        "coin": args.coin,
        "underlying": base,
        "question": f"{base} {side} {fmt_level(x)} {asked}",
        "level": x,
        "as_of_utc": iso(now),
        "by_utc": iso(by),
        "open_markets": len(every),
        "skipped_settling_soon": skipped,
        "at_settlement": answers,
        "touch": touch_rows(touches, x, by),
    }
    if hint:
        doc["hint"] = hint
    return doc


def answers_at(group, t, x, below, by, meta):
    """One answer per source settling at t, the busiest first. A market whose rules were not read
    is never combined with another: it answers alone, and only when it is listed at x itself."""
    if not group:
        return []
    sources = {}
    for m in group:
        if m["rules_read"]:
            sources.setdefault(source_key(m), []).append(m)
    alone = [m for m in group if not m["rules_read"] and m["type"] == "above_at"
             and m.get("level") is not None and same_level(m["level"], x)]
    if alone:
        meta["warnings"].append(f"{iso(t)}: {len(alone)} market(s) at {fmt_level(x)} answered alone; "
                                f"their settlement rules were not read")
    elif not sources:
        meta["warnings"].append(f"no answer for {iso(t)}: no market's settlement rules were read, "
                                f"and none is listed at {fmt_level(x)}")
    groups = sorted(sources.values(), key=lambda g: -sum(m["volume_24h"] for m in g))
    groups += [[m] for m in sorted(alone, key=lambda m: -m["volume_24h"])]
    return [answer(g, t, x, below, by) for g in groups]


def answer(group, t, x, below, by):
    fair_points, fair_used = curve_at(group, "fair")
    mid_points, mid_used = curve_at(group, "mid")
    fair_read, mid_read = read_curve(fair_points, x), read_curve(mid_points, x)
    if below:
        fair_read, mid_read = flip(fair_read), flip(mid_read)
    basis = {}
    for read, used in ((fair_read, fair_used), (mid_read, mid_used)):
        for lvl in (read or {}).get("at", []):
            for m in used[lvl]:
                basis[m["id"]] = m
    if not basis and len(group) == 1:
        basis = {group[0]["id"]: group[0]}
    doc = {"settles_utc": iso(t)}
    if by is not None:
        doc["vs_by"] = "on_or_before" if t <= by else "after"
    doc.update(fair=fair_read, market=mid_read, rules_read=group[0]["rules_read"])
    if doc["rules_read"]:
        used = list(basis.values()) or group
        texts = sorted({m["settlement_source"] for m in used if m["settlement_source"]})
        doc["perp"] = group[0]["perp"]
        if len({m["source"] for m in used}) > 1:
            doc["settlement_source"] = texts
            doc["combined_hl_sources"] = True
        else:
            doc["settlement_source"] = texts[0] if texts else None
    doc["basis"] = [display(m, BASIS_KEYS) for m in sorted(basis.values(), key=_sort_level)]
    return doc


def near_touches(touches, x):
    """Touch markets at x, or at the nearest level each side of it. Not interpolated: a touch
    probability peaks at the current price, which the engine does not read."""
    levels = sorted({m["level"] for m in touches if m.get("level") is not None})
    near = [lvl for lvl in levels if same_level(lvl, x)]
    near = near or [lvl for lvl in levels if lvl < x][-1:] + [lvl for lvl in levels if lvl > x][:1]
    return [m for m in touches if m.get("level") in near]


def touch_rows(touches, x, by):
    rows = []
    for m in sorted(touches, key=lambda m: (m["level"], m["settles"])):
        row = {"level": m["level"], "exact": same_level(m["level"], x), "deadline_utc": iso(m["settles"]),
               **display(m, TOUCH_KEYS)}
        if by is not None:
            row["vs_by"] = "lower_bound" if m["settles"] <= by else "upper_bound"
        rows.append(row)
    return rows


def dumps(doc):
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _trimmable(doc):
    """The list `fit` takes the last item from next, or None."""
    command = doc.get("command")
    if command == "markets":
        return doc.get("markets")
    if command == "implied":
        return doc.get("touch") or doc.get("at_settlement")
    if command == "market":
        fair, book, question = doc.get("fair") or {}, doc.get("book") or {}, doc.get("question") or {}
        lists = [v for v in (question.get("outcomes"), fair.get("sources"), fair.get("flags"),
                             book.get("bids"), book.get("asks")) if v]
        return max(lists, key=lambda v: len(dumps(v)), default=None)
    return None


def fit(doc):
    """Drop trailing rows (touch rows before answers; a market's longest list first) until the JSON
    fits OUTPUT_BUDGET, and record how many went."""
    text = dumps(doc)
    dropped = 0
    while len(text) > OUTPUT_BUDGET:
        rows = _trimmable(doc)
        if not rows:
            break
        rows.pop()
        dropped += 1
        doc["truncated"] = dropped
        if doc.get("command") == "markets":
            doc["shown"] = len(doc["markets"])
        text = dumps(doc)
    return text


@contextlib.contextmanager
def wall_clock(seconds):
    """HyperoddsUnavailable once `seconds` have passed, wherever the run is.

    The client's deadline bounds each body it reads, not a server that drips its headers a byte at
    a time, so the run as a whole carries an alarm. SIGALRM exists on the Linux agent boxes; where
    it does not, or off the main thread, the client's deadline is the only bound."""
    def out_of_time(signum, frame):
        raise HyperoddsUnavailable(f"no answer within {seconds:g} s")

    try:
        previous = signal.signal(signal.SIGALRM, out_of_time)
    except (AttributeError, ValueError):
        yield
        return
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


COMMANDS = {"markets": cmd_markets, "market": cmd_market, "implied": cmd_implied}


def build_parser():
    ap = Parser(prog="outcomes.py", description="Hyperliquid HIP-4 outcome-market odds from Hyperodds (read-only).")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("markets", help="open outcome markets on one underlying")
    p.add_argument("--coin", required=True, help="Senpi symbol: BTC, HYPE, xyz:CL, xyz:SP500")
    p.add_argument("--by", help=f"only markets settling by then: {WHEN_FORMS}")
    p.add_argument("--type", choices=sorted(TYPE_FLAGS), help="above (at a time), touch (by a deadline) or range")
    p.add_argument("--limit", type=row_limit, default=DEFAULT_LIMIT, help=f"rows shown, 1 to {MAX_LIMIT}")
    p.add_argument("--sort", choices=("volume", "settling"), default="volume",
                   help="which markets make the cut: most traded (default) or soonest to settle")

    p = sub.add_parser("market", help="one market in full")
    p.add_argument("id", type=market_id, help="the market id (outcome), as in usehyperodds.com/m/<id>")

    p = sub.add_parser("implied", help="the probability outcome markets put on a level")
    p.add_argument("--coin", required=True)
    level = p.add_mutually_exclusive_group(required=True)
    level.add_argument("--above", type=price)
    level.add_argument("--below", type=price)
    p.add_argument("--by", help=f"the date or time asked about: {WHEN_FORMS}")
    return ap


def _coin_given(argv):
    for i, a in enumerate(argv):
        if a.startswith("--coin="):
            return a.split("=", 1)[1]
        if a == "--coin":
            return argv[i + 1] if i + 1 < len(argv) else ""
    return None


def run(argv, meta, reads=None, now_ms=None):
    coin = _coin_given(argv) if argv[:1] == ["market"] else None
    if coin is not None:
        raise UsageError(f"market takes a market id, not --coin; did you mean `markets --coin {coin}`?")
    args = build_parser().parse_args(argv)
    reads = reads or Reads(HyperoddsAPI())
    meta["source"] = reads.api.base_url
    now = int(time.time() * 1000) if now_ms is None else now_ms
    try:
        doc = COMMANDS[args.command](reads, args, now, meta)
    finally:
        meta["requests"] = reads.api.requests
        if reads.unreadable:
            meta["warnings"].append(f"left out {reads.unreadable} market(s) the API sent in a shape "
                                    f"this skill does not read")
    doc["meta"] = meta
    return doc


def failed(command, error, meta):
    return fit({"command": command, "error": one_line(error, 500), "meta": {**meta, "ok": False}})


def main(argv=None, reads=None, now_ms=None):
    """`reads` and `now_ms` replace the live API and clock in tests."""
    argv = sys.argv[1:] if argv is None else list(argv)
    command = argv[0] if argv and argv[0] in COMMANDS else None
    meta = {"ok": True, "source": None, "requests": 0, "warnings": []}
    try:
        with wall_clock(RUN_BUDGET_S):
            text, code = fit(run(argv, meta, reads, now_ms)), 0
    except UsageError as e:
        text, code = failed(command, str(e), meta), 2
    except HyperoddsError as e:
        text, code = failed(command, f"Hyperodds is unavailable: {e}", meta), 3
    except Exception as e:  # noqa: BLE001  the agent reads JSON, never a traceback
        text, code = failed(command, f"internal error: {type(e).__name__}: {e}", meta), 4
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
