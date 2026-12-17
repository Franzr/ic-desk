"""Research from major firms: Street ratings, recorded research views, and coverage gaps.

Three layers, by what is actually accessible:
1. Ratings and price targets (stocks): Yahoo Finance's upgrade/downgrade history covers ~70 brokers
   (Goldman Sachs, Morgan Stanley, J.P. Morgan, Bernstein, UBS ...). Free, structured, dated.
2. Recorded research views: findings from firms' public research (BlackRock Investment Institute,
   Goldman Sachs Insights, J.P. Morgan's Eye on the Market, Apollo's Daily Spark ...) or press reports of
   client-only notes, stored in the voices table with --type research and --org <firm>, so each quote is
   checked against its source.
3. Coverage gaps: tracked firms (config/research_firms.yaml) relevant to the asset with nothing recorded
   yet, with suggested searches on their public sites.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable

from ic_desk.config import load_yaml

BUY_GRADES = {
    "buy", "strong buy", "outperform", "overweight", "market outperform", "sector outperform", "positive",
    "accumulate", "add", "top pick", "conviction buy", "long-term buy", "speculative buy",
}
HOLD_GRADES = {
    "hold", "neutral", "market perform", "equal-weight", "equal weight", "sector perform", "peer perform",
    "in-line", "in line", "sector weight", "perform", "mixed",
}
SELL_GRADES = {"sell", "underweight", "underperform", "reduce", "market underperform", "sector underperform", "negative"}


def load_firms(root: Path | None = None) -> list[dict[str, Any]]:
    return load_yaml("research_firms.yaml", root).get("firms", []) or []


def grade_bucket(grade: str | None) -> str:
    g = (grade or "").strip().lower()
    if g in BUY_GRADES:
        return "buy"
    if g in HOLD_GRADES:
        return "hold"
    if g in SELL_GRADES:
        return "sell"
    return "other"


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def match_firm(name: str, firms: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Match a broker or organisation name to a tracked firm, preferring the most specific name.

    "J.P. Morgan Asset Management" must map to the asset manager, not J.P. Morgan's sell-side research.
    """
    n = _norm(name)
    if not n:
        return None
    best, best_score = None, 0
    for f in firms:
        keys = [_norm(x) for x in (f.get("yahoo_names") or [])] + [_norm(f.get("name", "")), _norm(f.get("id", "").replace("_", " "))]
        for k in keys:
            if not k:
                continue
            if n == k:
                score = 1000 + len(k)
            elif n.startswith(k + " "):
                score = 100 + len(k)  # org name is the key plus a suffix ("Goldman Sachs Research")
            elif len(k) > 6 and k in n:
                score = 50 + len(k)
            elif k.startswith(n + " "):
                score = 10 + len(n)  # key is the org plus a suffix ("Oaktree (Howard Marks)" for "Oaktree")
            else:
                continue
            if score > best_score:
                best, best_score = f, score
    return best


# ---------------------------------------------------------------------------
# Street ratings (Yahoo Finance)
# ---------------------------------------------------------------------------


def _yahoo_street(ticker: str) -> dict[str, Any]:
    import yfinance as yf

    t = yf.Ticker(ticker)
    ud = t.upgrades_downgrades
    rows = []
    if ud is not None and len(ud):
        for idx, r in ud.reset_index().iterrows():
            rows.append(
                {
                    "date": str(r.get("GradeDate"))[:10],
                    "firm": r.get("Firm"),
                    "to_grade": r.get("ToGrade") or "",
                    "from_grade": r.get("FromGrade") or "",
                    "action": r.get("Action") or "",
                    "target_action": r.get("priceTargetAction") or "",
                    "target": float(r["currentPriceTarget"]) if r.get("currentPriceTarget") else None,
                    "prior_target": float(r["priorPriceTarget"]) if r.get("priorPriceTarget") else None,
                }
            )
    targets = t.analyst_price_targets or {}
    rec = t.recommendations_summary
    trend = rec.to_dict(orient="records") if rec is not None and len(rec) else []
    return {"actions": rows, "price_targets": targets, "recommendation_trend": trend}


