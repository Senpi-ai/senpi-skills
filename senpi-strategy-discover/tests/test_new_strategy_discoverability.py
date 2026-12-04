"""Regression guard: the demand-driven strategies must surface for the way users
actually prompt for them (from senpi-strategy-creation-prompts-2026-07-13.csv).
Each is expected at rank 1 among the theme-ranked survivors; the bar asserted here
is top-3 (leaves headroom for future catalog growth). Runs offline on the bundled
catalog — no MCP. See discover.py `_configurable` (gecko) + ASSET_SYN (gold/xauusd)."""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
import discover  # noqa: E402

_CATALOG = os.path.join(HERE, "..", "catalog.json")
_RECORDS = json.load(open(_CATALOG))["skills"]


def _intent(assets=None, direction=None, exclude=None):
    return {"direction": direction, "assets": assets or [], "exclude": exclude or [],
            "budget": None, "_broadened_classes": None}


def _rank(target, itn, theme):
    res = discover.match(itn, _RECORDS)
    if theme:
        discover.apply_theme(res, theme)
    discover.fold_variants(res, _RECORDS)   # what the CLI ranks: one card per variant family
    ids = [c["id"] for c in res.get("candidates", [])]
    return (ids.index(target) + 1) if target in ids else None


# (target, intent, theme) mirroring the real user prompts
_CASES = [
    ("viper",     _intent(), "smc ict market structure"),
    ("salmon",    _intent(), "mean reversion rsi oversold buy the dip"),
    ("armadillo", _intent(), "low risk capital preservation conservative"),
    ("starling",  _intent(), "follow smart money rotation"),
    ("phalanx",   _intent(), "follow the proven cohort headcount"),
    ("phalanx",   _intent(), "proven cohort rotation divergence crowd"),
    ("phalanx",   _intent(assets=[("class", "xyz_equities")]), "follow the proven cohort headcount"),
    ("aegis",     _intent(), "dynamic hedge regime adaptive risk off"),
    ("aegis",     _intent(), "hedge for phalanx"),
    ("athena",    _intent(), "smart money hedge fund"),
    ("athena",    _intent(), "run a hedge fund"),
    ("athena",    _intent(), "follow the smart money and hedge it"),
    ("ant",       _intent(), "funding carry cash and carry harvest"),
    ("raven",     _intent(), "adaptive self tuning momentum learns"),
    ("ram",       _intent(assets=[("class", "commodities")]), "gold xauusd metals"),
    ("gecko",     _intent(assets=[("named", "VVV")]), "any coin"),
    # ── demand-driven builds from the 2026-08-04 verbatim-prompts doc ──
    # shadow was DELISTED 2026-10-12 (catalog.status=blocked): a ~2h position-state indexing lag
    # made its fresh-entry premise unreachable. squid is the replacement and reads books live.
    #   see strategies/shadow/DESIGN.md
    ("squid",    _intent(), "mirror multiple traders fresh entry copy the top traders"),
    ("rotator",  _intent(), "rebalance conviction every few hours concentrated smart money"),
    ("mandate",  _intent(), "capital preservation no leverage diversified portfolio rwa"),
    ("hare",     _intent(), "scalp btc eth session quick in and out leverage"),
    ("kite",     _intent(), "smc ict break of structure fibonacci divergence"),
    # ── dynamic pump/breakout screener (from the 2026-08-12 pump-hunter build) ──
    ("barracuda", _intent(), "pump hunter breakout momentum screener"),
    # ── manatee (2026-10-15): the two-sided large-cap mean-reversion inventory, judged at the daily close ──
    ("manatee",   _intent(), "mean reversion large caps long and short inventory"),
    ("manatee",   _intent(), "buy the dip and short the rip in the majors"),
    # ── relativity-xyz (2026-10-19): cross-sectional dispersion on the xyz board, index regime gate ──
    ("relativity-xyz", _intent(), "long-short equities dispersion relative-strength"),
    ("relativity-xyz", _intent(), "commodities indices cross-asset"),
    ("relativity-xyz", _intent(), "relative-strength leaders-laggards"),
    # ── concentrated signals variant (2026-09-25): one slot, score floor 85, 10x ──
    ("puffin",   _intent(), "one signal at a time all in high conviction"),
    ("puffin",   _intent(), "concentrated single position high leverage"),
    # ── the xyz-inclusive striker (2026-09-25): penguin with the xyz ban lifted ──
    ("pelican", _intent(), "rank jump striker stocks and crypto"),
    ("pelican", _intent(), "all markets striker tradfi and perps"),
    # ── the textbook crossover (2026-10-12): the setup users most often rebuild by hand ──
    ("moose",   _intent(), "ema crossover moving average trend following"),
    ("moose",   _intent(), "golden cross death cross"),
    ("moose",   _intent(), "simple trend following for a beginner"),
    # ── the gold breakout (2026-10-12): the market users most often build on by hand ──
    ("ibex",    _intent(), "gold breakout"),
    ("ibex",    _intent(), "donchian breakout gold"),
    ("ibex",    _intent(assets=[("class", "commodities")]), "gold xauusd metals"),
    # ── the daily dip cascade (2026-11-12): buy the hardest drop in chips / Nasdaq / S&P, else cash ──
    ("gannet",  _intent(), "buy the dip in the nasdaq"),
    ("gannet",  _intent(), "buy the crash in us stocks"),
    ("gannet",  _intent(assets=[("class", "indices")]), "oversold index rsi dip buy"),
    # ── the Nasdaq trend rider (2026-11-12): long 3x above the 40-week average, washouts only below it ──
    ("mustang", _intent(), "leveraged nasdaq trend following 200 day moving average"),
    ("mustang", _intent(assets=[("class", "indices")]), "long term nasdaq with a trend filter"),
    ("mustang-sp500", _intent(assets=[("named", "SP500")]), "s&p 500 trend following 200 day average"),
    ("mustang-semis", _intent(assets=[("named", "SOXL")]), "soxl trend following"),
    ("mustang", _intent(), "tqqq for the long term"),   # no TQQQ on the venue: its 3x Nasdaq
    # ── tech vs the trend basket (2026-11-12): Nasdaq when it leads gold/oil/fx, chips after a crash ──
    ("ocelot", _intent(), "switch between tech and managed futures trend"),
    ("ocelot", _intent(), "own tech only when it beats gold oil and currencies"),
    ("ocelot", _intent(), "tech rotation into cash"),
    # ── the quality big-tech basket (2026-11-12): ten megacaps at 2x, re-bought unless the Nasdaq is hot ──
    ("kudu", _intent(), "hold quality big tech stocks basket"),
    ("kudu", _intent(assets=[("class", "xyz_equities")]), "own the magnificent seven megacaps long term"),
    ("kudu", _intent(), "long term stock portfolio"),
    # A strategy ask that names its stocks (blind test, 16 Nov) is still a template ask: the tickers ride
    # in as --assets or in the theme words, and the basket that holds them leads either way.
    ("kudu", _intent(assets=[("named", "AAPL"), ("named", "MSFT"), ("named", "NVDA")]),
     "long-term basket of quality megacap stocks equal amounts"),
    ("kudu", _intent(), "a long-term basket of quality megacap stocks the likes of apple microsoft and nvidia "
                        "held in equal amounts"),
    # ── all-weather with trend gates (2026-11-12): five sleeves, each held only while it trends up ──
    ("yak", _intent(), "all weather portfolio with trend filter"),
    ("yak", _intent(), "diversified stocks gold commodities step out of what is falling"),
    ("yak", _intent(), "all weather portfolio"),
    # ── big-tech momentum, Nasdaq-gated (2026-11-12): strongest name when healthy, the index after a washout ──
    ("kinkajou", _intent(), "leveraged big tech momentum when the market is healthy"),
    ("kinkajou", _intent(), "magnificent seven momentum"),
    # ── the BTC/ETH dip ladder (2026-11-16): three wallets buy 10 / 20 / 30% under the 60-day high at 1x ──
    ("squirrel", _intent(), "dca dip ladder buy more as it falls"),
    ("squirrel", _intent(), "dollar cost average into btc dips"),
    # ── the same ladder buying only above the 40-week average; roughly half the budget or more in USDC (2026-11-16) ──
    ("chipmunk", _intent(), "conservative dip buyer keep cash"),
    ("chipmunk", _intent(), "buy dips but keep half in usdc"),
    # ── the volatility-regime fade (2026-12-04): fade 1h stretches from the 4h VWAP while market-wide vol runs hot ──
    ("snapback", _intent(), "fade sharp hourly spikes when the market is volatile"),
    ("snapback", _intent(), "mean reversion that only trades when volatility is high"),
    ("snapback", _intent(), "fade overreactions when the whole market is jumpy"),
    # ── the 4h squeeze breakout (2026-12-04): a quiet spell on 61 crypto / xyz markets, then the break ──
    ("volcano", _intent(), "trade the breakout after a market goes quiet"),
    ("volcano", _intent(), "bollinger band squeeze breakout"),
    ("volcano", _intent(), "4 hour squeeze breakout across crypto stocks and commodities"),
    # ── the storm sweep fade (2026-12-04): fade a failed 24-hour breakout in a volatility storm, while its
    #    own recent signals are paying ──
    ("petrel", _intent(), "a strategy that thrives on volatility"),
    ("petrel", _intent(), "fade failed breakouts when volatility spikes"),
    ("petrel", _intent(), "liquidity sweep stop hunt reversal"),
    # its 81 markets are declared in catalog.assets, so a named market keeps it (it was filtered out with [])
    ("petrel", _intent(assets=[("named", "BTC")]), "fade failed breakouts when volatility spikes"),
    ("petrel", _intent(assets=[("named", "GOLD")]), "liquidity sweep stop hunt reversal"),
]


