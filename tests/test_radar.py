"""Tests for the market radar (stubbed SEC/CFTC sources)."""

from __future__ import annotations

from pathlib import Path

import yaml

from ic_desk import radar
from ic_desk.radar import (
    _issuer_priority,
    _portfolio_hits,
    parse_display_name,
    render_radar_markdown,
    scan_cot_extremes,
    scan_stake_filings,
)


def _hit(adsh: str, form: str, names: list[str], day: str = "2026-12-15") -> dict:
    return {
        "_id": f"{adsh}:primary_doc.xml",
        "_source": {"adsh": adsh, "form": form, "file_date": day, "display_names": names,
                    "ciks": [n.split("CIK ")[1].rstrip(")") for n in names]},
    }


def test_parse_display_name() -> None:
    d = parse_display_name("Nexxen International Ltd.  (NEXN, NEXNF)  (CIK 0001849396)")
    assert d == {"name": "Nexxen International Ltd.", "tickers": ["NEXN", "NEXNF"], "cik": "0001849396"}
    assert parse_display_name("Mithaq Capital SPC  (CIK 0001834600)")["tickers"] == []


def test_scan_stake_filings_orders_and_filters(tmp_path: Path) -> None:
    def efts_all(forms, start, end, ua, max_pages):
        if "SCHEDULE 13D" in forms:
            return [
                _hit("a1", "SCHEDULE 13D/A", ["Old Co  (OLD)  (CIK 0000000001)", "Activist LP  (CIK 0000000101)"], "2026-12-16"),
                _hit("a2", "SCHEDULE 13D", ["New Co  (NEW)  (CIK 0000000002)", "Activist LP  (CIK 0000000101)"], "2026-12-10"),
                _hit("a3", "SCHEDULE 13D", ["Newer Co  (NWR)  (CIK 0000000003)", "Other LP  (CIK 0000000102)"], "2026-12-14"),
            ], 3
        return [
            _hit("g1", "SCHEDULE 13G", ["Target Inc  (TGT1)  (CIK 0000000004)", "VANGUARD GROUP INC  (CIK 0000000201)"]),
            _hit("g2", "SCHEDULE 13G", ["Target Inc  (TGT1)  (CIK 0000000004)", "Viking Global  (CIK 0000000202)"]),
            _hit("g3", "SCHEDULE 13G/A", ["Target Inc  (TGT1)  (CIK 0000000004)", "Viking Global  (CIK 0000000202)"]),
        ], 3

    res = scan_stake_filings(7, root=tmp_path, user_agent="t", efts_all=efts_all)
    forms = [(r["form"], r["subject"]["name"]) for r in res["activist_13d"]["filings"]]
    assert forms == [("SCHEDULE 13D", "Newer Co"), ("SCHEDULE 13D", "New Co"), ("SCHEDULE 13D/A", "Old Co")]
    assert res["activist_13d"]["originals"] == 2
    new = res["new_5pct_holders"]["non_passive_new"]
    assert [r["filers"][0]["name"] for r in new] == ["Viking Global"]  # index filer and amendment dropped


def test_issuer_priority_prefers_cluster_sized_issuers() -> None:
    order = sorted([(30, False), (1, False), (4, False), (2, True), (12, False)], key=lambda x: _issuer_priority(*x))
    assert order == [(2, True), (4, False), (1, False), (12, False), (30, False)]


def test_scan_cot_extremes_flags(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "assets.yaml").write_text(yaml.safe_dump({"assets": {
        "gold": {"name": "Gold", "cot": "GOLD", "cot_report": "commodity"},
        "yen": {"name": "USD/JPY", "cot": "YEN", "cot_report": "financial", "cot_note": "long JPY"},
        "uranium": {"name": "Uranium", "cot": ""},
    }}))

    def cot(market, report_type="auto", limit=2):
        pct = {"GOLD": 50.0, "YEN": 3.0}[market]
        key = "managed_money_net (speculators)" if report_type == "commodity" else "leveraged_funds_net (hedge funds)"
        return {"market": market, "latest_report_date": "2026-12-14", "positioning": {
            key: {"latest": 10, "change_4w": 1, "percentile": pct, "zscore": -2.5 if pct < 10 else 0.1},
            "dealer_net (banks)": {"percentile": 60.0}}}

    res = scan_cot_extremes(root=tmp_path, cot_fetcher=cot)
    assert [a["asset"] for a in res["assets"]] == ["yen", "gold"]  # flagged first, uranium has no COT
    assert res["assets"][0]["flags"] == ["speculators near 3y max short", "z-score -2.5"]
    assert res["assets"][1]["flags"] == []


def test_portfolio_hits_and_markdown() -> None:
    r = {
        "generated_at": "2026-12-16T00:00:00", "days": 7,
        "stakes": {
            "activist_13d": {"total_filings": 1, "originals": 1, "filings": [
                {"accession": "a", "form": "SCHEDULE 13D", "file_date": "2026-12-15",
                 "subject": {"name": "Apple Inc", "tickers": ["AAPL"], "cik": "1"},
                 "filers": [{"name": "Activist LP", "cik": "2"}], "url": "u"}]},
            "new_5pct_holders": {"scanned": 0, "non_passive_new": [], "all_rows": []},
        },
        "insider_buying": {"filings_parsed": 1, "form4_filings_in_window": 1, "results": [
            {"ticker": "GLD", "cluster": True, "insiders": 2, "total_bought_usd": 5e5, "transactions": []}]},
        "cot_extremes": {"assets": []}, "tracked_players": {"funds_with_filings": []},
        "recent_voices": [], "data_gaps": [],
    }
    hits = _portfolio_hits(r, {"AAPL": "WATCHLIST", "GLD": "CORE"})
    assert {(h["symbol"], h["section"]) for h in hits} == {("AAPL", "activist_13d"), ("GLD", "insider_buying")}
    r["portfolio_hits"] = hits
    md = render_radar_markdown(r)
    assert "## 1. Touching your portfolio or watchlist" in md and "Activist LP" in md and "## Data gaps" in md


def test_build_radar_records_gaps(monkeypatch, tmp_path: Path) -> None:
    def boom(*a, **k):
        raise RuntimeError("SEC down")

    monkeypatch.setattr(radar, "scan_stake_filings", boom)
    r = radar.build_radar(sections={"stakes"}, root=tmp_path)
    assert r["data_gaps"][0]["section"] == "stakes" and r["stakes"] is None
