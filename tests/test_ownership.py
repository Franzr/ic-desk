"""Tests for the all-filers ownership engine, using tiny synthetic SEC bulk 13F data sets."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
import yaml

from ic_desk import ownership
from ic_desk.ownership import (
    connect_store,
    discover_players,
    holders,
    load_dataset_zip,
    player_profile,
    rebuild_derived,
    resolve_security,
)
from ic_desk.sec_13f import (
    consensus_holdings,
    high_conviction_bets,
    list_synced_funds,
    lookup_position,
    quarterly_movers,
)

TSM, MSFT, NVDA = "874039100", "594918104", "67066G104"

SUB_H = ["ACCESSION_NUMBER", "FILING_DATE", "SUBMISSIONTYPE", "CIK", "PERIODOFREPORT"]
COVER_H = ["ACCESSION_NUMBER", "AMENDMENTTYPE", "FILINGMANAGER_NAME", "REPORTTYPE", "FORM13FFILENUMBER"]
SUMMARY_H = ["ACCESSION_NUMBER", "OTHERINCLUDEDMANAGERSCOUNT", "TABLEENTRYTOTAL", "TABLEVALUETOTAL", "ISCONFIDENTIALOMITTED"]
OTHER_H = ["ACCESSION_NUMBER", "OTHERMANAGER_SK", "CIK", "FORM13FFILENUMBER", "CRDNUMBER", "SECFILENUMBER", "NAME"]
INFO_H = ["ACCESSION_NUMBER", "INFOTABLE_SK", "NAMEOFISSUER", "TITLEOFCLASS", "CUSIP", "FIGI", "VALUE",
          "SSHPRNAMT", "SSHPRNAMTTYPE", "PUTCALL"]

NAMES = {TSM: ("TAIWAN SEMICONDUCTOR MFG LTD", "SPONSORED ADS"), MSFT: ("MICROSOFT CORP", "COM"), NVDA: ("NVIDIA CORPORATION", "COM")}


class Window:
    def __init__(self) -> None:
        self.sub: list[list[str]] = []
        self.cover: list[list[str]] = []
        self.other: list[list[str]] = []
        self.summary: list[list[str]] = []
        self.info: list[list[str]] = []
        self._sk = 0

    def filing(self, acc, cik, name, period, filed, form="13F-HR", amend="", report="13F HOLDINGS REPORT",
               file_no="", positions=(), others=(), declared=None, confidential="N"):
        self.sub.append([acc, filed, form, cik, period])
        n_declared = declared if declared is not None else len(positions)
        self.summary.append([acc, "0", str(n_declared), "0", confidential])
        self.cover.append([acc, amend, name, report, file_no])
        for o_cik, o_file, o_name in others:
            self.other.append([acc, "1", o_cik, o_file, "", "", o_name])
        for cusip, value, shares, *rest in positions:
            self._sk += 1
            issuer, cls = NAMES.get(cusip, ("NA", "NA"))
            putcall = rest[0] if rest else ""
            sh_type = rest[1] if len(rest) > 1 else "SH"
            self.info.append([acc, str(self._sk), issuer, cls, cusip, "", str(value), str(shares), sh_type, putcall])

    def write(self, path: Path) -> Path:
        def tsv(header, rows):
            return "\n".join("\t".join(r) for r in [header, *rows]) + "\n"

        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("SUBMISSION.tsv", tsv(SUB_H, self.sub))
            zf.writestr("COVERPAGE.tsv", tsv(COVER_H, self.cover))
            zf.writestr("SUMMARYPAGE.tsv", tsv(SUMMARY_H, self.summary))
            zf.writestr("OTHERMANAGER.tsv", tsv(OTHER_H, self.other))
            zf.writestr("INFOTABLE.tsv", tsv(INFO_H, self.info))
        return path


Q2, Q3 = "30-JUN-2026", "30-SEP-2026"


def build_store(tmp_path: Path) -> Path:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "funds.yaml").write_text(
        yaml.safe_dump(
            {
                "sec_user_agent": "test-agent (test@example.com)",
                "funds": [
                    {"id": "alpha", "name": "Alpha Capital", "cik": "0000000001", "style": "concentrated-quality"},
                    {"id": "gamma", "name": "Gamma Partners", "cik": "0000000003", "style": "macro"},
                    {"id": "quanty", "name": "Quanty LLC", "cik": "0000000009", "style": "quantitative"},
                ],
            }
        )
    )
    w2 = Window()  # filings for Q2 2026
    w2.filing("A-Q2", "0000000001", "ALPHA CAPITAL", Q2, "14-AUG-2026",
              positions=[(TSM, 100_000_000, 500_000), (MSFT, 100_000_000, 250_000), (NVDA, 100_000, 100)])
    w2.filing("B-Q2", "0000000002", "BETA PARTNERS", Q2, "14-AUG-2026",
              positions=[(TSM, 20_000_000, 100_000), (MSFT, 40_000_000, 100_000), (NVDA, 100_000, 100)])
    w2.filing("C-Q2", "0000000003", "GAMMA PARTNERS", Q2, "14-AUG-2026",
              positions=[(TSM, 40_000_000, 200_000)])
    w2.filing("E-Q2", "0000000005", "EPSILON THOUSANDS", Q2, "14-AUG-2026",
              positions=[(TSM, 20_000_000, 100_000), (NVDA, 100_000, 100)])
    w2.filing("F-Q2", "0000000006", "ZETA NEW", Q2, "14-AUG-2026",
              positions=[(MSFT, 400_000, 1_000), (NVDA, 100_000, 100)])
    w2.filing("G-Q2", "0000000007", "ETA AMENDS", Q2, "14-AUG-2026",
              positions=[(MSFT, 4_000_000, 10_000), (NVDA, 100_000, 100)])
    w2.filing("Q-Q2", "0000000009", "QUANTY LLC", Q2, "14-AUG-2026",
              positions=[(TSM, 2_000_000, 10_000), (MSFT, 4_000_000, 10_000)])
    w2.filing("N-Q2", "0000000010", "NORGESISH BANK", Q2, "14-AUG-2026",
              positions=[(TSM, 20_000_000, 100_000), (MSFT, 40_000_000, 100_000)])
    w2.filing("P-Q2", "0000000011", "PRN MISTAKE LLC", Q2, "14-AUG-2026",
              positions=[(TSM, 200_000, 1_000), (MSFT, 400_000, 1_000)])
    w2.filing("M-Q2", "0000000013", "MIXED UNITS BANK", Q2, "14-AUG-2026",
              positions=[(TSM, 200_000, 1_000), (MSFT, 400_000, 1_000), (NVDA, 100_000, 100)])
    w2.filing("X-Q2", "0000000012", "TIMES THOUSAND LLC", Q2, "14-AUG-2026",
              positions=[(TSM, 200_000, 1_000), (MSFT, 400_000, 1_000)])

    w3 = Window()  # filings for Q3 2026
    w3.filing("A-Q3", "0000000001", "ALPHA CAPITAL", Q3, "14-NOV-2026",
              positions=[(TSM, 150_000_000, 750_000), (MSFT, 100_000_000, 250_000), (NVDA, 100_000, 1_000),
                         (TSM, 500_000_000, 2_500_000, "Put")])
    # Beta: original still holds TSM, the later restatement exits it.
    w3.filing("B-Q3", "0000000002", "BETA PARTNERS", Q3, "10-NOV-2026",
              positions=[(TSM, 20_000_000, 100_000), (MSFT, 40_000_000, 100_000), (NVDA, 100_000, 1_000)])
    w3.filing("B-Q3A", "0000000002", "BETA PARTNERS", Q3, "20-NOV-2026", form="13F-HR/A", amend="RESTATEMENT",
              positions=[(MSFT, 40_000_000, 100_000), (NVDA, 100_000, 1_000)])
    # Gamma files a notice; Gamma Inc reports for it.
    w3.filing("C-Q3", "0000000003", "GAMMA PARTNERS", Q3, "14-NOV-2026", form="13F-NT", report="13F NOTICE",
              others=[("0000000004", "028-00004", "GAMMA INC")])
    w3.filing("D-Q3", "0000000004", "GAMMA INC", Q3, "14-NOV-2026", file_no="028-00004",
              positions=[(TSM, 60_000_000, 300_000)])
    # Epsilon reports in thousands.
    w3.filing("E-Q3", "0000000005", "EPSILON THOUSANDS", Q3, "14-NOV-2026",
              positions=[(TSM, 20_000, 100_000), (NVDA, 100, 1_000)])
    w3.filing("F-Q3", "0000000006", "ZETA NEW", Q3, "14-NOV-2026",
              positions=[(TSM, 10_000_000, 50_000), (MSFT, 400_000, 1_000), (NVDA, 100_000, 1_000)])
    w3.filing("G-Q3", "0000000007", "ETA AMENDS", Q3, "14-NOV-2026",
              positions=[(MSFT, 4_000_000, 10_000), (NVDA, 100_000, 1_000)])
    w3.filing("G-Q3A", "0000000007", "ETA AMENDS", Q3, "25-NOV-2026", form="13F-HR/A", amend="NEW HOLDINGS",
              positions=[(TSM, 2_000_000, 10_000)])
    w3.filing("H-Q3", "0000000008", "THETA FIRST TIMER", Q3, "14-NOV-2026",
              positions=[(TSM, 4_000_000, 20_000)])
    w3.filing("Q-Q3", "0000000009", "QUANTY LLC", Q3, "14-NOV-2026",
              positions=[(TSM, 4_000_000, 20_000), (MSFT, 4_000_000, 10_000)])
    # Confidential treatment: the SEC data set only has a placeholder row.
    w3.filing("N-Q3", "0000000010", "NORGESISH BANK", Q3, "14-NOV-2026",
              positions=[("000000000", 0, 0)], declared=1490, confidential="Y")
    # Principal amount (PRN) reported instead of shares on an equity CUSIP.
    w3.filing("P-Q3", "0000000011", "PRN MISTAKE LLC", Q3, "14-NOV-2026",
              positions=[(TSM, 200_000, 5_000_000, "", "PRN"), (MSFT, 400_000, 1_000)])
    # A "thousands" filing that also contains a row already in dollars (TSM): only the other rows scale.
    w3.filing("M-Q3", "0000000013", "MIXED UNITS BANK", Q3, "14-NOV-2026",
              positions=[(TSM, 200_000, 1_000), (MSFT, 400, 1_000), (NVDA, 100, 1_000)])
    # Values reported 1000x too high.
    w3.filing("X-Q3", "0000000012", "TIMES THOUSAND LLC", Q3, "14-NOV-2026",
              positions=[(TSM, 200_000_000, 1_000), (MSFT, 400_000_000, 1_000)])

    store = tmp_path / "data" / "ownership.duckdb"
    conn = connect_store(store)
    load_dataset_zip(conn, w2.write(tmp_path / "w2_form13f.zip"), "01jun2026-31aug2026_form13f.zip")
    load_dataset_zip(conn, w3.write(tmp_path / "w3_form13f.zip"), "01sep2026-30nov2026_form13f.zip")
    rebuild_derived(conn)
    conn.close()
    return store


@pytest.fixture()
def env(tmp_path: Path):
    store = build_store(tmp_path)
    return tmp_path, store


def statuses_of(result: dict, filer: str) -> str | None:
    for section in ("top_holders_by_value", "prior_holders_without_current_data", "followed_funds"):
        for h in result[section]:
            if h["filer"] == filer:
                return h["status"]
    return None


def _by_filer(result: dict, section: str = "top_holders_by_value") -> dict[str, dict]:
    return {h["filer"]: h for h in result[section]}


def test_holders_statuses_amendments_notices_and_rescaling(env) -> None:
    root, store = env
    res = holders(TSM, root=root, store=store, limit=50, min_book=0, include_passive=True)
    assert str(res["period"]) == "2026-09-30" and str(res["compared_with"]) == "2026-06-30"

    top = _by_filer(res)
    # Weight ignores the $500M put notional: 150 / (150 + 100 + 0.1) ~= 59.98%
    assert top["ALPHA CAPITAL"]["status"] == "ADDED"
    assert 59.9 < top["ALPHA CAPITAL"]["weight_pct"] < 60.0
    assert top["ALPHA CAPITAL"]["flow_usd_est"] == pytest.approx(50_000_000, rel=1e-6)
    # Values reported in thousands are rescaled to dollars.
    assert top["EPSILON THOUSANDS"]["value_usd"] == 20_000_000
    assert top["EPSILON THOUSANDS"]["status"] == "UNCHANGED"
    # NEW only when the filer filed the prior quarter; first-time filers are FIRST_SEEN.
    assert top["ZETA NEW"]["status"] == "NEW"
    assert top["THETA FIRST TIMER"]["status"] == "FIRST_SEEN"
    assert top["GAMMA INC"]["status"] == "FIRST_SEEN"
    # NEW HOLDINGS amendment adds the TSM position.
    assert top["ETA AMENDS"]["status"] == "NEW"

    # Withheld holdings are not exits; bad units are repaired.
    assert statuses_of(res, "NORGESISH BANK") == "HOLDINGS_WITHHELD"
    assert top["PRN MISTAKE LLC"]["status"] == "UNCHANGED"
    assert top["TIMES THOUSAND LLC"]["status"] == "UNCHANGED"
    assert top["TIMES THOUSAND LLC"]["value_usd"] == 200_000
    assert top["MIXED UNITS BANK"]["value_usd"] == 200_000 and top["MIXED UNITS BANK"]["status"] == "UNCHANGED"

    statuses = res["summary"]["status_counts"]
    assert statuses["EXITED"] == 1  # Beta's restatement removed TSM
    assert statuses["REPORTED_BY_OTHER"] == 1  # Gamma filed a 13F-NT

    sellers = _by_filer(res, "biggest_sellers")
    assert sellers["BETA PARTNERS"]["status"] == "EXITED"
    assert res["options"]["put"]["notional_usd"] == 500_000_000
    assert res["options"]["put"]["top"][0]["followed"] == "alpha"


def test_split_detection_prevents_false_adds(env) -> None:
    root, store = env
    res = holders(NVDA, root=root, store=store, limit=50, min_book=0, include_passive=True)
    assert res["split_adjustment"] == 10.0
    assert all(h["status"] == "UNCHANGED" for h in res["top_holders_by_value"])


def test_followed_lookup_redirects_notice_filers(env) -> None:
    root, store = env
    rows = lookup_position(TSM, include_options=True, root=root, store=store)
    by_id = {(r["fund_id"], r.get("via")): r for r in rows}
    assert by_id[("alpha", None)]["status"] == "ADDED"
    assert by_id[("alpha", None)]["options"]["put_notional_usd"] == 500_000_000
    assert by_id[("alpha", None)]["conviction_quarters"] == 2
    via = by_id[("gamma", "GAMMA INC")]
    assert via["shares_latest"] == 300_000
    assert by_id[("gamma", None)]["status"] == "REPORTED_BY_OTHER"

    funds = {f["fund_id"]: f for f in list_synced_funds(root=root, store=store) if not f.get("via")}
    assert funds["gamma"]["status"] == "NOTICE_ONLY"
    assert funds["gamma"]["reported_by"] == ["GAMMA INC"]
    assert funds["alpha"]["status"] == "FILED"


def test_followed_cross_fund_views(env) -> None:
    root, store = env
    overlap = consensus_holdings(min_funds=2, root=root, store=store)
    tsm = next(r for r in overlap["results"] if r["cusip"] == TSM)
    assert tsm["funds_holding"] == 3  # alpha, gamma via Gamma Inc, quanty
    assert consensus_holdings(min_funds=3, exclude_quants=True, root=root, store=store)["results"] == []

    bought = quarterly_movers(direction="bought", min_funds=2, root=root, store=store)
    assert any(r["cusip"] == TSM for r in bought["results"])  # alpha + quanty added

    bets = high_conviction_bets(min_weight_pct=50, root=root, store=store)
    assert {b["fund_id"] for b in bets["high_conviction_positions"]} >= {"alpha"}


def test_players_profile_and_discover(env) -> None:
    root, store = env
    prof = player_profile("alpha capital", root=root, store=store)
    assert prof["cik"] == "0000000001" and prof["followed"] == "alpha"
    assert prof["top_holdings"][0]["cusip"] == TSM

    disc = discover_players(min_book=0, min_weight=5, root=root, store=store)
    new = {(r["filer"], r["cusip"]) for r in disc["new_concentrated_positions"]}
    assert ("ZETA NEW", TSM) in new
    assert not any(r["filer"] == "THETA FIRST TIMER" for r in disc["new_concentrated_positions"])


def test_resolver_ticker_name_match_offline(env, monkeypatch) -> None:
    root, store = env
    monkeypatch.setattr(
        ownership, "_sec_tickers",
        lambda root=None: {"TSM": {"cik": "0001046179", "title": "TAIWAN SEMICONDUCTOR MANUFACTURING CO LTD"}},
    )
    conn = connect_store(store, read_only=True)
    try:
        from datetime import date

        res = resolve_security(conn, "TSM", date(2026, 9, 30), root=root, use_openfigi=False)
    finally:
        conn.close()
    assert res["cusips"] == [TSM]
    assert res["method"] == "ticker+name_match_unconfirmed"
