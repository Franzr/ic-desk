from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

DEFAULT_HOME = Path.home() / ".ic-desk"
PLACEHOLDER_USER_AGENT = "ic-desk-research/0.1 (contact@ic-desk.local)"


def home_source(start: Path | None = None) -> tuple[Path, str]:
    """Where config/, data/, library/ and reports/ live, and why.

    1. $IC_DESK_HOME, if set.
    2. A folder at or above the working directory that has config/funds.yaml (a repository used in place).
    3. The source checkout this package was installed from in editable mode.
    4. ~/.ic-desk (created by `ic-desk init`).
    """
    env = os.environ.get("IC_DESK_HOME")
    if env:
        return Path(env).expanduser(), "IC_DESK_HOME"
    base = start or Path.cwd()
    for p in [base, *base.parents]:
        if (p / "config" / "funds.yaml").exists():
            return p, "working-directory checkout"
    checkout = Path(__file__).resolve().parents[2]
    if (checkout / "config" / "funds.yaml").exists() and (checkout / "pyproject.toml").exists():
        return checkout, "editable source checkout"
    return DEFAULT_HOME, "default home"


def project_root(start: Path | None = None) -> Path:
    """The IC Desk home folder (see home_source)."""
    return home_source(start)[0]


def config_dir(root: Path | None = None) -> Path:
    return (root or project_root()) / "config"


def data_dir(root: Path | None = None) -> Path:
    d = (root or project_root()) / "data"
    d.mkdir(parents=True, exist_ok=True)
    return d


def library_dir(root: Path | None = None) -> Path:
    d = (root or project_root()) / "library"
    d.mkdir(parents=True, exist_ok=True)
    return d


def reports_dir(root: Path | None = None) -> Path:
    d = (root or project_root()) / "reports"
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path(root: Path | None = None) -> Path:
    return data_dir(root) / "research.db"


def load_yaml(name: str, root: Path | None = None) -> dict[str, Any]:
    path = config_dir(root) / name
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def save_yaml(name: str, payload: dict[str, Any], root: Path | None = None) -> Path:
    path = config_dir(root) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        yaml.safe_dump(payload, f, sort_keys=False, allow_unicode=True)
    return path


def load_funds(root: Path | None = None) -> tuple[str, list[dict[str, Any]]]:
    """(SEC User-Agent, tracked funds). $IC_DESK_SEC_USER_AGENT overrides the configured agent."""
    cfg = load_yaml("funds.yaml", root)
    ua = os.environ.get("IC_DESK_SEC_USER_AGENT") or cfg.get("sec_user_agent") or PLACEHOLDER_USER_AGENT
    funds = cfg.get("funds", []) or []
    return ua, funds


def user_agent_is_placeholder(ua: str) -> bool:
    return (not ua) or ua == PLACEHOLDER_USER_AGENT or "@" not in ua or "example.com" in ua


def add_fund(
    fund_id: str,
    name: str,
    cik: str,
    manager: str = "",
    style: str = "",
    notes: str = "",
    root: Path | None = None,
) -> dict[str, Any]:
    cfg = load_yaml("funds.yaml", root)
    funds = cfg.setdefault("funds", [])
    padded_cik = str(cik).strip().zfill(10)
    entry = {
        "id": fund_id,
        "name": name,
        "cik": padded_cik,
        "manager": manager,
        "style": style,
        "notes": notes,
    }
    funds[:] = [f for f in funds if f.get("id") != fund_id]
    funds.append(entry)
    save_yaml("funds.yaml", cfg, root)
    return entry


def remove_fund(fund_id: str, root: Path | None = None) -> bool:
    cfg = load_yaml("funds.yaml", root)
    funds = cfg.get("funds", [])
    before = len(funds)
    cfg["funds"] = [f for f in funds if f.get("id") != fund_id]
    if len(cfg["funds"]) == before:
        return False
    save_yaml("funds.yaml", cfg, root)
    return True


def load_letters(root: Path | None = None) -> list[dict[str, Any]]:
    cfg = load_yaml("letters.yaml", root)
    return cfg.get("letters", [])


def add_letter(
    letter_id: str,
    fund: str,
    url: str,
    author: str = "",
    cadence: str = "",
    focus: list[str] | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    cfg = load_yaml("letters.yaml", root)
    letters = cfg.setdefault("letters", [])
    entry = {
        "id": letter_id,
        "fund": fund,
        "author": author,
        "url": url,
        "cadence": cadence,
        "focus": focus or [],
    }
    letters[:] = [l for l in letters if l.get("id") != letter_id]
    letters.append(entry)
    save_yaml("letters.yaml", cfg, root)
    return entry


def load_web_sources(root: Path | None = None) -> dict[str, Any]:
    return load_yaml("web_sources.yaml", root).get("asset_classes", {})