def street_view(
    ticker: str,
    *,
    days: int = 365,
    root: Path | None = None,
    fetch: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Latest rating and target per broker, rating mix, recent changes, and consensus targets."""
    raw = (fetch or _yahoo_street)(ticker)
    firms = load_firms(root)
    since = (date.today() - timedelta(days=days)).isoformat()
    actions = sorted(raw.get("actions", []), key=lambda r: r["date"], reverse=True)
    latest: dict[str, dict[str, Any]] = {}
    for a in actions:
        if a["date"] < since:
            continue
        key = _norm(a["firm"])
        if key not in latest:
            latest[key] = a
    rows = []
    for a in latest.values():
        f = match_firm(a["firm"], firms)
        rows.append(
            {
                **a,
                "bucket": grade_bucket(a["to_grade"]),
                "tracked_firm": f["id"] if f else None,
                "priority": f.get("priority", 9) if f else 9,
                "target_change_pct": (
                    round(100 * (a["target"] / a["prior_target"] - 1), 1)
                    if a.get("target") and a.get("prior_target")
                    else None
                ),
            }
        )
    rows.sort(key=lambda r: r["date"], reverse=True)  # newest first ...
    rows.sort(key=lambda r: r["priority"])  # ... within priority (stable sort)
    mix = {"buy": 0, "hold": 0, "sell": 0, "other": 0}
    for r in rows:
        mix[r["bucket"]] += 1
    recent_cut = [r for r in rows if r.get("target_change_pct") is not None and r["target_change_pct"] < 0]
    recent_raise = [r for r in rows if r.get("target_change_pct") is not None and r["target_change_pct"] > 0]
    downgrades = [a for a in actions if a["date"] >= since and a["action"] == "down"]
    upgrades = [a for a in actions if a["date"] >= since and a["action"] == "up"]
    newest = actions[0]["date"] if actions else None
    return {
        "ticker": ticker,
        "window_days": days,
        "brokers_with_actions": len(rows),
        "rating_mix_latest": mix,
        "targets_cut": len(recent_cut),
        "targets_raised": len(recent_raise),
        "upgrades": [{k: u[k] for k in ("date", "firm", "from_grade", "to_grade")} for u in upgrades[:10]],
        "downgrades": [{k: d[k] for k in ("date", "firm", "from_grade", "to_grade")} for d in downgrades[:10]],
        "latest_by_firm": rows,
        "consensus_targets": raw.get("price_targets", {}),
        "recommendation_trend": raw.get("recommendation_trend", []),
        "data_through": newest,
        "note": (
            "Source: Yahoo Finance upgrade/downgrade history. It can lag by weeks; check the press for actions "
            "after data_through. Ratings and targets are not the analysts' reasoning: record the thesis "
            "separately with `ic-desk voices add --type research`."
        ),
    }


# ---------------------------------------------------------------------------
# Coverage: what each tracked firm has said, and what's missing
# ---------------------------------------------------------------------------

_CLASS_COVER = {
    "stock": {"equities"},
    "etf": {"equities"},
    "commodity": {"commodities", "metals", "energy"},
    "fx": {"fx", "macro"},
    "crypto": {"crypto"},
    "index": {"equities", "macro"},
    "rates": {"rates", "macro"},
}


def relevant_firms(asset_class: str, firms: list[dict[str, Any]], extra_tags: set[str] | None = None) -> list[dict[str, Any]]:
    want = set(_CLASS_COVER.get(asset_class, {"equities"})) | (extra_tags or set())
    out = [f for f in firms if want & set(f.get("covers", []))]
    return sorted(out, key=lambda f: (f.get("priority", 9), f.get("name", "")))


def research_coverage(
    *,
    asset_key: str,
    asset_class: str,
    company: str,
    ticker: str | None,
    voices: list[dict[str, Any]],
    street: dict[str, Any] | None = None,
    extra_tags: set[str] | None = None,
    max_priority: int = 2,
    root: Path | None = None,
) -> dict[str, Any]:
    """Per tracked firm: its latest rating (stocks), recorded research views, and searches for the gaps."""
    firms = load_firms(root)
    rel = [f for f in relevant_firms(asset_class, firms, extra_tags) if f.get("priority", 9) <= max_priority]
    by_firm_rating = {r["tracked_firm"]: r for r in (street or {}).get("latest_by_firm", []) if r.get("tracked_firm")}
    year = date.today().year
    rows, gaps = [], []
    for f in rel:
        notes = [
            v for v in voices
            if (m := match_firm(v.get("organization") or "", firms)) is not None and m["id"] == f["id"]
        ]
        rating = by_firm_rating.get(f["id"])
        searches = []
        for p in f.get("public") or []:
            if "." in p and " " not in p:
                searches.append(f'site:{p.split("/")[0]} "{company}"')
        searches.append(f'"{f["name"].split(" (")[0]}" "{company}" {year} research OR note OR outlook')
        row = {
            "firm_id": f["id"],
            "firm": f["name"],
            "category": f.get("category"),
            "access": f.get("access"),
            "priority": f.get("priority"),
            "rating": (
                {k: rating[k] for k in ("date", "to_grade", "from_grade", "target", "prior_target", "target_change_pct")}
                if rating else None
            ),
            "recorded_views": [
                {k: v.get(k) for k in ("id", "published_date", "speaker", "stance", "quote", "verified", "source_url")}
                for v in notes
            ],
            "public_research": f.get("public") or [],
        }
        rows.append(row)
        if not notes:
            gaps.append({"firm": f["name"], "access": f.get("access"), "has_rating": bool(rating), "searches": searches[:3]})
    stance_mix: dict[str, int] = {}
    for r in rows:
        for v in r["recorded_views"]:
            stance_mix[v["stance"]] = stance_mix.get(v["stance"], 0) + 1
    return {
        "asset": asset_key,
        "asset_class": asset_class,
        "firms_considered": len(rows),
        "firms_with_recorded_views": sum(1 for r in rows if r["recorded_views"]),
        "stance_mix": stance_mix,
        "firms": rows,
        "gaps": gaps,
        "how_to_record": (
            f'ic-desk voices add {asset_key} --type research --org "<firm>" --speaker "<analyst or team>" '
            '--stance bullish|bearish|neutral|mixed --quote "<exact words>" --url <public page or press report> --date YYYY-MM-DD'
        ),
        "note": (
            "Most sell-side reports are client-only: cite firms' public research pages, or press reports of their notes "
            "(record those as reported speech in --context). Never describe a report you have not seen."
        ),
    }
