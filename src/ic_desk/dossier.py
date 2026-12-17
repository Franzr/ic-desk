"""Asset dossier: one fact pack per asset that the bull, bear and IC agents all argue from.

`ic-desk dossier TSM` gathers, with sources and dates:
- price, returns, valuation and short interest
- the full 13F ownership map (all filers) and tracked funds
- insider trading (Form 4, planned vs discretionary sales), 5%+ stake filers (13D/13G)
- recent material SEC filings
- voices: recorded quotes (with verification status) and verbatim excerpts from fund reports,
  activist filings and proxy letters
- who to research next (voice targets with search queries)
- for commodities, FX, crypto, indices and rates: CFTC positioning with 3-year percentiles and the
  13F holders of proxy ETFs/stocks
Every section is fetched independently; a failure is recorded under data_gaps instead of stopping.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from ic_desk.assets import match_asset
from ic_desk.config import reports_dir


def _default_sources() -> dict[str, Callable[..., Any]]:
    from ic_desk.library import search_library
    from ic_desk.market import fetch_market_snapshot
    from ic_desk.ownership import _sec_tickers, holders
    from ic_desk.sec_filings import fetch_cftc_cot, fetch_form4_summary, fetch_recent_filings
    from ic_desk.research import street_view
    from ic_desk.voices import filing_mentions, stake_filers, voices_summary

    return {
        "market": fetch_market_snapshot,
        "holders": holders,
        "sec_tickers": _sec_tickers,
        "form4": fetch_form4_summary,
        "filings": fetch_recent_filings,
        "cot": fetch_cftc_cot,
        "stakes": stake_filers,
        "mentions": filing_mentions,
        "voices": voices_summary,
        "library": search_library,
        "street": street_view,
    }


@dataclass
class _Builder:
    sources: dict[str, Callable[..., Any]]
    gaps: list[dict[str, str]] = field(default_factory=list)

    def run(self, section: str, fn: Callable[[], Any]) -> Any:
        try:
            result = fn()
        except Exception as exc:  # noqa: BLE001
            self.gaps.append({"section": section, "error": f"{exc.__class__.__name__}: {str(exc)[:300]}"})
            return None
        # Some sources report failure in the payload instead of raising.
        if isinstance(result, dict):
            if result.get("error"):
                self.gaps.append({"section": section, "error": str(result["error"])[:300]})
            elif section == "market" and result.get("price") is None:
                self.gaps.append({"section": section, "error": "no price returned (unknown or delisted symbol?)"})
        return result


_TICKER_STOPWORDS = {"ALL", "ON", "IT", "ARE", "A", "AN", "FOR", "ONE", "NOW", "BIG", "CAN", "SO", "KEY", "LOW", "HAS"}


def _compact_holders(h: dict[str, Any] | None, n: int = 10) -> dict[str, Any] | None:
    if not h or "summary" not in h:
        return h
    keep = (
        "top_holders_by_value", "conviction_holders", "biggest_buyers", "biggest_sellers",
        "new_positions", "exits", "prior_holders_without_current_data", "followed_funds",
    )
    out = {k: v for k, v in h.items() if k not in keep}
    for k in keep:
        out[k] = (h.get(k) or [])[:n]
    out["followed_funds"] = h.get("followed_funds") or []
    return out


def build_dossier(
    query: str,
    *,
    days: int = 90,
    voices_days: int = 365,
    max_voice_docs: int = 8,
    filing_voices: bool = True,
    aliases: list[str] | None = None,
    use_openfigi: bool = True,
    root: Path | None = None,
    sources: dict[str, Callable[..., Any]] | None = None,
) -> dict[str, Any]:
    """Build the dossier for a stock/ETF ticker or a configured commodity/FX/crypto/index asset."""
    src = {**_default_sources(), **(sources or {})}
    b = _Builder(src)
    today = date.today()
    since = (today - timedelta(days=days)).isoformat()
    asset = match_asset(query, root)
    dossier: dict[str, Any] = {
        "query": query,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "lookback_days": days,
    }

    if asset:
        dossier.update(_build_non_equity(asset, b, days=days, use_openfigi=use_openfigi, root=root))
    else:
        dossier.update(
            _build_equity(
                query.strip().upper(),
                b,
                since=since,
                voices_days=voices_days,
                max_voice_docs=max_voice_docs,
                filing_voices=filing_voices,
                aliases=aliases or [],
                use_openfigi=use_openfigi,
                root=root,
            )
        )
    dossier["data_gaps"] = b.gaps
    dossier["next_steps"] = _next_steps(dossier)
    return dossier


def _build_equity(
    ticker: str,
    b: _Builder,
    *,
    since: str,
    voices_days: int,
    max_voice_docs: int,
    filing_voices: bool,
    aliases: list[str],
    use_openfigi: bool,
    root: Path | None,
) -> dict[str, Any]:
    from ic_desk.voices import company_search_name, voice_targets

    out: dict[str, Any] = {"asset_class": "stock", "ticker": ticker}
    tickers = b.run("sec_ticker_lookup", lambda: b.sources["sec_tickers"](root)) or {}
    sec = tickers.get(ticker) or tickers.get(ticker.replace(".", "-")) or {}
    title = sec.get("title") or ticker
    company = company_search_name(title)
    out.update({"company": title, "company_search_name": company, "sec_cik": sec.get("cik")})

    market = b.run("market", lambda: b.sources["market"](ticker))
    out["market"] = market
    if market and str(market.get("quote_type", "")).upper() == "ETF":
        out["asset_class"] = "etf"

    holders = b.run(
        "ownership_13f",
        lambda: b.sources["holders"](ticker, limit=15, min_book=1e9, use_openfigi=use_openfigi, root=root),
    )
    out["ownership"] = _compact_holders(holders)

    filings = b.run("sec_filings", lambda: b.sources["filings"](ticker, limit=60, root=root)) if sec else None
    if filings:
        recent = [f for f in filings.get("filings", []) if str(f.get("filing_date", "")) >= since]
        forms = {str(f.get("form")) for f in filings.get("filings", [])}
        foreign = bool(forms & {"20-F", "6-K"}) and not (forms & {"10-K", "10-Q"})
        out["filings"] = {
            "entity_name": filings.get("entity_name"),
            "sic_description": filings.get("sic_description"),
            "foreign_private_issuer": foreign,
            "recent_material": [f for f in recent if f.get("form") not in {"4", "4/A"}][:25],
            "latest_annual_or_quarterly": next(
                (f for f in filings.get("filings", []) if f.get("form") in {"10-K", "10-Q", "20-F"}), None
            ),
        }
    else:
        out["filings"] = None

    foreign = bool(out["filings"] and out["filings"]["foreign_private_issuer"])
    if sec and not foreign and out["asset_class"] == "stock":
        out["insiders"] = b.run("insiders_form4", lambda: b.sources["form4"](ticker, limit=40, root=root, since=since))
        if out["insiders"]:
            out["insiders"]["transactions"] = out["insiders"]["transactions"][:25]
    else:
        out["insiders"] = {
            "not_applicable": (
                "Foreign private issuer: insiders do not file Form 4." if foreign else "No Form 4 data for this security."
            )
        }

    if sec:
        out["stake_filers_13d_13g"] = b.run(
            "stake_filers", lambda: b.sources["stakes"](company, subject_cik=sec.get("cik"), days=400, root=root)
        )
    patterns = [re.escape(company)] + [re.escape(a) for a in aliases]
    if len(ticker) >= 3 and ticker not in _TICKER_STOPWORDS:
        patterns.append(rf"\b{re.escape(ticker)}\b")
    out["voices"] = {
        "recorded": b.run("voices_recorded", lambda: b.sources["voices"](ticker)),
        "filing_excerpts": (
            b.run(
                "voices_filings",
                lambda: b.sources["mentions"](
                    company, patterns=patterns, days=voices_days, max_docs=max_voice_docs, root=root
                ),
            )
            if filing_voices
            else None
        ),
    }
    if holders and "summary" in holders:
        out["voice_targets"] = b.run(
            "voice_targets", lambda: voice_targets(holders, ticker=ticker, company=company, root=root)
        )
    street = b.run("street_ratings", lambda: b.sources["street"](ticker, root=root)) if out["asset_class"] == "stock" else None
    out["street"] = street
    out["research"] = b.run(
        "research_coverage",
        lambda: _coverage(ticker, out["asset_class"], company, out["voices"].get("recorded"), street, market, root),
    )
    out["library"] = b.run("library", lambda: b.sources["library"](company, limit=5))
    return out


def _build_non_equity(
    asset: dict[str, Any], b: _Builder, *, days: int, use_openfigi: bool, root: Path | None
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "asset_class": asset.get("asset_class", "commodity"),
        "asset_id": asset["id"],
        "ticker": asset.get("symbol"),
        "company": asset.get("name"),
        "asset_config": {k: asset.get(k) for k in ("symbol", "cot", "cot_report", "cot_note", "proxies", "voices")},
    }
    out["market"] = b.run("market", lambda: b.sources["market"](asset["symbol"])) if asset.get("symbol") else None
    if asset.get("cot"):
        out["positioning_cot"] = b.run(
            "cftc_cot", lambda: b.sources["cot"](asset["cot"], report_type=asset.get("cot_report", "auto"), limit=6)
        )
    else:
        out["positioning_cot"] = {"not_applicable": "No liquid CFTC-reported futures market for this asset."}
    proxies = {}
    for entry in asset.get("proxies", []) or []:
        label, _, cusip = str(entry).partition("=")  # "TICKER" or "TICKER=CUSIP"
        lookup = cusip.strip() or label.strip()
        h = b.run(
            f"ownership_13f:{label}",
            lambda lookup=lookup: b.sources["holders"](lookup, limit=10, min_book=1e9, use_openfigi=use_openfigi, root=root),
        )
        proxies[label.strip()] = _compact_holders(h, n=8)
    out["proxy_ownership"] = proxies
    out["voices"] = {
        "recorded": b.run("voices_recorded", lambda: b.sources["voices"](asset["id"].upper())),
        "who_to_listen_to": asset.get("voices", []),
    }
    out["research"] = b.run(
        "research_coverage",
        lambda: _coverage(
            asset["id"].upper(), out["asset_class"], asset.get("name", ""), None, out["voices"].get("recorded"), None, None, root
        ),
    )
    first = next((h for h in proxies.values() if h and "summary" in h), None)
    if first:
        from ic_desk.voices import voice_targets

        out["voice_targets"] = b.run(
            "voice_targets",
            lambda: voice_targets(first, ticker=asset["id"].upper(), company=asset.get("name", ""), root=root),
        )
    out["library"] = b.run("library", lambda: b.sources["library"](asset.get("name", asset["id"]), limit=5))
    return out


_SECTOR_TAGS = {
    "technology": {"tech", "ai", "semis"},
    "communication services": {"internet", "tech", "ai", "media"},
    "energy": {"energy", "commodities"},
    "basic materials": {"metals", "commodities"},
    "financial services": {"credit", "macro"},
}


def _coverage(key, asset_class, company, recorded, street, market, root):
    from ic_desk.research import research_coverage

    tags = set()
    if market:
        tags |= _SECTOR_TAGS.get(str(market.get("sector") or "").lower(), set())
        if "semiconductor" in str(market.get("industry") or "").lower():
            tags.add("semis")
    return research_coverage(
        asset_key=key, asset_class=asset_class, company=company, ticker=None,
        voices=(recorded or {}).get("voices", []), street=street, extra_tags=tags, root=root,
    )


def _next_steps(d: dict[str, Any]) -> list[str]:
    key = d.get("asset_id", "").upper() or d.get("ticker", "")
    steps = [
        "Search the web for recent commentary by each voice target (letters, interviews, conference talks, "
        "podcasts) and record each quote verbatim with `ic-desk voices add` so it is verified against its source.",
        f"Re-run `ic-desk dossier {d.get('query')}` after recording voices so the memos see them.",
    ]
    if d.get("asset_class") in {"stock", "etf"}:
        steps.append(
            "For European or UK listings, check FCA / ESMA national regulator short-position disclosures (>=0.5%)."
        )
        steps.append("Profile unfamiliar holders with `ic-desk players show <CIK>` before citing them.")
    elif d.get("asset_class") == "fx":
        steps.append("Read the COT note for direction: CFTC currency futures are quoted as the currency vs USD.")
    else:
        steps.append("Compare speculator (managed money) and commercial hedger positioning: extremes in opposite directions often precede reversals.")
    if d.get("data_gaps"):
        steps.append("Some sections failed (see data_gaps): say so in the memos instead of filling the gap.")
    gaps = (d.get("research") or {}).get("gaps") or []
    if gaps:
        steps.append(
            f"Research gaps: {len(gaps)} tracked firms have no recorded view yet (see the research section). Check their "
            "public research first; record findings with `ic-desk voices add --type research --org <firm>`."
        )
    steps.append(f"Voices recorded so far are stored under asset key '{key}'.")
    return steps


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------


def _usd(v: Any) -> str:
    if v is None:
        return "n/a"
    try:
        v = float(v)
    except (TypeError, ValueError):
        return str(v)
    sign = "-" if v < 0 else ""
    v = abs(v)
    if v >= 1e12:
        return f"{sign}${v / 1e12:.2f}T"
    if v >= 1e9:
        return f"{sign}${v / 1e9:.2f}B"
    if v >= 1e6:
        return f"{sign}${v / 1e6:.1f}M"
    if v >= 1e3:
        return f"{sign}${v / 1e3:.0f}K"
    return f"{sign}${v:.0f}"


def _pct(v: Any, digits: int = 1) -> str:
    return "n/a" if v is None else f"{float(v):.{digits}f}%"


def _ratio_pct(v: Any) -> str:
    return "n/a" if v is None else f"{float(v) * 100:.1f}%"


def _cell(v: Any) -> str:
    return str(v if v is not None else "").replace("|", "/").replace("\n", " ")


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    if not rows:
        return "_None._\n"
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(_cell(c) for c in r) + " |" for r in rows]
    return "\n".join(lines) + "\n"


def _holder_rows(rows: list[dict[str, Any]], *, flow: bool = True) -> list[list[Any]]:
    out = []
    for h in rows:
        r = [
            h.get("filer"),
            h.get("category"),
            h.get("followed") or "",
            h.get("status"),
            _pct(h.get("weight_pct"), 2),
            _pct(h.get("prev_weight_pct"), 2),
            _usd(h.get("value_usd")),
        ]
        if flow:
            r.append(_usd(h.get("flow_usd_est")))
        r.append(_usd(h.get("book_usd")))
        out.append(r)
    return out


_HOLDER_HEADERS = ["Holder", "Category", "Tracked", "Status", "Weight", "Prev weight", "Value", "Est. flow", "Book"]


def _ownership_md(h: dict[str, Any] | None, title: str) -> str:
    if not h:
        return f"### {title}\n_No 13F data (store empty or security not found)._\n"
    if "summary" not in h:
        return f"### {title}\n_{h.get('error', 'No 13F data.')}_\n"
    s = h["summary"]
    sec = h.get("security", {})
    md = [f"### {title}"]
    md.append(
        f"Quarter **{h.get('period')}** vs **{h.get('compared_with')}** · CUSIP {', '.join(sec.get('cusips', []))} "
        f"({sec.get('issuer')}, resolved by {sec.get('method')}) · period-end price {sec.get('price_period_end')}"
        + (f" · split-adjusted x{h['split_adjustment']}" if h.get("split_adjustment") else "")
    )
    md.append(
        f"- **{s['holders_now']:,} 13F holders** holding {_usd(s['value_held_usd'])}; top 10 hold "
        f"{_pct(s['top10_holders_share_of_13f_value_pct'])} of that."
    )
    md.append(
        f"- Net estimated flow among filers reporting both quarters: **{_usd(s['net_flow_usd_est_comparable_filers'])}** "
        f"({s['status_counts'].get('NEW', 0)} new, {s['status_counts'].get('ADDED', 0)} added, "
        f"{s['status_counts'].get('TRIMMED', 0)} trimmed, {s['status_counts'].get('EXITED', 0)} exited)."
    )
    md.append("\n**Flow by holder type** (inferred from each filer's 13F footprint)\n")
    md.append(
        _table(
            ["Category", "Holders", "Value", "Net est. flow", "Buyers", "Sellers", "New", "Exited"],
            [
                [k, v["holders"], _usd(v["value_usd"]), _usd(v["net_flow_usd_est"]), v["buyers"], v["sellers"], v["new"], v["exited"]]
                for k, v in s["by_category"].items()
            ],
        )
    )
    for key, label in (
        ("conviction_holders", "Conviction holders (largest share of their own portfolio)"),
        ("biggest_buyers", "Biggest buyers (excl. index/market-maker filers)"),
        ("biggest_sellers", "Biggest sellers (excl. index/market-maker filers)"),
        ("new_positions", "New positions"),
        ("exits", "Exits"),
        ("top_holders_by_value", "Largest holders by value"),
    ):
        md.append(f"\n**{label}**\n")
        md.append(_table(_HOLDER_HEADERS, _holder_rows(h.get(key) or [])))
    unknown = h.get("prior_holders_without_current_data") or []
    if unknown:
        md.append("\n**Held last quarter, current position unknown** (withheld, notice-only or not yet filed — not sales)\n")
        md.append(
            _table(
                ["Holder", "Status", "Prev weight", "Prev value"],
                [[u["filer"], u["status"], _pct(u.get("prev_weight_pct"), 2), _usd(u.get("prev_value_usd"))] for u in unknown],
            )
        )
    followed = h.get("followed_funds") or []
    md.append("\n**Tracked funds (config/funds.yaml)**\n")
    md.append(
        _table(
            ["Fund", "Via", "Status", "Weight", "Prev weight", "Shares chg", "Est. flow"],
            [
                [f.get("followed"), f.get("via") or "", f.get("status"), _pct(f.get("weight_pct"), 2),
                 _pct(f.get("prev_weight_pct"), 2), _pct(f.get("shares_change_pct")), _usd(f.get("flow_usd_est"))]
                for f in followed
            ],
        )
    )
    not_holding = h.get("followed_funds_not_holding") or []
    if not_holding:
        md.append("Not holding: " + ", ".join(f["fund_id"] for f in not_holding) + "\n")
    opt = h.get("options") or {}
    if opt:
        md.append(
            f"\n**13F options** · puts {_usd(opt['put']['notional_usd'])} ({opt['put']['holders']} holders, prev "
            f"{_usd(opt['put']['prev_notional_usd'])}) · calls {_usd(opt['call']['notional_usd'])} "
            f"({opt['call']['holders']} holders, prev {_usd(opt['call']['prev_notional_usd'])}) · put/call "
            f"{opt.get('put_call_notional_ratio')}. Mostly market-maker hedges, rarely directional.\n"
        )
    return "\n".join(md) + "\n"


def _market_md(m: dict[str, Any] | None) -> str:
    if not m:
        return "_Market data unavailable._\n"
    si = m.get("short_interest") or {}
    rows = [
        ["Price", m.get("price"), "52w range", f"{m.get('52w_low')} – {m.get('52w_high')}"],
        ["Return 1m / 3m / 1y", f"{_pct(m.get('return_1m_pct'))} / {_pct(m.get('return_3m_pct'))} / {_pct(m.get('return_1y_pct'))}", "Market cap", _usd(m.get("market_cap"))],
        ["P/E trailing / forward", f"{m.get('trailing_pe')} / {m.get('forward_pe')}", "Price / sales", m.get("price_to_sales")],
        ["Gross / operating margin", f"{_ratio_pct(m.get('gross_margins'))} / {_ratio_pct(m.get('operating_margins'))}", "Revenue / earnings growth", f"{_ratio_pct(m.get('revenue_growth'))} / {_ratio_pct(m.get('earnings_growth'))}"],
        ["Shares short (prior month)", f"{si.get('shares_short')} ({si.get('shares_short_prior_month')})", "Short % float / days to cover", f"{_ratio_pct(si.get('short_pct_of_float'))} / {si.get('short_ratio_days_to_cover')}"],
    ]
    empty = {"n/a", "None", "", "None / None", "n/a / n/a", "n/a / None", "None (None)"}
    rows = [r for r in rows if not (str(r[1]) in empty and str(r[3]) in empty)]
    return (
        f"{m.get('name')} · {m.get('sector') or ''} {m.get('industry') or ''} · {m.get('currency')} · "
        f"source: Yahoo Finance (short interest = FINRA bi-monthly via Yahoo), fetched {m.get('fetched_at', '')[:16]}\n\n"
        + _table(["Metric", "Value", "Metric", "Value"], rows)
    )


def _cot_md(c: dict[str, Any] | None, note: str | None) -> str:
    if not c:
        return "_COT data unavailable._\n"
    if c.get("not_applicable"):
        return f"_{c['not_applicable']}_\n"
    md = [f"Market **{c.get('market')}** · report {c.get('latest_report_date')} · CFTC {c.get('report_type')}"]
    if c.get("other_matching_markets"):
        md.append(f"(other matching contracts not used: {', '.join(c['other_matching_markets'])})")
    if note:
        md.append(f"\n> {note}")
    rows = []
    for name, st in (c.get("positioning") or {}).items():
        if st:
            rows.append([name, f"{st['latest']:,}", st.get("change_1w"), st.get("change_4w"), st.get("change_13w"),
                         f"{st['percentile']}", st.get("zscore"), f"{st['min']:,} – {st['max']:,}"])
    md.append("\n" + _table(["Group (net contracts)", "Latest", "Δ1w", "Δ4w", "Δ13w", "3y percentile", "z-score", "3y range"], rows))
    md.append(c.get("note", ""))
    return "\n".join(md) + "\n"


def _research_md(d: dict[str, Any], num: str) -> str:
    md = [f"## {num}. Research from major firms"]
    st = d.get("street")
    if st and st.get("latest_by_firm"):
        mix = st["rating_mix_latest"]
        ct = st.get("consensus_targets") or {}
        trend = st.get("recommendation_trend") or []
        tr = ""
        if trend:
            now, old = trend[0], trend[-1]
            tr = (f" · recommendation trend (strong buy/buy/hold/sell): now {now.get('strongBuy')}/{now.get('buy')}/"
                  f"{now.get('hold')}/{now.get('sell')} vs {now.get('period')}→{old.get('period')} "
                  f"{old.get('strongBuy')}/{old.get('buy')}/{old.get('hold')}/{old.get('sell')}")
        md.append(
            f"**Street ratings** (Yahoo Finance, actions through {st.get('data_through')}): latest rating mix across "
            f"{st['brokers_with_actions']} brokers in the last {st['window_days']} days — {mix['buy']} buy, {mix['hold']} hold, "
            f"{mix['sell']} sell · targets cut by {st['targets_cut']}, raised by {st['targets_raised']} · consensus target "
            f"mean {ct.get('mean')}, median {ct.get('median')}, range {ct.get('low')}–{ct.get('high')} (price {ct.get('current')}){tr}\n"
        )
        md.append(_table(
            ["Firm", "Tracked", "Date", "Rating", "Prior", "Target", "Prior target", "Change"],
            [[r["firm"], "yes" if r.get("tracked_firm") else "", r["date"], r["to_grade"], r["from_grade"],
              r.get("target"), r.get("prior_target"), _pct(r.get("target_change_pct"))]
             for r in st["latest_by_firm"][:25]],
        ))
        if st.get("downgrades") or st.get("upgrades"):
            md.append("Rating changes: " + "; ".join(
                [f"⬇ {x['firm']} {x['from_grade']}→{x['to_grade']} ({x['date']})" for x in st.get("downgrades", [])]
                + [f"⬆ {x['firm']} {x['from_grade']}→{x['to_grade']} ({x['date']})" for x in st.get("upgrades", [])]
            ) + "\n")
        md.append(f"_{st.get('note')}_\n")
    rc = d.get("research")
    if rc:
        views = [(f, v) for f in rc["firms"] for v in f["recorded_views"]]
        md.append(f"**Recorded research views** — {rc['firms_with_recorded_views']} of {rc['firms_considered']} tracked firms · stance mix {rc['stance_mix']}\n")
        md.append(_table(
            ["Firm", "Date", "Analyst / team", "Stance", "Quote", "Verified", "Source"],
            [[f["firm"], v["published_date"], v["speaker"], v["stance"], f"\"{v['quote']}\"",
              {1: "yes", 0: "NO"}.get(v["verified"], "unchecked"), v["source_url"]] for f, v in views],
        ) if views else "_None recorded yet._\n")
        if rc.get("gaps"):
            md.append("**Gaps: tracked firms with no recorded view** (public research first; client-only reports only via press)\n")
            md.append(_table(
                ["Firm", "Access", "Has rating", "Suggested searches"],
                [[g["firm"], g["access"], "yes" if g["has_rating"] else "", " · ".join(g["searches"])] for g in rc["gaps"][:20]],
            ))
        md.append(f"Record a finding: `{rc['how_to_record']}`\n")
    return "\n".join(md) + "\n"


def render_markdown(d: dict[str, Any]) -> str:
    name = d.get("company") or d.get("ticker")
    md: list[str] = [
        f"# Asset Dossier: {name} ({d.get('ticker')})",
        f"**Generated:** {d['generated_at']} · **Asset class:** {d.get('asset_class')} · **Lookback:** {d['lookback_days']} days",
        "",
        "Fact pack for the Bull, Bear and IC agents. Every figure below comes from the named source; "
        "sections that failed are listed under Data gaps and must not be filled with guesses.",
        "",
        "## 1. Market snapshot",
        _market_md(d.get("market")),
    ]
    if d.get("asset_class") in {"stock", "etf"}:
        md += ["## 2. Ownership: who holds it, who's buying and selling (SEC 13F, all filers)", _ownership_md(d.get("ownership"), "All 13F filers")]
        ins = d.get("insiders") or {}
        md.append("## 3. Insiders (Form 4)")
        if ins.get("not_applicable"):
            md.append(f"_{ins['not_applicable']}_\n")
        elif ins:
            md.append(
                f"Since {ins.get('since')}: **{ins['open_market_buys_count']} open-market buys ({_usd(ins['open_market_buys_usd'])})**, "
                f"**{ins['open_market_sells_count']} sales ({_usd(ins['open_market_sells_usd'])})**, of which "
                f"{_usd(ins['planned_10b5_1_sells_usd'])} under pre-planned 10b5-1 plans and "
                f"{_usd(ins['discretionary_sells_usd'])} discretionary.\n"
            )
            md.append(
                _table(
                    ["Insider", "Role", "Bought", "Sold", "of which 10b5-1", "Last trade"],
                    [[x["insider_name"], x["role"], _usd(x["bought_usd"]), _usd(x["sold_usd"]), _usd(x["planned_10b5_1_sales_usd"]), x["last_date"]] for x in ins.get("by_insider", [])[:12]],
                )
            )
        else:
            md.append("_Unavailable._\n")
        st = d.get("stake_filers_13d_13g") or {}
        md.append("## 4. 5%+ holders and activists (13D / 13G, last ~13 months)")
        md.append(
            _table(
                ["Date", "Form", "Filer(s)", "Link"],
                [[f["file_date"], f["form"], ", ".join(x["name"] for x in f["filers"]), f["url"]] for f in st.get("filings", [])[:15]],
            )
        )
        if st.get("company_stakes_in_others"):
            md.append("\n**The company's own 5%+ stakes in other companies**\n")
            md.append(
                _table(
                    ["Date", "Form", "Company", "Link"],
                    [[f["file_date"], f["form"], f["subject"]["name"], f["url"]] for f in st["company_stakes_in_others"][:10]],
                )
            )
        fl = d.get("filings") or {}
        md.append("## 5. Recent material filings")
        if fl:
            md.append(
                _table(
                    ["Date", "Form", "Items / description", "Link"],
                    [[f["filing_date"], f["form"], ", ".join(f.get("items") or []) if isinstance(f.get("items"), list) else (f.get("items") or f.get("description")), f["url"]] for f in fl.get("recent_material", [])[:20]],
                )
            )
            la = fl.get("latest_annual_or_quarterly")
            if la:
                md.append(f"Latest annual/quarterly report: {la['form']} filed {la['filing_date']} — {la['url']}\n")
        else:
            md.append("_Unavailable._\n")
        section_voices = "6"
    else:
        cfg = d.get("asset_config") or {}
        md += ["## 2. Futures positioning (CFTC Commitments of Traders)", _cot_md(d.get("positioning_cot"), cfg.get("cot_note"))]
        md.append("## 3. Institutional ownership of proxies (SEC 13F, all filers)")
        for proxy, h in (d.get("proxy_ownership") or {}).items():
            md.append(_ownership_md(h, proxy))
        section_voices = "4"

    v = d.get("voices") or {}
    md.append(f"## {section_voices}. Voices: what big players are saying")
    rec = v.get("recorded") or {}
    if rec and rec.get("count"):
        md.append(
            f"{rec['count']} recorded ({rec['verified']} verified verbatim, {rec['failed_verification']} failed "
            f"verification, {rec['unchecked']} unchecked) · stance: {rec['by_stance']}\n"
        )
        md.append(
            _table(
                ["Date", "Speaker", "Organization", "Stance", "Quote", "Verified", "Source"],
                [[x["published_date"], x["speaker"], x["organization"], x["stance"], f"\"{x['quote']}\"",
                  {1: "yes", 0: "NO"}.get(x["verified"], "unchecked"), x["source_url"]] for x in rec["voices"][:25]],
            )
        )
    else:
        md.append("_No voices recorded yet. See voice targets below._\n")
    if v.get("who_to_listen_to"):
        md.append("Who to listen to for this asset: " + "; ".join(v["who_to_listen_to"]) + "\n")
    fx = v.get("filing_excerpts") or {}
    if fx.get("documents"):
        md.append(f"\n**In their own words — excerpts from SEC filings** ({fx.get('total_hits')} filings mention the company; {len(fx['documents'])} with prose shown)\n")
        for doc in fx["documents"]:
            md.append(f"- **{doc['filer']}** ({doc['form']}, {doc['file_date']}) — {doc['url']}")
            for e in doc["excerpts"]:
                md.append(f"  > {e}")
        md.append("")
    vt = d.get("voice_targets") or {}
    if vt.get("targets"):
        md.append("\n**Voice targets: whose commentary to look for next**\n")
        md.append(
            _table(
                ["Holder", "Category", "Why", "Recorded?", "Suggested searches"],
                [[t["filer"] + (f" ({t['manager']})" if t.get("manager") else ""), t["category"], "; ".join(t["reasons"]),
                  "yes" if t.get("already_recorded") else "no", " · ".join(t["search_queries"])] for t in vt["targets"]],
            )
        )
        md.append(f"Record a quote: `{vt.get('how_to_record')}`\n")
    lib = d.get("library") or []
    if lib:
        md.append("\n**Local library hits**\n")
        for hit in lib:
            md.append(f"- {hit['title']} ({hit.get('fund') or hit.get('source_type')}): {hit['excerpt']}")
        md.append("")

    md.append(_research_md(d, "7" if d.get("asset_class") in {"stock", "etf"} else "5"))

    md.append("## Data gaps")
    gaps = d.get("data_gaps") or []
    md.append("\n".join(f"- **{g['section']}**: {g['error']}" for g in gaps) + "\n" if gaps else "_None._\n")
    md.append("## Next steps for the analyst")
    md.append("\n".join(f"- {s}" for s in d.get("next_steps", [])) + "\n")
    md.append("## Caveats")
    notes = ((d.get("ownership") or {}).get("notes")) or []
    md.append("\n".join(f"- {n}" for n in notes) or "- 13F data lags up to 45 days and shows long positions only.")
    return "\n".join(md).rstrip() + "\n"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-") or "asset"


def save_dossier(d: dict[str, Any], root: Path | None = None) -> dict[str, str]:
    out_dir = reports_dir(root) / date.today().isoformat()
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = _slug(d.get("asset_id") or d.get("ticker") or d.get("query"))
    md_path = out_dir / f"{slug}-dossier.md"
    json_path = out_dir / f"{slug}-dossier.json"
    md_path.write_text(render_markdown(d), encoding="utf-8")
    json_path.write_text(json.dumps(d, indent=2, default=str), encoding="utf-8")
    return {"markdown": str(md_path), "json": str(json_path)}
