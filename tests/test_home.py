"""Tests for the per-user home folder, init and doctor."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from ic_desk.config import home_source, load_funds, user_agent_is_placeholder
from ic_desk.home import doctor, init_home
from ic_desk.ownership import OwnershipDataMissing, holders


def test_home_source_order(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("IC_DESK_HOME", str(tmp_path / "envhome"))
    assert home_source() == (tmp_path / "envhome", "IC_DESK_HOME")

    monkeypatch.delenv("IC_DESK_HOME")
    checkout = tmp_path / "repo"
    (checkout / "config").mkdir(parents=True)
    (checkout / "config" / "funds.yaml").write_text("funds: []\n")
    (checkout / "sub").mkdir()
    assert home_source(checkout / "sub") == (checkout, "working-directory checkout")


def test_init_copies_defaults_and_sets_contact(tmp_path: Path) -> None:
    home = tmp_path / "h"
    res = init_home(home, email="me@domain.org")
    assert set(res["created"]) == {"funds.yaml", "letters.yaml", "web_sources.yaml", "assets.yaml", "research_firms.yaml", "portfolio.yaml"}
    assert res["sec_contact_set"] and res["sec_user_agent"].endswith("(me@domain.org)")
    for sub in ("config", "data", "library", "reports"):
        assert (home / sub).is_dir()
    funds = yaml.safe_load((home / "config" / "funds.yaml").read_text())
    assert len(funds["funds"]) >= 10
    assert "# Tracked 13F" in (home / "config" / "funds.yaml").read_text()  # comments kept
    assert yaml.safe_load((home / "config" / "portfolio.yaml").read_text())["positions"] == []
    assert "gold" in yaml.safe_load((home / "config" / "assets.yaml").read_text())["assets"]

    (home / "config" / "portfolio.yaml").write_text("positions: [{symbol: AAPL}]\n")
    again = init_home(home)
    assert again["created"] == [] and "portfolio.yaml" in again["kept_existing"]
    assert "AAPL" in (home / "config" / "portfolio.yaml").read_text()  # user data kept
    assert load_funds(home)[0].endswith("(me@domain.org)")  # contact kept

    with pytest.raises(ValueError):
        init_home(home, email="not-an-email")


def test_user_agent_placeholder_and_env_override(tmp_path: Path, monkeypatch) -> None:
    assert user_agent_is_placeholder("ic-desk-research/0.1 (contact@ic-desk.local)")
    assert user_agent_is_placeholder("")
    assert not user_agent_is_placeholder("ic-desk/0.2.0 (me@domain.org)")
    monkeypatch.setenv("IC_DESK_SEC_USER_AGENT", "custom (x@y.org)")
    assert load_funds(tmp_path)[0] == "custom (x@y.org)"


def test_doctor_lists_fixes_for_fresh_home(tmp_path: Path) -> None:
    d = doctor(tmp_path / "empty")
    assert d["ok"] is False
    assert any("ic-desk init" in f for f in d["fixes"]) and any("13f sync" in f for f in d["fixes"])
    init_home(tmp_path / "empty", email="me@domain.org")
    d = doctor(tmp_path / "empty")
    assert d["fixes"] == ["Load the 13F ownership data (holders, players, dossier ownership, radar 13F): ic-desk 13f sync"]


def test_missing_store_is_reported_not_created(tmp_path: Path) -> None:
    store = tmp_path / "data" / "ownership.duckdb"
    with pytest.raises(OwnershipDataMissing):
        holders("874039100", root=tmp_path, store=store)
    assert not store.exists()