def test_each_new_strategy_ranks_top3_for_its_prompt():
    for target, itn, theme in _CASES:
        rank = _rank(target, itn, theme)
        assert rank is not None, f"{target} was filtered OUT for its own query"
        assert rank <= 3, f"{target} ranked {rank} (>3) for its query — discoverability regressed"


def test_athena_is_the_first_pick_for_smart_money_and_hedge_fund():
    # the smart-money hedge fund template must lead both asks outright, not just place
    for theme in ("smart money hedge fund", "hedge fund", "smart money", "run a hedge fund",
                  "follow the smart money and hedge it"):
        assert _rank("athena", _intent(), theme) == 1, f"athena is not rank 1 for {theme!r}"


def test_gecko_survives_any_named_asset():
    # gecko is the configurable catch-all: it must survive a named-asset filter for a coin
    # no fixed template covers, rather than being hard-rejected.
    for coin in ("VVV", "LIT", "WIF", "PEPE"):
        res = discover.match(_intent(assets=[("named", coin)]), _RECORDS)
        ids = [c["id"] for c in res.get("candidates", [])]
        assert "gecko" in ids, f"gecko filtered out for named {coin} — configurability broken"


def test_a_universe_template_survives_a_named_market_it_trades():
    # snapback trades a fixed list of 81 markets and declares it in catalog.assets, so naming one of them
    # keeps it in the answer; with `assets: []` a named BTC filtered it out (review of #1243, 4 Dec 2026).
    for coin in ("BTC", "xyz:NVDA", "LINK"):
        rank = _rank("snapback", _intent(assets=[("named", coin)]), "fade sharp hourly spikes when the market is volatile")
        assert rank is not None and rank <= 3, f"snapback ranked {rank} for a named {coin} it trades"


