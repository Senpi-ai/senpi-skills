#!/usr/bin/env python3
""""How much can I withdraw" is the main wallet's Hyperliquid withdrawable, `embedded_wallet.idle_hl_usdc`.

senpi-backend fills the portfolio's `total_in_hyperliquid` from the funding wallet's Hyperliquid `withdrawable`,
the same figure the app's Withdraw dialog uses as its limit, and the engine copies it into `idle_hl_usdc`. The
text an agent reads routes the question there, and never tells it the whole idle amount (spot and EVM USDC
included) or `total_withdrawable` (idle inside strategies) can be withdrawn.

    python3 -m pytest senpi-portfolio/tests/test_withdrawable_wording.py
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.normpath(os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(SKILL, "scripts"))
import portfolio  # noqa: E402


def _read(rel):
    with open(os.path.join(SKILL, rel), encoding="utf-8") as f:
        return f.read()


def test_skill_and_output_fields_route_withdrawable_to_idle_hl_usdc():
    assert "Withdrawable: `embedded_wallet.idle_hl_usdc`." in _read("SKILL.md")
    fields = _read("references/output-fields.md")
    assert "`idle_hl_usdc` is the main wallet's Hyperliquid withdrawable" in fields
    assert 'the answer to "how much can I withdraw"' in fields


def test_no_text_says_the_whole_idle_amount_can_be_withdrawn():
    for rel in ("SKILL.md", "references/analysis-framework.md", "references/output-contract.md"):
        text = _read(rel)
        assert "Withdraw any of it to your bank" not in text, rel
        assert "any of it can be withdrawn to your bank" not in text, rel
        assert "ready to deploy or withdraw" not in text, rel


def test_idle_hl_usdc_is_the_portfolio_total_in_hyperliquid_not_idle_total():
    """$80 withdrawable on Hyperliquid, $30 USDC on Base, $0.000001 idle inside strategies."""
    fixture = {
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"portfolio": {
            "total_balance_usd": 110.0, "total_allocated_in_strategy": 0, "total_withdrawable": 0.000001,
            "total_in_hyperliquid": 80.0, "total_spot_usd_in_hyperliquid": 0,
            "token_balances": [{"tokenSymbol": "USDC", "balanceInUSD": 30.0, "chainId": 8453}]}},
        "strategy_list": {"strategies": []},
    }
    res = portfolio.run(portfolio._FixtureClient(fixture), want_market=False)
    emb = res["embedded_wallet"]
    assert emb["idle_hl_usdc"] == 80.0
    assert emb["idle_total"] == 110.0
