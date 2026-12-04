#!/usr/bin/env python3
"""Reproduce the worked example in senpi-strategy-author/references/fitting-the-exit.md.

One 4-hour squeeze-breakout rule, replayed on Hyperliquid's hourly candles with four stop sizes that share
the same `let_winners_run` rungs. Assumptions and how later runs differ: README.md next to this file.

    python3 replay.py [DATA_DIR]        # default ./hl-data

Reads each market's candles and funding from DATA_DIR, fetching whatever is missing from Hyperliquid's
public info API and saving it there. Standard library only; the first run takes about 15 minutes.
"""
import json, math, os, statistics as st, sys, time, urllib.request

# The 61 markets with at least $10M of 24-hour volume on 4 Dec 2026.
UNIVERSE = ["BTC", "ETH", "ZEC", "HYPE", "xyz:XYZ100", "xyz:ANT", "xyz:SP500", "xyz:SKHX", "SOL", "xyz:NVDA",
            "xyz:SOXL", "xyz:SNDK", "xyz:SILVER", "xyz:MU", "NEAR", "xyz:GOLD", "xyz:DRAM", "STRK", "XRP",
            "xyz:SKHY", "xyz:KORU", "xyz:SPCX", "xyz:GOOGL", "xyz:BRENTOIL", "xyz:NBIS", "xyz:SMSN", "xyz:CL",
            "xyz:MSTR", "XMR", "xyz:CRCL", "xyz:AAPL", "xyz:EWY", "xyz:META", "xyz:KIOXIA", "xyz:TSLA",
            "xyz:SNXX", "xyz:NET", "xyz:AMZN", "TRUMP", "xyz:MINIMAX", "xyz:NATGAS", "LIT", "xyz:INTC",
            "xyz:CXMT", "xyz:AMD", "PUMP", "BNB", "xyz:CRWV", "xyz:SOXS", "DOGE", "xyz:ORCL", "xyz:UNITREE",
            "ENA", "xyz:MSFT", "UNI", "xyz:ZHIPU", "ALGO", "xyz:CBRS", "VVV", "ADA", "xyz:IREN"]
H = 3600_000
FIRST_BAR = 1778421600000         # 2026-05-10 14:00 UTC, the study's first hourly bar
LAST_BAR = 1796392800000          # 2026-12-04 14:00 UTC, still forming when the study read it (clean() drops it)
FUND_FROM, FUND_TO = 1791210600000, 1796394600000   # 2026-10-05 14:30 to 2026-12-04 14:30 UTC: 1,440 rates
COST = {True: 0.0011, False: 0.0004}                                  # round trip: crypto / stock perps
LWR = ((20, 25), (30, 40), (50, 60), (75, 75), (100, 85))             # let_winners_run rungs (ROE, lock %)
STOPS = ((4, 8, "the preset as written, 4x"), (3, 15, "fitted, 3x at 15% ROE"),
         (5, 15, "tighter, 5x at 15% ROE"), (2, 15, "looser, 2x at 15% ROE"))


# ---------- data ----------
def post(body, tries=4):
    data = json.dumps(body).encode()
    for i in range(tries):
        try:
            req = urllib.request.Request("https://api.hyperliquid.xyz/info", data=data,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except Exception:
            if i == tries - 1: raise
            time.sleep(1.5 * (i + 1))

def pace(weight):                                                      # Hyperliquid allows 1,200 weight a minute
    time.sleep(weight / 1000 * 60)

def market(coin, data_dir):
    name = coin.replace(":", "_") + ".json"
    pc, pf = os.path.join(data_dir, "c1h", name), os.path.join(data_dir, "fund", name)
    if not os.path.exists(pc):
        raw = post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h",
                                                      "startTime": FIRST_BAR, "endTime": LAST_BAR + H - 1}})
        pace(20 + len(raw) / 60)
        c = [{"t": x["t"], "o": float(x["o"]), "h": float(x["h"]), "l": float(x["l"]), "c": float(x["c"])}
             for x in raw if FIRST_BAR <= x["t"] <= LAST_BAR]
        os.makedirs(os.path.dirname(pc), exist_ok=True); json.dump(c, open(pc, "w"))
    if not os.path.exists(pf):
        f, start = [], FUND_FROM
        while True:
            r = post({"type": "fundingHistory", "coin": coin, "startTime": start, "endTime": FUND_TO})
            pace(20 + len(r) / 20)
            f += [{"t": x["time"], "f": float(x["fundingRate"])} for x in r]
            if len(r) < 500: break
            start = r[-1]["time"] + 1
        os.makedirs(os.path.dirname(pf), exist_ok=True); json.dump(f, open(pf, "w"))
    return json.load(open(pc)), [x["f"] for x in json.load(open(pf))]

def clean(c):
    """Drop the still-forming last bar; stop at a one-bar move over 40% (a split), keeping what came before."""
    out = []
    for x in c[:-1]:
        if out and abs(x["c"] / out[-1]["c"] - 1) > 0.4:
            return out if len(out) > 200 else None
        out.append(x)
    return out


# ---------- the rule and the exit ----------
def roll_sd(r, n):
    out = [None] * len(r); s = s2 = 0.0
    for i, x in enumerate(r):
        s += x; s2 += x * x
        if i >= n: y = r[i - n]; s -= y; s2 -= y * y
        if i >= n - 1:
            m = s / n; out[i] = math.sqrt(max(s2 / n - m * m, 1e-18))
    return out

