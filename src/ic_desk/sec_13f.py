"""Followed-fund 13F views (the funds in config/funds.yaml).

These commands used to scrape each followed fund's filings from EDGAR one by one.
They now read the all-filers ownership store (see ownership.py), which fixes
stale 13F-NT filers, ignored amendments, option-diluted weights, mixed quarters
and false NEW statuses. Every view compares the same two calendar quarters.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from ic_desk.ownership import (
    comparison_periods,
    connect_store,
    followed_universe,
    position_changes,
    resolve_security,
    store_path,
    sync_bulk,
)


def sync_13f(
    quarters: int = 4,
    fund_ids: list[str] | None = None,  # kept for CLI compatibility; bulk sync covers every filer
    *,
    windows: int | None = None,
    force: bool = False,
    keep_raw: bool = False,
    root: Path | None = None,
    store: Path | None = None,
) -> dict[str, Any]:
    """Load the SEC's bulk 13F data sets (all filers). `quarters` N loads N+1 filing windows."""
    result = sync_bulk(windows=windows or quarters + 1, force=force, keep_raw=keep_raw, root=root, store=store)
    if fund_ids:
        result["note"] = "--fund is no longer needed: the bulk data sets include every 13F filer."
    return result


def _is_non_fundamental(meta: dict[str, Any]) -> bool:
    return meta.get("configured_category", "fundamental") != "fundamental"


def _fund_fields(meta: dict[str, Any]) -> dict[str, Any]:
    out = {
        "fund_id": meta["fund_id"],
        "fund_name": meta["fund_name"],
        "style": meta.get("style", ""),
        "category": meta.get("configured_category", "fundamental"),
    }
    if meta.get("via"):
        out["via"] = meta["via"]
        out["via_note"] = meta.get("via_note")
        out["consolidated"] = bool(meta.get("consolidated"))
    return out


def _followed_changes(
    conn: Any, root: Path | None, *, cusips: list[str] | None = None, exclude_quants: bool = False
) -> tuple[Any, Any, dict[str, dict[str, Any]], list[dict[str, Any]]]:
    p, q = comparison_periods(conn)
    if p is None:
        raise RuntimeError("Ownership store is empty. Run `ic-desk 13f sync`.")
    followed = followed_universe(conn, p, root)
    if not cusips:  # cross-fund aggregations: skip books where the fund is mixed into other managers' 13Fs
        followed = {c: m for c, m in followed.items() if not m.get("consolidated")}
    if exclude_quants:
        followed = {c: m for c, m in followed.items() if not _is_non_fundamental(m)}
    rows = position_changes(conn, p, q, cusips=cusips, ciks=list(followed)) if followed else []
    return p, q, followed, rows


def lookup_position(
    query: str,
    include_options: bool = False,
    *,
    root: Path | None = None,
    store: Path | None = None,
) -> list[dict[str, Any]]:
    """Followed funds' position, change and multi-quarter conviction in one security (ticker, CUSIP or name)."""
    conn = connect_store(store or store_path(root), must_exist=True)
    try:
        p, _ = comparison_periods(conn)
        if p is None:
            raise RuntimeError("Ownership store is empty. Run `ic-desk 13f sync`.")
        sec = resolve_security(conn, query, p, root=root)
        if not sec["cusips"]:
            return []
        p, q, followed, rows = _followed_changes(conn, root, cusips=sec["cusips"])
        ciks = list({r["cik"] for r in rows})
        periods = [r[0] for r in conn.execute("SELECT period FROM main_periods ORDER BY period DESC").fetchall()]
        held_periods: dict[str, set] = defaultdict(set)
        if ciks:
            for cik, per in conn.execute(
                """
                SELECT DISTINCT cik, period FROM holdings
                WHERE putcall = '' AND shares > 0
                  AND cik IN (SELECT unnest(?::VARCHAR[])) AND cusip IN (SELECT unnest(?::VARCHAR[]))
                """,
                [ciks, sec["cusips"]],
            ).fetchall():
                held_periods[cik].add(per)
        filed_periods: dict[str, set] = defaultdict(set)
        if ciks:
            for cik, per in conn.execute(
                "SELECT cik, period FROM filer_period WHERE cik IN (SELECT unnest(?::VARCHAR[]))", [ciks]
            ).fetchall():
                filed_periods[cik].add(per)
        options: dict[str, dict[str, float]] = defaultdict(dict)
        if include_options and ciks:
            for cik, pc, notional in conn.execute(
                """
                SELECT cik, putcall, sum(value) FROM holdings
                WHERE period = ? AND putcall <> ''
                  AND cik IN (SELECT unnest(?::VARCHAR[])) AND cusip IN (SELECT unnest(?::VARCHAR[]))
                GROUP BY cik, putcall
                """,
                [p, ciks, sec["cusips"]],
            ).fetchall():
                options[cik][f"{pc.lower()}_notional_usd"] = round(float(notional))
    finally:
        conn.close()

    results = []
    for r in rows:
        meta = followed[r["cik"]]
        conviction = 0
        for per in periods:
            if per in held_periods[r["cik"]]:
                conviction += 1
            else:
                break
        entry = {
            **_fund_fields(meta),
            "issuer_name": r["issuer"],
            "cusip": r["cusip"],
            "latest_period": p,
            "compared_with": q,
            "status": r["status"],
            "shares_latest": r["shares"],
            "shares_prev": r["prev_shares"],
            "shares_change_pct": r["shares_change_pct"],
            "flow_usd_est": r["flow_usd_est"],
            "value_usd": round(float(r["value_usd"])),
            "portfolio_pct": round(r["weight_pct"], 2),
            "prev_portfolio_pct": round(r["prev_weight_pct"], 2),
            "conviction_quarters": conviction,
            "quarters_filed": len(filed_periods[r["cik"]]),
        }
        if include_options:
            entry["options"] = options.get(r["cik"], {})
        results.append(entry)

    order = {"NEW": 0, "ADDED": 1, "UNCHANGED": 2, "FIRST_SEEN": 3, "TRIMMED": 4, "EXITED": 5}
    results.sort(key=lambda x: (order.get(x["status"], 9), -x["conviction_quarters"], -x["portfolio_pct"]))
    return results


