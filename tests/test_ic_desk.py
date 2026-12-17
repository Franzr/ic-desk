from __future__ import annotations

from pathlib import Path

from ic_desk.config import add_fund, load_funds, remove_fund
from ic_desk.db import connect
from ic_desk.library import index_local_library, search_library
from ic_desk.portfolio import (
    load_portfolio,
    monitor_portfolio,
    portfolio_status,
    remove_position,
    upsert_position,
)
from ic_desk.sec_filings import parse_form4_xml

def test_library_fts_search(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "funds.yaml").write_text("funds: []\n", encoding="utf-8")
    lib = tmp_path / "library"
    lib.mkdir()
    (lib / "oaktree_note.md").write_text(
        "Howard Marks memo: TSMC foundry scale and AI semiconductor demand remain durable.",
        encoding="utf-8",
    )

    db_file = tmp_path / "research.db"
    stats = index_local_library(root=tmp_path, db_file=db_file)
    assert stats["indexed_files"] == 1

    hits = search_library("TSMC", db_file=db_file)
    assert len(hits) == 1
    assert "oaktree_note" in hits[0]["title"]

    # Punctuation used to raise FTS5 syntax errors.
    for q in ["S&P 500", "TSMC's margins", "AT&T", "semi-cap", 'say "hello']:
        search_library(q, db_file=db_file)
    assert len(search_library("AI semiconductor", db_file=db_file)) == 1


def test_fund_source_management(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "funds.yaml").write_text("funds: []\n", encoding="utf-8")

    add_fund("lone_pine", "Lone Pine Capital", "1061165", manager="Stephen Mandel", root=tmp_path)
    _, funds = load_funds(root=tmp_path)
    assert len(funds) == 1
    assert funds[0]["cik"] == "0001061165"

    assert remove_fund("lone_pine", root=tmp_path) is True
    _, funds_after = load_funds(root=tmp_path)
    assert funds_after == []


SAMPLE_FORM4_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<ownershipDocument>
  <reportingOwner>
    <reportingOwnerId>
      <rptOwnerName>JANE DOE</rptOwnerName>
    </reportingOwnerId>
    <reportingOwnerRelationship>
      <isDirector>1</isDirector>
      <isOfficer>1</isOfficer>
      <officerTitle>Chief Financial Officer</officerTitle>
    </reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-11-10</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>10000</value></transactionShares>
        <transactionPricePerShare><value>125.50</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts>
        <sharesOwnedFollowingTransaction><value>55000</value></sharesOwnedFollowingTransaction>
      </postTransactionAmounts>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>
"""


def test_parse_form4_xml() -> None:
    parsed = parse_form4_xml(SAMPLE_FORM4_XML)
    assert parsed["insider_name"] == "JANE DOE"
    assert "Chief Financial Officer" in parsed["role"]
    assert "Director" in parsed["role"]
    assert len(parsed["transactions"]) == 1
    tx = parsed["transactions"][0]
    assert tx["code"] == "P"
    assert tx["code_label"] == "Open-Market Purchase"
    assert tx["shares"] == 10000.0
    assert tx["price_usd"] == 125.5
    assert tx["value_usd"] == 1255000.0
    assert tx["post_shares"] == 55000.0


def test_portfolio_crud_status_and_monitor(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "funds.yaml").write_text("funds: []\n", encoding="utf-8")

    # Add an active holding and a watchlist item
    upsert_position(
        "AAPL",
        name="Apple Inc.",
        asset_class="stock",
        status="CORE",
        quantity=10,
        avg_cost=300.0,
        sell_above=350.0,
        stop_below=260.0,
        tripwires=["Gross margin < 44.5%"],
        root=tmp_path,
    )
    upsert_position(
        "HG=F",
        name="Copper Futures",
        asset_class="commodity",
        status="WATCHLIST",
        quantity=0,
        buy_below=4.5,
        cot_market="COPPER",
        root=tmp_path,
    )

    loaded = load_portfolio(root=tmp_path)
    assert len(loaded["positions"]) == 2

    def fake_price(sym: str) -> dict:
        if sym == "AAPL":
            return {
                "symbol": "AAPL",
                "price": 355.0,
                "return_1m_pct": 2.0,
                "short_interest": {"shares_short": 120, "shares_short_prior_month": 100},
            }
        return {"symbol": sym, "price": 4.2, "return_1m_pct": -1.5, "short_interest": {}}

    status = portfolio_status(root=tmp_path, price_fetcher=fake_price)
    assert status["summary"]["active_holdings_count"] == 1
    assert status["summary"]["watchlist_count"] == 1
    assert status["summary"]["total_market_value"] == 3550.0
    assert status["summary"]["total_unrealized_pnl"] == 550.0
    alert_types = {(a["symbol"], a["type"]) for a in status["alerts"]}
    assert ("AAPL", "TRIM_TARGET_HIT") in alert_types
    assert ("HG=F", "BUY_TRIGGER_HIT") in alert_types

    mon = monitor_portfolio(
        days=7,
        root=tmp_path,
        price_fetcher=fake_price,
        filings_fetcher=lambda sym, limit=25: {
            "filings": [{"form": "8-K", "filing_date": "2099-01-01", "url": "https://example.com/8k"}]
        },
        form4_fetcher=lambda sym, limit=10, since=None: {
            "open_market_buys_count": 0,
            "open_market_buys_usd": 0.0,
            "open_market_sells_count": 1,
            "open_market_sells_usd": 100000.0,
            "transactions": [],
        },
        cot_fetcher=lambda q, report_type="commodity", limit=4: {"query": q, "rows": []},
        f13_lookup=lambda q, include_options=True: [],
    )
    mon_alert_types = {(a["symbol"], a["type"]) for a in mon["alerts"]}
    assert ("AAPL", "SHORT_INTEREST_SURGE") in mon_alert_types
    assert ("AAPL", "NEW_SEC_FILING") in mon_alert_types
    assert ("HG=F", "BUY_TRIGGER_HIT") in mon_alert_types

    assert remove_position("HG=F", root=tmp_path) is True
    assert len(load_portfolio(root=tmp_path)["positions"]) == 1