def replay(c, i, d, risk, tiers, max_bars=240):
    """Enter at bar i+1's open; stop at 1R; DSL rungs: once the best gain reaches a trigger (in R), the floor is
    entry + lock% of that best gain, and the floor only rises. Returns (R, exit bar)."""
    e = c[i + 1]["o"]; stop = e * (1 - d * risk); hw = 0.0
    end = min(len(c), i + 1 + max_bars)
    for j in range(i + 1, end):
        b = c[j]
        if (d > 0 and b["l"] <= stop) or (d < 0 and b["h"] >= stop):
            px = stop if not ((d > 0 and b["o"] < stop) or (d < 0 and b["o"] > stop)) else b["o"]
            return d * (px / e - 1) / risk, j
        hw = max(hw, d * ((b["h"] if d > 0 else b["l"]) / e - 1) / risk)
        for trig, lock in tiers:
            if hw >= trig:
                fl = e * (1 + d * (lock / 100) * hw * risk)
                if (d > 0 and fl > stop) or (d < 0 and fl < stop): stop = fl
    return d * (c[end - 1]["c"] / e - 1) / risk, end - 1

def squeeze_breakouts(coin, c, fund_rate, lev, ml):
    crypto = not coin.startswith("xyz:")
    bars = []
    for k, x in enumerate(c):
        if (x["t"] // H) % 4 == 3:                                     # the 1h bar that closes a UTC 4h bar
            g = c[k - 3:k + 1]
            if len(g) == 4: bars.append(dict(h=max(y["h"] for y in g), l=min(y["l"] for y in g), c=x["c"], k=k))
    cl = [b["c"] for b in bars]
    r1 = [0.0] + [math.log(c[k]["c"] / c[k - 1]["c"]) for k in range(1, len(c))]; sd168 = roll_sd(r1, 168)
    tr = [max(b["h"] - b["l"], abs(b["h"] - bars[n - 1]["c"]), abs(b["l"] - bars[n - 1]["c"])) if n else b["h"] - b["l"]
          for n, b in enumerate(bars)]
    atr = [None] * len(bars); bbw = [None] * len(bars)
    for n in range(20, len(bars)):
        atr[n] = st.fmean(tr[n - 13:n + 1])
        w = cl[n - 19:n + 1]; bbw[n] = 4 * st.pstdev(w) / st.fmean(w)
    risk = ml / 100 / lev; tiers = tuple((trig / ml, lock) for trig, lock in LWR)
    out = []; busy = -1; squeeze_at = -99
    for n in range(230, len(bars) - 1):
        k = bars[n]["k"]
        if k <= busy or sd168[k] is None: continue
        past = [x for x in atr[n - 180:n] if x]
        if bbw[n] <= 1.05 * min(bbw[n - 42:n]) and past and atr[n] <= 0.8 * st.median(past): squeeze_at = n
        if n - squeeze_at > 3: continue
        hi6 = max(b["h"] for b in bars[n - 6:n]); lo6 = min(b["l"] for b in bars[n - 6:n])
        d = 1 if cl[n] > hi6 else -1 if cl[n] < lo6 else 0
        if not d: continue
        R, j = replay(c, k, d, risk, tiers)
        held = j - k
        out.append(dict(R=R - COST[crypto] / risk - d * fund_rate * held / risk, t0=c[k]["t"], t1=c[j]["t"],
                        u=coin, side="L" if d > 0 else "S"))
        busy = j
    return out

def portfolio(cands, slots=4, risk_pct=1.0, max_same_side=3):
    # eq and mdd move only when a trade closes: mdd is closed-trade drawdown (open positions are not
    # marked to market, so a loss that recovers before the close never shows in it).
    eq = peak = 100.0; mdd = 0.0; openp = []; taken = 0
    for x in sorted(cands, key=lambda x: x["t0"]):
        for p in sorted([p for p in openp if p["t1"] <= x["t0"]], key=lambda p: p["t1"]):
            eq += p["stake"] * p["R"]; openp.remove(p); peak = max(peak, eq); mdd = min(mdd, eq / peak - 1)
        if len(openp) >= slots or any(p["u"] == x["u"] for p in openp): continue
        if sum(p["side"] == x["side"] for p in openp) >= max_same_side: continue
        openp.append(dict(x, stake=eq * risk_pct / 100)); taken += 1
    for p in sorted(openp, key=lambda p: p["t1"]):
        eq += p["stake"] * p["R"]; peak = max(peak, eq); mdd = min(mdd, eq / peak - 1)
    return taken, eq - 100, mdd * 100


def main(argv):
    data_dir = argv[1] if len(argv) > 1 else "hl-data"
    markets = {}
    for coin in UNIVERSE:
        try:
            c, f = market(coin, data_dir)
        except Exception as e:
            print(f"skip {coin}: {e!r}", file=sys.stderr); continue
        c = clean(c)
        if c and len(c) > 1500:
            crypto = not coin.startswith("xyz:")
            markets[coin] = (c, st.fmean(f) if f else (0.0000125 if crypto else 0.0))
    print(f"{len(markets)} markets with at least 1,500 hourly bars")
    print(f"{'stop':>6}  {'trades':>6}  {'result':>8}  {'closed-trade DD':>15}  exit")
    for lev, ml, label in STOPS:
        cands = [t for coin, (c, fr) in markets.items() for t in squeeze_breakouts(coin, c, fr, lev, ml)]
        n, ret, dd = portfolio(cands)
        print(f"{ml / lev:5.1f}%  {n:>6}  {ret:+7.1f}%  {dd:14.1f}%  {label}")


if __name__ == "__main__":
    main(sys.argv)