def list_synced_funds(
    top_n: int = 5,
    include_options: bool = False,
    *,
    root: Path | None = None,
    store: Path | None = None,
) -> list[dict[str, Any]]:
    """Every followed fund: filing status for the latest complete quarter, book size and top holdings."""
    conn = connect_store(store or store_path(root), read_only=True)
    try:
        p, _ = comparison_periods(conn)
        followed = followed_universe(conn, p, root)
        out: list[dict[str, Any]] = []
        for cik, meta in followed.items():
            fp = conn.execute(
                """
                SELECT period, round(book_long), n_positions, category, round(put_notional), round(call_notional)
                FROM filer_period WHERE cik = ? ORDER BY period DESC LIMIT 1
                """,
                [cik],
            ).fetchone()
            notice = conn.execute(
                "SELECT reported_by_names FROM notices WHERE cik = ? AND period = ?", [cik, p]
            ).fetchone()
            if fp is None and notice is None:
                out.append({**_fund_fields(meta), "cik": cik, "status": "NOT_IN_LOADED_DATA"})
                continue
            if notice is not None and (fp is None or fp[0] != p):
                status = "NOTICE_ONLY"
            elif fp is not None and fp[0] == p:
                status = "FILED"
            else:
                status = "STALE"
            entry: dict[str, Any] = {
                **_fund_fields(meta),
                "cik": cik,
                "status": status,
                "latest_period_filed": fp[0] if fp else None,
                "comparison_period": p,
            }
            if notice is not None:
                entry["reported_by"] = notice[0]
            if fp is not None:
                entry.update(
                    {
                        "book_usd": fp[1],
                        "positions_count": fp[2],
                        "inferred_category": fp[3],
                    }
                )
                if include_options:
                    entry.update({"put_notional_usd": fp[4], "call_notional_usd": fp[5]})
                top = conn.execute(
                    """
                    SELECT issuer, cusip, round(sum(weight_pct), 2), sum(shares) FROM holdings
                    WHERE cik = ? AND period = ? AND putcall = ''
                    GROUP BY issuer, cusip ORDER BY 3 DESC LIMIT ?
                    """,
                    [cik, fp[0], top_n],
                ).fetchall()
                entry["top_holdings"] = [
                    {"issuer_name": t[0], "cusip": t[1], "portfolio_pct": t[2], "shares": t[3]} for t in top
                ]
            out.append(entry)
        return out
    finally:
        conn.close()


def consensus_holdings(
    min_funds: int = 2,
    limit: int = 20,
    include_options: bool = False,  # options are reported separately; kept for compatibility
    exclude_quants: bool = False,
    *,
    root: Path | None = None,
    store: Path | None = None,
) -> dict[str, Any]:
    """Securities held by several followed funds in the same quarter, with weights and changes."""
    conn = connect_store(store or store_path(root), read_only=True)
    try:
        p, q, followed, rows = _followed_changes(conn, root, exclude_quants=exclude_quants)
    finally:
        conn.close()
    by_cusip: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_cusip[r["cusip"]].append(r)
    items = []
    for cusip, recs in by_cusip.items():
        holders = [r for r in recs if r["shares"] > 0]
        if len({followed[r["cik"]]["fund_id"] for r in holders}) < min_funds:
            continue
        holders.sort(key=lambda r: -r["weight_pct"])
        fundamental = [r for r in holders if not _is_non_fundamental(followed[r["cik"]])]
        weights = [r["weight_pct"] for r in holders]
        fweights = [r["weight_pct"] for r in fundamental]
        items.append(
            {
                "cusip": cusip,
                "issuer_name": holders[0]["issuer"],
                "funds_holding": len({followed[r["cik"]]["fund_id"] for r in holders}),
                "fundamental_funds_holding": len({followed[r["cik"]]["fund_id"] for r in fundamental}),
                "avg_weight_pct": round(sum(weights) / len(weights), 2),
                "avg_fundamental_weight_pct": round(sum(fweights) / len(fweights), 2) if fweights else 0.0,
                "max_weight_pct": round(max(weights), 2),
                "buyers_count": sum(1 for r in recs if r["status"] in {"NEW", "ADDED"}),
                "sellers_count": sum(1 for r in recs if r["status"] in {"TRIMMED", "EXITED"}),
                "holders": [
                    {
                        **_fund_fields(followed[r["cik"]]),
                        "portfolio_pct": round(r["weight_pct"], 2),
                        "status": r["status"],
                        "shares_change_pct": r["shares_change_pct"],
                    }
                    for r in holders
                ],
            }
        )
    items.sort(
        key=lambda x: (-x["funds_holding"], -x["fundamental_funds_holding"], -x["avg_fundamental_weight_pct"], -x["avg_weight_pct"])
    )
    return {
        "period": p,
        "compared_with": q,
        "total_funds_analyzed": len({m["fund_id"] for m in followed.values()}),
        "exclude_quants": exclude_quants,
        "min_funds": min_funds,
        "results": items[:limit],
    }


