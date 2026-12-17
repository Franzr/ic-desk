"""First-run setup (`ic-desk init`) and health check (`ic-desk doctor`)."""

from __future__ import annotations

import re
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from ic_desk import __version__
from ic_desk.config import (
    home_source,
    load_funds,
    user_agent_is_placeholder,
)

DEFAULT_CONFIGS = ("funds.yaml", "letters.yaml", "web_sources.yaml", "assets.yaml", "research_firms.yaml", "portfolio.yaml")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _default_file(name: str) -> str:
    return resources.files("ic_desk").joinpath("defaults", name).read_text(encoding="utf-8")


def _set_user_agent(funds_path: Path, email: str) -> None:
    """Rewrite only the sec_user_agent line, keeping the file's comments."""
    ua = f"ic-desk/{__version__} ({email})"
    text = funds_path.read_text(encoding="utf-8")
    line = f'sec_user_agent: "{ua}"'
    if re.search(r"^sec_user_agent:.*$", text, re.M):
        text = re.sub(r"^sec_user_agent:.*$", line, text, count=1, flags=re.M)
    else:
        text = line + "\n" + text
    funds_path.write_text(text, encoding="utf-8")
    yaml.safe_load(text)  # still valid YAML


def init_home(home: Path | None = None, *, email: str | None = None, force: bool = False) -> dict[str, Any]:
    """Create the IC Desk home (config/, data/, library/, reports/) and copy the default configs.

    Existing config files are kept unless force=True. The email becomes the SEC User-Agent contact,
    which SEC EDGAR requires from automated clients.
    """
    target = (home or home_source()[0]).expanduser()
    if email is not None and not _EMAIL_RE.match(email.strip()):
        raise ValueError(f"Not a valid email address: {email!r}")
    created, kept = [], []
    for sub in ("config", "data", "library", "reports"):
        (target / sub).mkdir(parents=True, exist_ok=True)
    for name in DEFAULT_CONFIGS:
        dest = target / "config" / name
        if dest.exists() and not force:
            kept.append(name)
            continue
        dest.write_text(_default_file(name), encoding="utf-8")
        created.append(name)
    readme = target / "library" / "README.md"
    if not readme.exists():
        readme.write_text(
            "# Research library\n\nDrop PDFs, transcripts and notes here, then run `ic-desk library sync`.\n",
            encoding="utf-8",
        )
    if email:
        _set_user_agent(target / "config" / "funds.yaml", email.strip())
    ua, _ = load_funds(target)
    return {
        "home": str(target),
        "created": created,
        "kept_existing": kept,
        "sec_user_agent": ua,
        "sec_contact_set": not user_agent_is_placeholder(ua),
        "next_steps": [
            *(
                ["Set your SEC contact: ic-desk init --email you@domain.com"]
                if user_agent_is_placeholder(ua)
                else []
            ),
            "Load the 13F ownership data (about 550 MB download, ~1 GB on disk, a few minutes): ic-desk 13f sync",
            "Check everything: ic-desk doctor",
        ],
    }


def doctor(root: Path | None = None) -> dict[str, Any]:
    """Report where IC Desk keeps its files and what still needs setting up."""
    home, why = (root, "argument") if root else home_source()
    checks: dict[str, Any] = {"version": __version__, "home": str(home), "home_source": why}
    fixes: list[str] = []

    cfg = home / "config"
    present = {name: (cfg / name).exists() for name in DEFAULT_CONFIGS}
    checks["config_files"] = present
    if not all(present.values()):
        fixes.append(f"Create the IC Desk home and default configs: ic-desk init --email you@domain.com (home: {home})")

    ua, funds = load_funds(home)
    checks["sec_user_agent"] = ua
    checks["tracked_funds"] = len(funds)
    if user_agent_is_placeholder(ua):
        fixes.append("SEC requires a contact in the User-Agent: ic-desk init --email you@domain.com")

    store = home / "data" / "ownership.duckdb"
    checks["paths"] = {
        "config": str(cfg),
        "reports": str(home / "reports"),
        "library": str(home / "library"),
        "ownership_store": str(store),
    }
    if store.exists():
        try:
            from ic_desk.ownership import connect_store, store_status

            conn = connect_store(store, read_only=True)
            try:
                st = store_status(conn)
            finally:
                conn.close()
            checks["ownership_store"] = {
                "size_mb": round(store.stat().st_size / 1e6),
                "latest_complete_period": st.get("latest_complete_period"),
                "compared_with": st.get("compared_with"),
                "quarters": [str(p["period"]) for p in st.get("periods", [])],
            }
        except Exception as exc:  # noqa: BLE001
            checks["ownership_store"] = {"error": str(exc)}
            fixes.append("The 13F store could not be read; rebuild it with: ic-desk 13f sync --force")
    else:
        checks["ownership_store"] = None
        fixes.append("Load the 13F ownership data (holders, players, dossier ownership, radar 13F): ic-desk 13f sync")

    try:
        from ic_desk.voices import list_voices
        from ic_desk.config import db_path

        checks["voices_recorded"] = len(list_voices(limit=100000, db_file=db_path(home)))
    except Exception:  # noqa: BLE001
        checks["voices_recorded"] = None

    checks["ok"] = not fixes
    checks["fixes"] = fixes
    return checks

