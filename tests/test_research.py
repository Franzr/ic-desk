"""Tests for research-firm tracking: rating buckets, firm matching, Street view and coverage gaps."""

from __future__ import annotations

from pathlib import Path

import yaml

from ic_desk.research import grade_bucket, match_firm, research_coverage, street_view

FIRMS = [
    {"id": "goldman_sachs", "name": "Goldman Sachs", "category": "sell_side", "yahoo_names": ["Goldman Sachs"],
     "priority": 1, "access": "mixed", "covers": ["equities", "tech"], "public": ["goldmansachs.com/insights", "Top of Mind"]},
    {"id": "jpmorgan", "name": "J.P. Morgan", "category": "sell_side", "yahoo_names": ["JP Morgan"],
     "priority": 1, "access": "mixed", "covers": ["equities"], "public": ["jpmorgan.com/insights/global-research"]},
    {"id": "blackrock", "name": "BlackRock Investment Institute", "category": "asset_manager", "yahoo_names": [],
     "priority": 1, "access": "public", "covers": ["equities", "ai", "crypto"], "public": ["blackrock.com/corporate/insights"]},
    {"id": "eia", "name": "US Energy Information Administration", "category": "official", "yahoo_names": [],
     "priority": 2, "access": "public", "covers": ["energy"], "public": ["eia.gov"]},
]


def _root(tmp_path: Path) -> Path:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "research_firms.yaml").write_text(yaml.safe_dump({"firms": FIRMS}))
    return tmp_path


def test_grade_bucket() -> None:
    assert grade_bucket("Overweight") == "buy" and grade_bucket("Market Perform") == "hold"
    assert grade_bucket("Underweight") == "sell" and grade_bucket("") == "other"


def test_match_firm() -> None:
    assert match_firm("JP Morgan", FIRMS)["id"] == "jpmorgan"
    assert match_firm("Goldman Sachs Research", FIRMS)["id"] == "goldman_sachs"
    assert match_firm("BlackRock", FIRMS)["id"] == "blackrock"
    assert match_firm("Nomura", FIRMS) is None
    firms = FIRMS + [{"id": "jpm_am", "name": "J.P. Morgan Asset Management", "yahoo_names": []},
                     {"id": "gsam", "name": "Goldman Sachs Asset Management", "yahoo_names": []}]
    assert match_firm("J.P. Morgan Asset Management", firms)["id"] == "jpm_am"
    assert match_firm("JP Morgan", firms)["id"] == "jpmorgan"
    assert match_firm("Goldman Sachs", firms)["id"] == "goldman_sachs"


def test_street_view_latest_per_firm(tmp_path: Path) -> None:
    root = _root(tmp_path)
    actions = [
        {"date": "2026-12-01", "firm": "Goldman Sachs", "to_grade": "Buy", "from_grade": "Buy", "action": "main",
         "target_action": "Lowers", "target": 350.0, "prior_target": 400.0},
        {"date": "2026-06-01", "firm": "Goldman Sachs", "to_grade": "Buy", "from_grade": "Neutral", "action": "up",
         "target_action": "Raises", "target": 400.0, "prior_target": 300.0},
        {"date": "2026-11-15", "firm": "Small Broker", "to_grade": "Neutral", "from_grade": "Buy", "action": "down",
         "target_action": "", "target": None, "prior_target": None},
    ]
    sv = street_view("XYZ", days=3650, root=root,
                     fetch=lambda t: {"actions": actions, "price_targets": {"mean": 380}, "recommendation_trend": []})
    gs = next(r for r in sv["latest_by_firm"] if r["firm"] == "Goldman Sachs")
    assert gs["date"] == "2026-12-01" and gs["target_change_pct"] == -12.5 and gs["tracked_firm"] == "goldman_sachs"
    assert sv["latest_by_firm"][0]["firm"] == "Goldman Sachs"  # tracked firms first
    assert sv["rating_mix_latest"] == {"buy": 1, "hold": 1, "sell": 0, "other": 0}
    assert sv["targets_cut"] == 1 and len(sv["downgrades"]) == 1 and len(sv["upgrades"]) == 1


def test_research_coverage_gaps_and_views(tmp_path: Path) -> None:
    root = _root(tmp_path)
    voices = [{"id": 1, "organization": "BlackRock", "published_date": "2026-12-01", "speaker": "BII", "stance": "bullish",
               "quote": "q", "verified": 1, "source_url": "u"}]
    cov = research_coverage(asset_key="GOOGL", asset_class="stock", company="Alphabet", ticker="GOOGL",
                            voices=voices, street={"latest_by_firm": [{"tracked_firm": "jpmorgan", "date": "2026-11-01",
                            "to_grade": "Overweight", "from_grade": "Overweight", "target": 375.0, "prior_target": 400.0,
                            "target_change_pct": -6.2}]}, root=root)
    names = [f["firm"] for f in cov["firms"]]
    assert "US Energy Information Administration" not in names  # not relevant to a stock
    assert cov["firms_with_recorded_views"] == 1 and cov["stance_mix"] == {"bullish": 1}
    gap_names = {g["firm"]: g for g in cov["gaps"]}
    assert set(gap_names) == {"Goldman Sachs", "J.P. Morgan"}
    assert gap_names["J.P. Morgan"]["has_rating"] is True
    assert gap_names["Goldman Sachs"]["searches"][0] == 'site:goldmansachs.com "Alphabet"'
