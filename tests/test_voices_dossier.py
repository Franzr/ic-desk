"""Tests for voices (quotes, verification, filing excerpts, targets), COT stats, Form 4 plans and the dossier."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from ic_desk.dossier import build_dossier, render_markdown, save_dossier
from ic_desk.sec_filings import _positioning_stats, parse_form4_xml
from ic_desk.voices import (
    add_voice,
    company_search_name,
    extract_mentions,
    list_voices,
    quote_in_text,
    remove_voice,
    short_filer_name,
    voice_targets,
    voices_summary,
)


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "funds.yaml").write_text(
        yaml.safe_dump(
            {
                "sec_user_agent": "test (test@example.com)",
                "funds": [
                    {"id": "alpha", "name": "Alpha Capital", "cik": "0000000001", "style": "concentrated", "manager": "Ann Alpha"},
                    {"id": "mm", "name": "Market Maker LLC", "cik": "0000000002", "style": "quant-market-maker"},
                ],
            }
        )
    )
    (tmp_path / "config" / "assets.yaml").write_text(
        yaml.safe_dump(
            {
                "assets": {
                    "gold": {
                        "name": "Gold", "asset_class": "commodity", "symbol": "GC=F", "aliases": ["XAU", "GLD"],
                        "cot": "GOLD - COMMODITY EXCHANGE INC.", "cot_report": "commodity",
                        "proxies": ["GLD", "XYZ=123456789"], "voices": ["World Gold Council"],
                    }
                }
            }
        )
    )
    return tmp_path


# --- quote verification -------------------------------------------------------

def test_quote_in_text_ignores_case_punctuation_and_handles_ellipsis() -> None:
    page = "<p>“We think TSMC’s pricing power is underestimated,” she said. Later: margins will hold above 55%.</p>"
    assert quote_in_text("we think TSMC's pricing power is underestimated", page)
    assert quote_in_text("We think TSMC's pricing power ... margins will hold above 55%", page)
    assert not quote_in_text("margins will hold ... We think TSMC", page)  # fragments out of order
    assert not quote_in_text("pricing power is overestimated", page)


def test_add_voice_verifies_against_source(root: Path) -> None:
    db = root / "research.db"
    page = "In our letter we wrote: semiconductors remain our largest overweight."
    ok = add_voice("tsm", quote="semiconductors remain our largest overweight", speaker="Ann Alpha",
                   organization="Alpha Capital", stance="bullish", source_url="https://example.com/l",
                   published_date="2026-11-01", source_type="letter", root=root, db_file=db,
                   fetcher=lambda url: page)
    assert ok["verified"] == 1 and ok["asset"] == "TSM"
    bad = add_voice("TSM", quote="we are selling everything", stance="bearish", source_url="https://example.com/l",
                    root=root, db_file=db, fetcher=lambda url: page)
    assert bad["verified"] == 0 and "NOT found" in bad["verify_note"]

    def boom(url: str) -> str:
        raise RuntimeError("403 paywall")

    unk = add_voice("TSM", quote="x y z", stance="neutral", source_url="https://example.com/p",
                    root=root, db_file=db, fetcher=boom)
    assert unk["verified"] is None and "could not fetch" in unk["verify_note"]

    blocked = add_voice("TSM", quote="x y z", stance="neutral", source_url="https://example.com/b",
                        root=root, db_file=db, fetcher=lambda url: "  ")  # bot challenge: empty body
    assert blocked["verified"] is None and "no readable text" in blocked["verify_note"]

    with pytest.raises(ValueError):
        add_voice("TSM", quote="q", stance="moon", root=root, db_file=db, verify=False)

    summary = voices_summary("TSM", db_file=db)
    assert summary["count"] == 4 and summary["verified"] == 1 and summary["failed_verification"] == 1
    assert len(list_voices("TSM", verified_only=True, db_file=db)) == 1
    assert remove_voice(bad["id"], db_file=db)
    assert voices_summary("TSM", db_file=db)["count"] == 3


# --- filing excerpts -----------------------------------------------------------

def test_extract_mentions_keeps_commentary_and_drops_tables() -> None:
    text = (
        "Top Ten Holdings Table Summary Holding Name Percentage of Total Net Assets Taiwan Semiconductor 11.3 % "
        "Samsung 9.9 % SK hynix 5.1 %. "
        "Taiwan Semiconductor was the largest contributor to performance as AI demand lifted results. "
        "We added to the position on weakness. "
        "The accompanying notes are an integral part of these financial statements for Taiwan Semiconductor holdings."
    )
    out = extract_mentions(text, [r"Taiwan Semiconductor"])
    assert len(out) == 1
    assert out[0].startswith("Taiwan Semiconductor was the largest contributor")
    assert "We added to the position" in out[0]


def test_name_helpers() -> None:
    assert company_search_name("TAIWAN SEMICONDUCTOR MANUFACTURING CO LTD") == "Taiwan Semiconductor Manufacturing"
    assert company_search_name("APPLE INC") == "Apple Inc"
    assert company_search_name("NVIDIA CORP") == "Nvidia"
    assert short_filer_name("D. E. Shaw & Co., Inc.") == "D. E. Shaw"
    assert short_filer_name("LONE PINE CAPITAL LLC") == "LONE PINE CAPITAL"


def test_voice_targets_prioritise_discretionary_holders(root: Path) -> None:
    holders = {
        "period": "2026-09-30",
        "followed_funds": [
            {"cik": "0000000001", "filer": "ALPHA CAPITAL LLC", "category": "fundamental", "followed": "alpha",
             "status": "NEW", "weight_pct": 6.0, "shares_change_pct": None, "book_usd": 5e9},
            {"cik": "0000000002", "filer": "MARKET MAKER LLC", "category": "market_maker", "followed": "mm",
             "status": "ADDED", "weight_pct": 0.5, "book_usd": 5e11},
        ],
        "conviction_holders": [
            {"cik": "0000000003", "filer": "INDEX GIANT", "category": "index_or_broad", "status": "ADDED",
             "weight_pct": 3.0, "book_usd": 1e12},
            {"cik": "0000000004", "filer": "QUIET VALUE LP", "category": "concentrated", "status": "UNCHANGED",
             "weight_pct": 12.0, "book_usd": 2e9},
        ],
        "biggest_buyers": [], "biggest_sellers": [], "new_positions": [], "exits": [],
    }
    res = voice_targets(holders, ticker="TSM", company="Taiwan Semiconductor", root=root, db_file=root / "r.db")
    names = [t["filer"] for t in res["targets"]]
    assert names == ["ALPHA CAPITAL LLC", "QUIET VALUE LP"]  # market maker and index fund skipped
    assert res["targets"][0]["search_queries"][0].startswith('"Ann Alpha"')


# --- COT and Form 4 --------------------------------------------------------------

def test_positioning_stats_percentile_and_changes() -> None:
    values = [100, 90, 80, 70, 60, 50, 40, 30, 20, 10]  # newest first
    st = _positioning_stats(values)
    assert st["latest"] == 100 and st["percentile"] == 100.0
    assert st["change_1w"] == 10 and st["change_4w"] == 40
    assert st["min"] == 10 and st["max"] == 100 and st["zscore"] > 1.5


def test_form4_rule_10b5_1_flag() -> None:
    xml = b"""<?xml version="1.0"?><ownershipDocument>
      <aff10b5One>1</aff10b5One>
      <reportingOwner><reportingOwnerId><rptOwnerName>Doe Jane</rptOwnerName></reportingOwnerId>
        <reportingOwnerRelationship><isOfficer>1</isOfficer><officerTitle>CFO</officerTitle></reportingOwnerRelationship>
      </reportingOwner>
      <nonDerivativeTable><nonDerivativeTransaction>
        <transactionDate><value>2026-11-01</value></transactionDate>
        <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
        <transactionAmounts><transactionShares><value>100</value></transactionShares>
          <transactionPricePerShare><value>50</value></transactionPricePerShare>
          <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode></transactionAmounts>
      </nonDerivativeTransaction></nonDerivativeTable></ownershipDocument>"""
    parsed = parse_form4_xml(xml)
    assert parsed["rule_10b5_1_plan"] is True
    assert parsed["transactions"][0]["value_usd"] == 5000.0


# --- dossier -----------------------------------------------------------------------

HOLDERS_STUB = {
    "security": {"cusips": ["874039100"], "issuer": "TAIWAN SEMICONDUCTOR", "method": "cusip", "price_period_end": 100.0},
    "period": "2026-09-30", "compared_with": "2026-06-30", "split_adjustment": None,
    "summary": {
        "holders_now": 2, "status_counts": {"NEW": 1, "ADDED": 1}, "value_held_usd": 3e9,
        "top10_holders_share_of_13f_value_pct": 100.0, "net_flow_usd_est_comparable_filers": 1e9,
        "by_category": {"concentrated": {"holders": 2, "value_usd": 3e9, "net_flow_usd_est": 1e9, "buyers": 2,
                                         "sellers": 0, "new": 1, "exited": 0}},
    },
    "top_holders_by_value": [], "conviction_holders": [
        {"cik": "0000000004", "filer": "QUIET VALUE LP", "category": "concentrated", "followed": None, "status": "NEW",
         "weight_pct": 12.0, "prev_weight_pct": 0.0, "value_usd": 2e9, "flow_usd_est": 2e9, "book_usd": 1.6e10},
    ],
    "biggest_buyers": [], "biggest_sellers": [], "new_positions": [], "exits": [],
    "prior_holders_without_current_data": [], "followed_funds": [], "followed_funds_not_holding": [],
    "options": {}, "notes": ["13F lags 45 days."],
}


def _stock_sources(fail_insiders: bool = False):
    def form4(*a, **k):
        if fail_insiders:
            raise RuntimeError("SEC timeout")
        return {"since": "2026-09-17", "open_market_buys_count": 1, "open_market_buys_usd": 1e6,
                "open_market_sells_count": 0, "open_market_sells_usd": 0.0, "planned_10b5_1_sells_usd": 0.0,
                "discretionary_sells_usd": 0.0, "by_insider": [], "transactions": []}

    return {
        "sec_tickers": lambda root=None: {"TSM": {"cik": "0001046179", "title": "TAIWAN SEMICONDUCTOR MANUFACTURING CO LTD"},
                                          "XYZ": {"cik": "0000000099", "title": "XYZ CORP"}},
        "market": lambda sym: {"name": "Taiwan Semi", "price": 300.0, "quote_type": "EQUITY", "short_interest": {}},
        "holders": lambda *a, **k: HOLDERS_STUB,
        "filings": lambda *a, **k: {"entity_name": "TSMC", "filings": [
            {"form": "10-K", "filing_date": "2026-11-01", "url": "u1", "items": []},
            {"form": "8-K", "filing_date": "2099-01-01", "url": "u2", "items": ["2.02"]}]},
        "form4": form4,
        "stakes": lambda *a, **k: {"filings": [], "company_stakes_in_others": []},
        "mentions": lambda *a, **k: {"total_hits": 1, "documents": [
            {"filer": "FUND X", "form": "N-CSR", "file_date": "2026-11-01", "url": "u3",
             "excerpts": ["Taiwan Semiconductor was our top contributor."]}]},
        "voices": lambda asset: {"count": 0, "verified": 0, "failed_verification": 0, "unchecked": 0, "by_stance": {}, "voices": []},
        "library": lambda *a, **k: [],
        "cot": lambda *a, **k: {},
        "street": lambda *a, **k: {"latest_by_firm": [], "rating_mix_latest": {"buy": 0, "hold": 0, "sell": 0, "other": 0}},
    }


def test_build_dossier_stock_and_markdown(root: Path) -> None:
    d = build_dossier("TSM", root=root, sources=_stock_sources(fail_insiders=True))
    assert d["asset_class"] == "stock" and d["company_search_name"] == "Taiwan Semiconductor Manufacturing"
    assert d["ownership"]["conviction_holders"][0]["filer"] == "QUIET VALUE LP"
    assert d["voice_targets"]["targets"][0]["filer"] == "QUIET VALUE LP"
    assert any(g["section"] == "insiders_form4" for g in d["data_gaps"])  # failure recorded, not raised
    md = render_markdown(d)
    for heading in ("## 1. Market snapshot", "## 2. Ownership", "## 3. Insiders", "## 4. 5%+ holders",
                    "## 6. Voices", "## Data gaps", "insiders_form4"):
        assert heading in md
    assert "> Taiwan Semiconductor was our top contributor." in md
    paths = save_dossier(d, root=root)
    assert Path(paths["markdown"]).name == "tsm-dossier.md" and Path(paths["json"]).exists()


def test_build_dossier_missing_price_is_a_gap(root: Path) -> None:
    src = _stock_sources()
    src["market"] = lambda sym: {"name": sym, "price": None, "short_interest": {}}
    d = build_dossier("XYZ", root=root, sources=src, filing_voices=False)
    assert any(g["section"] == "market" for g in d["data_gaps"])


def test_build_dossier_commodity_uses_cot_and_proxies(root: Path) -> None:
    calls: list[str] = []
    src = _stock_sources()

    def holders_stub(query, **k):
        calls.append(query)
        return HOLDERS_STUB

    src["holders"] = holders_stub
    src["cot"] = lambda market, report_type="auto", limit=6: {
        "market": market, "report_type": "disaggregated_commodities", "latest_report_date": "2026-12-08",
        "positioning": {"managed_money_net": {"latest": 5, "change_1w": 1, "change_4w": 2, "change_13w": 3,
                                              "percentile": 95.0, "zscore": 2.0, "min": 0, "max": 5}},
        "other_matching_markets": [], "note": "n",
    }
    d = build_dossier("xau", root=root, sources=src)
    assert d["asset_class"] == "commodity" and d["asset_id"] == "gold"
    assert calls == ["GLD", "123456789"]  # TICKER=CUSIP proxies look up the CUSIP
    assert set(d["proxy_ownership"]) == {"GLD", "XYZ"}
    md = render_markdown(d)
    assert "GOLD - COMMODITY EXCHANGE INC." in md and "### GLD" in md and "World Gold Council" in md