def quarterly_movers(
    direction: str = "bought",
    min_funds: int = 2,
    limit: int = 20,
    include_options: bool = False,  # kept for compatibility
    exclude_quants: bool = False,
    *,
    root: Path | None = None,
    store: Path | None = None,
) -> dict[str, Any]:
    """Securities bought (NEW/ADDED) or sold (TRIMMED/EXITED) by the most followed funds in the same quarter."""
    conn = connect_store(store or store_path(root), read_only=True)
    try:
        p, q, followed, rows = _followed_changes(conn, root, exclude_quants=exclude_quants)
    finally:
        conn.close()
    targets = {"NEW", "ADDED"} if direction == "bought" else {"EXITED", "TRIMMED"}
    primary = "NEW" if direction == "bought" else "EXITED"
    by_cusip: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        if r["status"] in targets:
            by_cusip[r["cusip"]].append(r)
    items = []
    for cusip, matched in by_cusip.items():
        if len({followed[r["cik"]]["fund_id"] for r in matched}) < min_funds:
            continue
        matched.sort(key=lambda r: (0 if r["status"] == primary else 1, -r["weight_pct"]))
        items.append(
            {
                "cusip": cusip,
                "issuer_name": matched[0]["issuer"],
                "direction": direction,
                "funds_count": len({followed[r["cik"]]["fund_id"] for r in matched}),
                "fundamental_funds_count": len(
                    {followed[r["cik"]]["fund_id"] for r in matched if not _is_non_fundamental(followed[r["cik"]])}
                ),
                "new_or_exited_count": sum(1 for r in matched if r["status"] == primary),
                "net_flow_usd_est": round(sum(float(r["flow_usd_est"] or 0) for r in matched)),
                "avg_weight_pct": round(sum(r["weight_pct"] for r in matched) / len(matched), 2),
                "funds": [
                    {
                        **_fund_fields(followed[r["cik"]]),
                        "status": r["status"],
                        "portfolio_pct": round(r["weight_pct"], 2),
                        "prev_portfolio_pct": round(r["prev_weight_pct"], 2),
                        "shares_change_pct": r["shares_change_pct"],
                        "flow_usd_est": r["flow_usd_est"],
                    }
                    for r in matched
                ],
            }
        )
    items.sort(key=lambda x: (-x["funds_count"], -x["fundamental_funds_count"], -x["new_or_exited_count"], -x["avg_weight_pct"]))
    return {
        "direction": direction,
        "period": p,
        "compared_with": q,
        "total_funds_analyzed": len({m["fund_id"] for m in followed.values()}),
        "exclude_quants": exclude_quants,
        "results": items[:limit],
    }


def high_conviction_bets(
    min_weight_pct: float = 5.0,
    exclude_quants: bool = True,
    include_options: bool = False,  # kept for compatibility
    *,
    root: Path | None = None,
    store: Path | None = None,
) -> dict[str, Any]:
    """Followed funds' positions at or above a portfolio weight in the latest complete quarter."""
    conn = connect_store(store or store_path(root), read_only=True)
    try:
        p, q, followed, rows = _followed_changes(conn, root, exclude_quants=exclude_quants)
    finally:
        conn.close()
    bets = [
        {
            **_fund_fields(followed[r["cik"]]),
            "issuer_name": r["issuer"],
            "cusip": r["cusip"],
            "portfolio_pct": round(r["weight_pct"], 2),
            "status": r["status"],
            "shares_change_pct": r["shares_change_pct"],
            "value_usd": round(float(r["value_usd"])),
        }
        for r in rows
        if r["shares"] > 0 and r["weight_pct"] >= min_weight_pct
    ]
    bets.sort(key=lambda x: (-x["portfolio_pct"], x["fund_name"]))
    return {
        "period": p,
        "compared_with": q,
        "min_weight_pct": min_weight_pct,
        "total_funds_analyzed": len({m["fund_id"] for m in followed.values()}),
        "exclude_quants": exclude_quants,
        "high_conviction_positions": bets,
    }
