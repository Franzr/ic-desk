from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from ic_desk.config import load_yaml, save_yaml
from ic_desk.market import fetch_market_snapshot
from ic_desk.sec_13f import lookup_position
from ic_desk.sec_filings import fetch_cftc_cot, fetch_form4_summary, fetch_recent_filings

# Filings that raise a monitor alert. EDGAR renamed SC 13D/13G to SCHEDULE 13D/13G in 2024-25; match both.
MATERIAL_ALERT_FORMS = {
    "8-K", "8-K/A", "6-K", "10-K", "10-Q", "20-F",
    "SC 13D", "SC 13D/A", "SC 13G", "SC 13G/A",
    "SCHEDULE 13D", "SCHEDULE 13D/A", "SCHEDULE 13G", "SCHEDULE 13G/A",
}


def load_portfolio(root: Path | None = None) -> dict[str, Any]:
    cfg = load_yaml("portfolio.yaml", root)
    if not cfg:
        return {"base_currency": "USD", "positions": []}
    cfg.setdefault("base_currency", "USD")
    cfg.setdefault("positions", [])
    return cfg


def save_portfolio(payload: dict[str, Any], root: Path | None = None) -> Path:
    return save_yaml("portfolio.yaml", payload, root)


def upsert_position(
    symbol: str,
    *,
    name: str | None = None,
    asset_class: str | None = None,
    status: str | None = None,
    quantity: float | None = None,
    avg_cost: float | None = None,
    entry_date: str | None = None,
    target_weight_pct: float | None = None,
    memo_path: str | None = None,
    issuer_query: str | None = None,
    cot_market: str | None = None,
    buy_below: float | None = None,
    stop_below: float | None = None,
    sell_above: float | None = None,
    tripwires: list[str] | None = None,
    notes: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Create or update a holding or watchlist entry in config/portfolio.yaml."""
    cfg = load_portfolio(root)
    positions: list[dict[str, Any]] = cfg.setdefault("positions", [])
    norm_sym = symbol.strip().upper()

    existing = next((p for p in positions if str(p.get("symbol", "")).upper() == norm_sym), None)
    if existing is None:
        entry: dict[str, Any] = {
            "symbol": norm_sym,
            "name": name or norm_sym,
            "asset_class": (asset_class or "stock").lower(),
            "status": (status or ("CORE" if (quantity or 0) > 0 else "WATCHLIST")).upper(),
            "quantity": float(quantity or 0.0),
            "avg_cost": float(avg_cost or 0.0),
            "entry_date": entry_date if entry_date is not None else (
                datetime.now(timezone.utc).date().isoformat() if (quantity or 0) > 0 else ""
            ),
            "target_weight_pct": float(target_weight_pct or 0.0),
            "memo_path": memo_path or "",
            "issuer_query": issuer_query or "",
            "cot_market": cot_market or "",
            "price_triggers": {
                "buy_below": buy_below,
                "stop_below": stop_below,
                "sell_above": sell_above,
            },
            "qualitative_tripwires": list(tripwires or []),
            "notes": notes or "",
        }
        positions.append(entry)
    else:
        entry = existing
        if name is not None:
            entry["name"] = name
        if asset_class is not None:
            entry["asset_class"] = asset_class.lower()
        if status is not None:
            entry["status"] = status.upper()
        if quantity is not None:
            entry["quantity"] = float(quantity)
        if avg_cost is not None:
            entry["avg_cost"] = float(avg_cost)
        if entry_date is not None:
            entry["entry_date"] = entry_date
        if target_weight_pct is not None:
            entry["target_weight_pct"] = float(target_weight_pct)
        if memo_path is not None:
            entry["memo_path"] = memo_path
        if issuer_query is not None:
            entry["issuer_query"] = issuer_query
        if cot_market is not None:
            entry["cot_market"] = cot_market
        triggers = entry.setdefault("price_triggers", {"buy_below": None, "stop_below": None, "sell_above": None})
        if buy_below is not None:
            triggers["buy_below"] = buy_below
        if stop_below is not None:
            triggers["stop_below"] = stop_below
        if sell_above is not None:
            triggers["sell_above"] = sell_above
        if tripwires is not None:
            entry["qualitative_tripwires"] = list(tripwires)
        if notes is not None:
            entry["notes"] = notes

    save_portfolio(cfg, root)
    return entry


def remove_position(symbol: str, root: Path | None = None) -> bool:
    cfg = load_portfolio(root)
    positions = cfg.get("positions", [])
    norm_sym = symbol.strip().upper()
    before = len(positions)
    cfg["positions"] = [p for p in positions if str(p.get("symbol", "")).upper() != norm_sym]
    if len(cfg["positions"]) == before:
        return False
    save_portfolio(cfg, root)
    return True


def _evaluate_price_triggers(
    price: float | None,
    triggers: dict[str, Any] | None,
    quantity: float,
) -> list[dict[str, Any]]:
    if price is None or not triggers:
        return []
    hits: list[dict[str, Any]] = []
    buy_below = triggers.get("buy_below")
    stop_below = triggers.get("stop_below")
    sell_above = triggers.get("sell_above")

    if isinstance(buy_below, (int, float)) and price <= float(buy_below):
        hits.append(
            {
                "type": "BUY_TRIGGER_HIT",
                "threshold": float(buy_below),
                "current_price": price,
                "message": f"Price {price:.2f} is at/below buy trigger {float(buy_below):.2f}",
            }
        )
    if quantity > 0 and isinstance(stop_below, (int, float)) and price <= float(stop_below):
        hits.append(
            {
                "type": "STOP_KILL_SWITCH_HIT",
                "threshold": float(stop_below),
                "current_price": price,
                "message": f"Price {price:.2f} breached stop/kill-switch {float(stop_below):.2f}",
            }
        )
    if quantity > 0 and isinstance(sell_above, (int, float)) and price >= float(sell_above):
        hits.append(
            {
                "type": "TRIM_TARGET_HIT",
                "threshold": float(sell_above),
                "current_price": price,
                "message": f"Price {price:.2f} reached trim/review target {float(sell_above):.2f}",
            }
        )
    return hits


def portfolio_status(
    root: Path | None = None,
    price_fetcher: Callable[[str], dict[str, Any]] = fetch_market_snapshot,
) -> dict[str, Any]:
    """Compute live valuation, P&L, weights, and triggered price alerts across holdings & watchlist."""
    cfg = load_portfolio(root)
    positions = cfg.get("positions", [])

    holdings_out: list[dict[str, Any]] = []
    watchlist_out: list[dict[str, Any]] = []
    total_market_value = 0.0
    total_cost_basis = 0.0
    exposure_by_class: dict[str, float] = {}
    all_alerts: list[dict[str, Any]] = []

    for pos in positions:
        sym = str(pos.get("symbol", "")).upper()
        qty = float(pos.get("quantity") or 0.0)
        avg_cost = float(pos.get("avg_cost") or 0.0)
        asset_class = str(pos.get("asset_class") or "stock").lower()
        status = str(pos.get("status") or ("CORE" if qty > 0 else "WATCHLIST")).upper()

        snap: dict[str, Any] = {}
        error = None
        try:
            snap = price_fetcher(sym)
        except Exception as exc:
            error = str(exc)

        price = snap.get("price")
        market_value = round(qty * float(price), 2) if (qty > 0 and isinstance(price, (int, float))) else 0.0
        cost_basis = round(qty * avg_cost, 2) if qty > 0 else 0.0
        unrealized_pnl = round(market_value - cost_basis, 2) if (qty > 0 and isinstance(price, (int, float))) else None
        unrealized_pnl_pct = (
            round((unrealized_pnl / cost_basis) * 100.0, 2)
            if (unrealized_pnl is not None and cost_basis > 0)
            else None
        )

        trigger_hits = _evaluate_price_triggers(
            float(price) if isinstance(price, (int, float)) else None,
            pos.get("price_triggers"),
            qty,
        )
        for hit in trigger_hits:
            all_alerts.append({"symbol": sym, **hit})

        row = {
            "symbol": sym,
            "name": pos.get("name") or snap.get("name") or sym,
            "asset_class": asset_class,
            "status": status,
            "quantity": qty,
            "avg_cost": avg_cost,
            "price": price,
            "market_value": market_value,
            "cost_basis": cost_basis,
            "unrealized_pnl": unrealized_pnl,
            "unrealized_pnl_pct": unrealized_pnl_pct,
            "return_1m_pct": snap.get("return_1m_pct"),
            "return_3m_pct": snap.get("return_3m_pct"),
            "target_weight_pct": pos.get("target_weight_pct"),
            "memo_path": pos.get("memo_path", ""),
            "price_triggers": pos.get("price_triggers", {}),
            "triggered_alerts": trigger_hits,
            "qualitative_tripwires": pos.get("qualitative_tripwires", []),
            "notes": pos.get("notes", ""),
            "error": error,
        }

        if qty > 0:
            holdings_out.append(row)
            total_market_value += market_value
            total_cost_basis += cost_basis
            exposure_by_class[asset_class] = exposure_by_class.get(asset_class, 0.0) + market_value
        else:
            watchlist_out.append(row)

    for row in holdings_out:
        row["weight_pct"] = (
            round((row["market_value"] / total_market_value) * 100.0, 2) if total_market_value > 0 else 0.0
        )

    class_weights = {
        cls: round((val / total_market_value) * 100.0, 2) if total_market_value > 0 else 0.0
        for cls, val in exposure_by_class.items()
    }
    total_pnl = round(total_market_value - total_cost_basis, 2)
    total_pnl_pct = round((total_pnl / total_cost_basis) * 100.0, 2) if total_cost_basis > 0 else None

    return {
        "as_of": datetime.now(timezone.utc).isoformat(),
        "base_currency": cfg.get("base_currency", "USD"),
        "summary": {
            "active_holdings_count": len(holdings_out),
            "watchlist_count": len(watchlist_out),
            "total_market_value": round(total_market_value, 2),
            "total_cost_basis": round(total_cost_basis, 2),
            "total_unrealized_pnl": total_pnl,
            "total_unrealized_pnl_pct": total_pnl_pct,
            "exposure_by_asset_class_pct": class_weights,
        },
        "alerts": all_alerts,
        "holdings": holdings_out,
        "watchlist": watchlist_out,
    }


def monitor_portfolio(
    days: int = 7,
    symbol: str | None = None,
    root: Path | None = None,
    price_fetcher: Callable[[str], dict[str, Any]] = fetch_market_snapshot,
    filings_fetcher: Callable[..., dict[str, Any]] = fetch_recent_filings,
    form4_fetcher: Callable[..., dict[str, Any]] = fetch_form4_summary,
    cot_fetcher: Callable[..., dict[str, Any]] = fetch_cftc_cot,
    f13_lookup: Callable[..., list[dict[str, Any]]] = lookup_position,
) -> dict[str, Any]:
    """Run a deterministic event & filing radar across portfolio holdings and watchlist items."""
    cfg = load_portfolio(root)
    positions = cfg.get("positions", [])
    if symbol:
        target = symbol.strip().upper()
        positions = [p for p in positions if str(p.get("symbol", "")).upper() == target]

    cutoff_date = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    alerts: list[dict[str, Any]] = []
    assets_report: list[dict[str, Any]] = []

    for pos in positions:
        sym = str(pos.get("symbol", "")).upper()
        asset_class = str(pos.get("asset_class") or "stock").lower()
        qty = float(pos.get("quantity") or 0.0)
        entry_alerts: list[dict[str, Any]] = []
        errors: list[str] = []

        # 1. Live market + price triggers + short interest surge check
        snap: dict[str, Any] = {}
        try:
            snap = price_fetcher(sym)
        except Exception as exc:
            errors.append(f"market: {exc}")

        price = snap.get("price")
        trigger_hits = _evaluate_price_triggers(
            float(price) if isinstance(price, (int, float)) else None,
            pos.get("price_triggers"),
            qty,
        )
        entry_alerts.extend(trigger_hits)

        si = snap.get("short_interest") or {}
        si_curr = si.get("shares_short")
        si_prev = si.get("shares_short_prior_month")
        si_change_pct = None
        if isinstance(si_curr, (int, float)) and isinstance(si_prev, (int, float)) and si_prev > 0:
            si_change_pct = round(((si_curr - si_prev) / si_prev) * 100.0, 2)
            if si_change_pct >= 15.0:
                entry_alerts.append(
                    {
                        "type": "SHORT_INTEREST_SURGE",
                        "change_pct": si_change_pct,
                        "message": f"FINRA short interest jumped +{si_change_pct:.1f}% MoM",
                    }
                )

        # 2. Asset-class specific regulatory / positioning checks
        recent_material_filings: list[dict[str, Any]] = []
        form4_summary: dict[str, Any] | None = None
        f13_activity: list[dict[str, Any]] = []
        cot_snapshot: dict[str, Any] | None = None

        if asset_class in {"stock", "etf"}:
            try:
                filings_res = filings_fetcher(sym, limit=25)
                for f in filings_res.get("filings", []):
                    f_date = str(f.get("filing_date", ""))
                    if f_date >= cutoff_date:
                        recent_material_filings.append(f)
                        if str(f.get("form", "")).upper() in MATERIAL_ALERT_FORMS:
                            entry_alerts.append(
                                {
                                    "type": "NEW_SEC_FILING",
                                    "form": f.get("form"),
                                    "filing_date": f_date,
                                    "url": f.get("url"),
                                    "message": f"New Form {f.get('form')} filed on {f_date}",
                                }
                            )
            except Exception as exc:
                errors.append(f"filings: {exc}")

            try:
                f4 = form4_fetcher(sym, limit=10, since=cutoff_date)
                recent_txs = [t for t in f4.get("transactions", []) if str(t.get("filing_date", "")) >= cutoff_date]
                form4_summary = {
                    "recent_transactions_count": len(recent_txs),
                    "open_market_buys_count": f4.get("open_market_buys_count", 0),
                    "open_market_buys_usd": f4.get("open_market_buys_usd", 0.0),
                    "open_market_sells_count": f4.get("open_market_sells_count", 0),
                    "open_market_sells_usd": f4.get("open_market_sells_usd", 0.0),
                    "recent_transactions": recent_txs[:5],
                }
            except Exception as exc:
                errors.append(f"form4: {exc}")

            issuer_q = pos.get("issuer_query") or sym
            try:
                f13_activity = f13_lookup(issuer_q, include_options=True)
            except Exception as exc:
                errors.append(f"13f: {exc}")

        elif asset_class in {"commodity", "fx", "crypto", "index", "rates"}:
            cot_q = pos.get("cot_market") or pos.get("name") or sym
            try:
                report_type = "commodity" if asset_class == "commodity" else "financial"
                cot_snapshot = cot_fetcher(cot_q, report_type=report_type, limit=4)
            except Exception as exc:
                errors.append(f"cot: {exc}")

        for a in entry_alerts:
            alerts.append({"symbol": sym, **a})

        assets_report.append(
            {
                "symbol": sym,
                "name": pos.get("name") or sym,
                "asset_class": asset_class,
                "status": pos.get("status", "WATCHLIST"),
                "quantity": qty,
                "avg_cost": pos.get("avg_cost", 0.0),
                "price": price,
                "return_1m_pct": snap.get("return_1m_pct"),
                "short_interest_mom_pct": si_change_pct,
                "memo_path": pos.get("memo_path", ""),
                "alerts": entry_alerts,
                "recent_filings_since_cutoff": recent_material_filings,
                "form4_summary": form4_summary,
                "tracked_13f_positions": f13_activity,
                "cot_snapshot": cot_snapshot,
                "qualitative_tripwires": pos.get("qualitative_tripwires", []),
                "errors": errors,
            }
        )

    return {
        "as_of": datetime.now(timezone.utc).isoformat(),
        "lookback_days": days,
        "cutoff_date": cutoff_date,
        "total_alerts": len(alerts),
        "alerts": alerts,
        "assets": assets_report,
    }