def test_gold_resolves_from_gold_and_xauusd():
    w = []
    assert ("class", "commodities") in discover._norm_assets("gold", w)
    assert ("class", "commodities") in discover._norm_assets("xauusd", w)
    assert ("class", "commodities") in discover._norm_assets("XAU", w)


def test_fx_resolves_from_the_words_users_say():
    for word in ("fx", "forex", "currencies", "dollar", "DXY", "eurusd"):
        w = []
        assert ("class", "fx") in discover._norm_assets(word, w), f"{word!r} did not resolve to fx"


def test_every_catalog_asset_class_is_expressible():
    # The catalog is generated from the templates; discover's vocabulary is hand-written.
    # When they drift, the class silently stops being filterable and its domain goes empty
    # (fx did: 7 templates declared it, no user word reached it).
    declared = {c for r in _RECORDS for c in (r.get("asset_classes") or [])} - {"none"}
    assert declared <= discover.CLASS_TAGS, f"catalog classes discover cannot express: {declared - discover.CLASS_TAGS}"
    assert declared <= (discover.CRYPTO_CLASSES | discover.XYZ_CLASSES), \
        f"catalog classes with no domain: {declared - (discover.CRYPTO_CLASSES | discover.XYZ_CLASSES)}"


if __name__ == "__main__":
    test_each_new_strategy_ranks_top3_for_its_prompt()
    test_gecko_survives_any_named_asset()
    test_gold_resolves_from_gold_and_xauusd()
    test_fx_resolves_from_the_words_users_say()
    test_every_catalog_asset_class_is_expressible()
    print("ALL DISCOVERABILITY TESTS PASS")
