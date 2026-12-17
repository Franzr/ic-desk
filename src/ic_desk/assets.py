"""Asset map for non-equities (config/assets.yaml): COT market, proxies and voices per asset."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ic_desk.config import load_yaml


def load_assets(root: Path | None = None) -> dict[str, dict[str, Any]]:
    return load_yaml("assets.yaml", root).get("assets", {}) or {}


def match_asset(query: str, root: Path | None = None) -> dict[str, Any] | None:
    """Find a configured non-equity asset by id, symbol or alias (case-insensitive)."""
    q = query.strip().upper()
    for asset_id, entry in load_assets(root).items():
        keys = {asset_id.upper(), str(entry.get("symbol", "")).upper(), str(entry.get("name", "")).upper()}
        keys |= {str(a).upper() for a in entry.get("aliases", []) or []}
        if q in keys:
            return {"id": asset_id, **entry}
    return None
