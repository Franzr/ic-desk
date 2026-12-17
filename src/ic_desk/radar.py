"""Market radar: a weekly, market-wide scan for what big players are doing.

Sections (each fetched independently; failures go to data_gaps):
- activist_13d:     new and amended 13D filings (5%+ holders seeking influence), market-wide
- new_5pct_holders: new 13G filings (fresh 5%+ passive stakes) by non-index filers
- insider_buying:   open-market Form 4 purchases, clustered (2+ insiders) or large (>= $1M)
- cot_extremes:     configured commodities/FX/crypto/indices whose speculator positioning is at a
                    3-year extreme or moved sharply
- tracked_players:  what the funds in config/funds.yaml filed in the window (13D/G, 13F, letters)
- thirteen_f:       latest-quarter 13F discovery highlights (new concentrated bets, big adds)
- portfolio_hits:   any of the above touching a portfolio or watchlist symbol
- recent_voices:    quotes recorded in the window
"""

from __future__ import annotations

import re
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import requests

from ic_desk.assets import load_assets
from ic_desk.config import load_funds, reports_dir

DAILY_INDEX_URL = "https://www.sec.gov/Archives/edgar/daily-index/{year}/QTR{q}/form.{ymd}.idx"
ARCHIVE_TXT_URL = "https://www.sec.gov/Archives/{path}"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"

PASSIVE_NAME_RE = re.compile(
    r"VANGUARD|BLACKROCK|STATE STREET|FMR LLC|FIDELITY|GEODE|NORTHERN TRUST|INVESCO|SCHWAB|"
    r"DIMENSIONAL|T\. ?ROWE|CAPITAL RESEARCH|JPMORGAN|MORGAN STANLEY|GOLDMAN SACHS|UBS|BANK OF AMERICA|"
    r"WELLS FARGO|CITIGROUP|BARCLAYS|NOMURA|ROYAL BANK|AMERIPRISE|MELLON|LEGAL & GENERAL",
    re.I,
)
SPECULATOR_KEYS = ("managed_money", "leveraged_funds")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def parse_display_name(name: str) -> dict[str, Any]:
    """'Nexxen International Ltd.  (NEXN, NEXNF)  (CIK 0001849396)' -> name, tickers, cik."""
    cik = re.search(r"\(CIK (\d+)\)", name or "")
    tickers: list[str] = []
    for grp in re.findall(r"\(([A-Z0-9.\-, ]+)\)", name or ""):
        if grp.startswith("CIK"):
            continue
        tickers += [t.strip() for t in grp.split(",") if t.strip()]
    clean = re.sub(r"\s*\([^)]*\)", "", name or "").strip()
    return {"name": clean, "tickers": tickers, "cik": cik.group(1).zfill(10) if cik else None}


def _filer_profiles(ciks: list[str], root: Path | None) -> dict[str, dict[str, Any]]:
    """Latest 13F footprint (category, book) for filer CIKs, if the ownership store exists."""
    if not ciks:
        return {}
    try:
        from ic_desk.ownership import connect_store, store_path

        conn = connect_store(store_path(root), read_only=True)
    except Exception:  # noqa: BLE001
        return {}
    try:
        rows = conn.execute(
            """
            SELECT cik, arg_max(category, period) AS category, arg_max(book_long, period) AS book_usd
            FROM filer_period WHERE cik IN (SELECT unnest(?::VARCHAR[])) GROUP BY cik
            """,
            [ciks],
        ).fetchall()
        return {r[0]: {"category": r[1], "book_usd": round(r[2] or 0)} for r in rows}
    finally:
        conn.close()


def _portfolio_symbols(root: Path | None) -> dict[str, str]:
    try:
        from ic_desk.portfolio import load_portfolio

        return {str(p.get("symbol", "")).upper(): str(p.get("status", "")) for p in load_portfolio(root).get("positions", [])}
    except Exception:  # noqa: BLE001
        return {}


def _efts_all(forms: list[str], start: date, end: date, user_agent: str, max_pages: int) -> tuple[list[dict], int]:
    from ic_desk.voices import _efts

    hits: list[dict] = []
    total = 0
    for page in range(max_pages):
        data = _efts("", forms, start, end, user_agent, page=page)
        batch = data.get("hits", {}).get("hits", [])
        total = data.get("hits", {}).get("total", {}).get("value", 0)
        hits += batch
        if len(batch) < 100 or len(hits) >= total:
            break
        time.sleep(0.2)
    return hits, total


# ---------------------------------------------------------------------------
# sections
# ---------------------------------------------------------------------------


def scan_stake_filings(
    days: int = 7,
    *,
    max_pages: int = 5,
    root: Path | None = None,
    user_agent: str | None = None,
    efts_all: Callable[..., tuple[list[dict], int]] | None = None,
) -> dict[str, Any]:
    """Market-wide 13D (activist) and new 13G (passive 5%+) filings in the window."""
    from ic_desk.voices import _hit_url

    ua = user_agent or load_funds(root)[0]
    end = date.today()
    start = end - timedelta(days=days)
    fetch = efts_all or _efts_all
    # EDGAR full-text search returns nothing when "/A" forms are listed; root forms include amendments.
    d_hits, d_total = fetch(["SCHEDULE 13D", "SC 13D"], start, end, ua, max_pages)
    g_hits, g_total = fetch(["SCHEDULE 13G", "SC 13G"], start, end, ua, max_pages)

    def rows(hits: list[dict]) -> list[dict[str, Any]]:
        out, seen = [], set()
        for h in hits:
            src = h["_source"]
            adsh = src.get("adsh") or h["_id"].split(":")[0]
            if adsh in seen:
                continue
            seen.add(adsh)
            names = [parse_display_name(n) for n in src.get("display_names") or []]
            if not names:
                continue
            out.append(
                {
                    "accession": adsh,
                    "form": src.get("form") or src.get("file_type"),
                    "file_date": src.get("file_date"),
                    "subject": names[0],
                    "filers": names[1:],
                    "url": _hit_url(h),
                }
            )
        return out

    d_rows, g_rows = rows(d_hits), rows(g_hits)
    filer_ciks = sorted({f["cik"] for r in d_rows + g_rows for f in r["filers"] if f["cik"]})
    profiles = _filer_profiles(filer_ciks, root)
    for r in d_rows + g_rows:
        for f in r["filers"]:
            f.update(profiles.get(f["cik"] or "", {}))
        r["is_amendment"] = str(r["form"]).endswith("/A")

    def passive(r: dict[str, Any]) -> bool:
        return all(
            PASSIVE_NAME_RE.search(f["name"]) or f.get("category") in {"index_or_broad", "market_maker_or_options"}
            for f in r["filers"]
        ) if r["filers"] else False

    newest = sorted(d_rows, key=lambda r: r["file_date"] or "", reverse=True)
    activist = [r for r in newest if not r["is_amendment"]] + [r for r in newest if r["is_amendment"]]
    new_13g = [r for r in g_rows if not r["is_amendment"] and not passive(r)]
    new_13g.sort(key=lambda r: -max([f.get("book_usd") or 0 for f in r["filers"]] or [0]))
    return {
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "activist_13d": {"total_filings": d_total, "originals": sum(1 for r in d_rows if not r["is_amendment"]), "filings": activist},
        "new_5pct_holders": {
            "total_13g_filings": g_total,
            "scanned": len(g_rows),
            "non_passive_new": new_13g,
            "all_rows": g_rows,
            "note": "Original 13G filings only (fresh 5% crossings), excluding index/bank filers.",
        },
    }


def _form4_index(days: int, user_agent: str) -> dict[str, dict[str, Any]]:
    """accession -> {path, ciks, names, date} for Form 4 filings in the last `days` days (daily index)."""
    out: dict[str, dict[str, Any]] = {}
    today = date.today()
    for back in range(days + 1):
        d = today - timedelta(days=back)
        if d.weekday() >= 5:
            continue
        url = DAILY_INDEX_URL.format(year=d.year, q=(d.month - 1) // 3 + 1, ymd=d.strftime("%Y%m%d"))
        resp = requests.get(url, headers={"User-Agent": user_agent}, timeout=30)
        if resp.status_code in (403, 404) and back <= 1 or resp.status_code == 404:
            continue  # today's/yesterday's index not published yet (SEC answers 403), or a holiday
        resp.raise_for_status()
        time.sleep(0.15)
        for line in resp.text.splitlines():
            if not line.startswith("4 "):
                continue
            m = re.match(r"^4\s+(.+?)\s{2,}(\d+)\s+(\d{8})\s+(\S+)\s*$", line)
            if not m:
                continue
            name, cik, filed, path = m.groups()
            acc = path.rsplit("/", 1)[-1].replace(".txt", "")
            rec = out.setdefault(acc, {"path": path, "ciks": set(), "names": {}, "date": filed})
            rec["ciks"].add(cik.zfill(10))
            rec["names"][cik.zfill(10)] = name.strip()
    return out


class _RateLimiter:
    """Thread-safe spacing of requests (SEC asks for at most 10 per second)."""

    def __init__(self, per_second: float) -> None:
        import threading

        self.interval = 1.0 / per_second
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.time()
            at = max(now, self.next_at)
            self.next_at = at + self.interval
        if at > now:
            time.sleep(at - now)


def _issuer_priority(n_filings: int, in_portfolio: bool) -> tuple[int, int]:
    # Portfolio first; then 2-10 insider filings (where buying clusters show up); then single filings;
    # issuers with dozens of filings in a week are usually grant/ESPP batches.
    if in_portfolio:
        return (0, -n_filings)
    if 2 <= n_filings <= 10:
        return (1, -n_filings)
    if n_filings == 1:
        return (2, 0)
    return (3, n_filings)


def scan_insider_buying(
    days: int = 7,
    *,
    max_filings: int = 600,
    min_cluster: int = 2,
    large_buy_usd: float = 1e6,
    workers: int = 6,
    root: Path | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """Open-market insider purchases across listed companies: clusters (2+ insiders) and large buys."""
    from concurrent.futures import ThreadPoolExecutor

    from ic_desk.ownership import _sec_tickers
    from ic_desk.sec_filings import parse_form4_xml

    ua = user_agent or load_funds(root)[0]
    listed = {v["cik"]: t for t, v in _sec_tickers(root).items()}
    portfolio = set(_portfolio_symbols(root))
    index = _form4_index(days, ua)
    by_issuer: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for acc, rec in index.items():
        issuer = next((c for c in rec["ciks"] if c in listed), None)
        if issuer:
            by_issuer[issuer].append({"acc": acc, **rec})
    ranked = sorted(
        by_issuer.items(),
        key=lambda kv: _issuer_priority(len(kv[1]), (listed.get(kv[0]) or "").upper() in portfolio),
    )
    queue: list[tuple[str, dict[str, Any]]] = []
    for issuer, filings in ranked:
        for f in filings:
            if len(queue) >= max_filings:
                break
            queue.append((issuer, f))

    limiter = _RateLimiter(8.0)
    session = requests.Session()
    session.headers.update({"User-Agent": ua})

    def fetch(item: tuple[str, dict[str, Any]]) -> tuple[str, dict[str, Any] | None, str | None]:
        issuer, f = item
        try:
            limiter.wait()
            resp = session.get(ARCHIVE_TXT_URL.format(path=f["path"]), timeout=30)
            resp.raise_for_status()
            m = re.search(rb"<XML>\s*(.*?)\s*</XML>", resp.content, re.S)
            return issuer, (parse_form4_xml(m.group(1)) if m else None), None
        except Exception as exc:  # noqa: BLE001
            return issuer, None, f"{f['acc']}: {exc}"

    buys: dict[str, list[dict[str, Any]]] = defaultdict(list)
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for issuer, doc, err in pool.map(fetch, queue):
            if err:
                errors.append(err)
            if not doc:
                continue
            for tx in doc["transactions"]:
                if tx["code"] == "P" and (tx["value_usd"] or 0) > 0:
                    buys[issuer].append(
                        {"insider": doc["insider_name"], "role": doc["role"], "date": tx["date"],
                         "shares": tx["shares"], "price": tx["price_usd"], "value_usd": tx["value_usd"],
                         "rule_10b5_1_plan": tx.get("rule_10b5_1_plan")}
                    )
    results = []
    for issuer, txs in buys.items():
        insiders = sorted({t["insider"] for t in txs})
        total = sum(t["value_usd"] or 0 for t in txs)
        if len(insiders) >= min_cluster or total >= large_buy_usd:
            results.append(
                {
                    "ticker": listed.get(issuer),
                    "issuer_cik": issuer,
                    "insiders": len(insiders),
                    "total_bought_usd": round(total, 2),
                    "cluster": len(insiders) >= min_cluster,
                    "transactions": sorted(txs, key=lambda t: -(t["value_usd"] or 0))[:8],
                }
            )
    results.sort(key=lambda r: (not r["cluster"], -r["total_bought_usd"]))
    return {
        "days": days,
        "form4_filings_in_window": len(index),
        "issuers_with_filings": len(by_issuer),
        "filings_parsed": len(queue),
        "results": results,
        "errors": errors[:10],
        "note": (
            "Only open-market purchases (code P) count. Checked first: portfolio names, then companies with "
            f"2-10 insider filings in the window; {len(queue)} of {len(index)} filings parsed "
            "(raise --max-form4 for full coverage). Small purchases under employee plans can appear as clusters."
        ),
    }


def scan_cot_extremes(
    *, root: Path | None = None, high: float = 90.0, low: float = 10.0, z: float = 2.0,
    cot_fetcher: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Configured assets whose speculator net positioning is at a 3-year extreme or moved sharply."""
    from ic_desk.sec_filings import fetch_cftc_cot

    fetch = cot_fetcher or fetch_cftc_cot
    rows, errors = [], []
    for asset_id, a in load_assets(root).items():
        if not a.get("cot"):
            continue
        try:
            c = fetch(a["cot"], report_type=a.get("cot_report", "auto"), limit=2)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{asset_id}: {exc}")
            continue
        pos = c.get("positioning") or {}
        spec_name = next((k for k in pos if k.startswith(SPECULATOR_KEYS)), None)
        st = pos.get(spec_name) or {}
        if not st:
            continue
        flags = []
        if st["percentile"] >= high:
            flags.append("speculators near 3y max long")
        if st["percentile"] <= low:
            flags.append("speculators near 3y max short")
        if st.get("zscore") is not None and abs(st["zscore"]) >= z:
            flags.append(f"z-score {st['zscore']}")
        others = {k: v.get("percentile") for k, v in pos.items() if k != spec_name and v}
        rows.append(
            {
                "asset": asset_id,
                "name": a.get("name"),
                "market": c.get("market"),
                "report_date": c.get("latest_report_date"),
                "speculator_group": spec_name,
                "net": st["latest"],
                "change_4w": st.get("change_4w"),
                "percentile": st["percentile"],
                "zscore": st.get("zscore"),
                "other_groups_percentile": others,
                "flags": flags,
                "cot_note": a.get("cot_note"),
            }
        )
        time.sleep(0.2)
    rows.sort(key=lambda r: (not r["flags"], -abs(r["percentile"] - 50)))
    return {"assets": rows, "errors": errors}


def scan_tracked_players(days: int = 7, *, root: Path | None = None, user_agent: str | None = None) -> dict[str, Any]:
    """Filings made by the funds in config/funds.yaml during the window."""
    ua, funds = (user_agent, load_funds(root)[1]) if user_agent else load_funds(root)
    since = (date.today() - timedelta(days=days)).isoformat()
    interesting = {"SC 13D", "SC 13D/A", "SCHEDULE 13D", "SCHEDULE 13D/A", "SC 13G", "SC 13G/A",
                   "SCHEDULE 13G", "SCHEDULE 13G/A", "13F-HR", "13F-HR/A", "13F-NT", "N-CSR", "N-CSRS",
                   "DFAN14A", "PX14A6G", "40-APP", "ADV", "8-K"}
    out, errors = [], []
    for f in funds:
        cik = str(f.get("cik", "")).zfill(10)
        try:
            time.sleep(0.12)
            resp = requests.get(SUBMISSIONS_URL.format(cik=cik), headers={"User-Agent": ua}, timeout=30)
            resp.raise_for_status()
            rec = resp.json().get("filings", {}).get("recent", {})
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{f.get('id')}: {exc}")
            continue
        items = []
        for form, fdate, acc, doc in zip(rec.get("form", []), rec.get("filingDate", []),
                                         rec.get("accessionNumber", []), rec.get("primaryDocument", [])):
            if fdate < since:
                break  # newest first
            if form.upper() in interesting:
                items.append({
                    "form": form, "filing_date": fdate, "accession": acc,
                    "url": f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{doc.split('/')[-1]}",
                })
        if items:
            out.append({"fund_id": f.get("id"), "fund_name": f.get("name"), "filings": items})
    return {"days": days, "funds_with_filings": out, "errors": errors,
            "note": "13D/13G filings here are the fund's own 5%+ stakes; open each to see the subject company."}


def _thirteen_f_highlights(root: Path | None, limit: int = 8) -> dict[str, Any] | None:
    from ic_desk.ownership import discover_players

    d = discover_players(limit=limit, root=root)
    keep = ("period", "compared_with", "new_concentrated_positions", "big_conviction_adds", "most_new_buyers")
    return {k: d[k] for k in keep}


# ---------------------------------------------------------------------------
# radar
# ---------------------------------------------------------------------------


def build_radar(
    *,
    days: int = 7,
    max_form4: int = 600,
    sections: set[str] | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    from ic_desk.voices import list_voices

    want = sections or {"stakes", "insiders", "cot", "players", "13f", "voices"}
    gaps: list[dict[str, str]] = []

    def run(name: str, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            gaps.append({"section": name, "error": f"{exc.__class__.__name__}: {str(exc)[:300]}"})
            return None

    radar: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "days": days,
    }
    if "stakes" in want:
        radar["stakes"] = run("stakes", lambda: scan_stake_filings(days, root=root))
    if "insiders" in want:
        radar["insider_buying"] = run("insider_buying", lambda: scan_insider_buying(days, max_filings=max_form4, root=root))
    if "cot" in want:
        radar["cot_extremes"] = run("cot_extremes", lambda: scan_cot_extremes(root=root))
    if "players" in want:
        radar["tracked_players"] = run("tracked_players", lambda: scan_tracked_players(days, root=root))
    if "13f" in want:
        radar["thirteen_f"] = run("thirteen_f", lambda: _thirteen_f_highlights(root))
    if "voices" in want:
        since = (date.today() - timedelta(days=days)).isoformat()
        radar["recent_voices"] = run("recent_voices", lambda: [v for v in list_voices(limit=200) if (v.get("added_at") or "")[:10] >= since])

    # Name the subject company of tracked funds' 13D/13G filings using the market-wide stake scan.
    st = radar.get("stakes") or {}
    subjects = {
        r["accession"]: r["subject"]
        for r in ((st.get("activist_13d") or {}).get("filings") or []) + ((st.get("new_5pct_holders") or {}).get("all_rows") or [])
    }
    for f in ((radar.get("tracked_players") or {}).get("funds_with_filings") or []):
        for item in f["filings"]:
            if item.get("accession") in subjects:
                item["subject"] = subjects[item["accession"]]

    radar["portfolio_hits"] = _portfolio_hits(radar, _portfolio_symbols(root))
    radar["data_gaps"] = gaps
    return radar


def _portfolio_hits(radar: dict[str, Any], symbols: dict[str, str]) -> list[dict[str, Any]]:
    if not symbols:
        return []
    hits = []
    st = radar.get("stakes") or {}
    for section, rows in (("activist_13d", (st.get("activist_13d") or {}).get("filings", [])),
                          ("new_5pct_holders", (st.get("new_5pct_holders") or {}).get("non_passive_new", []))):
        for r in rows:
            for t in r["subject"].get("tickers", []):
                if t.upper() in symbols:
                    hits.append({"symbol": t.upper(), "status": symbols[t.upper()], "section": section,
                                 "detail": f"{r['form']} by {', '.join(f['name'] for f in r['filers'])} on {r['file_date']}",
                                 "url": r["url"]})
    for r in ((radar.get("insider_buying") or {}).get("results") or []):
        if (r.get("ticker") or "").upper() in symbols:
            hits.append({"symbol": r["ticker"].upper(), "status": symbols[r["ticker"].upper()], "section": "insider_buying",
                         "detail": f"{r['insiders']} insiders bought ${r['total_bought_usd']:,.0f}"})
    return hits


def _usd(v: Any) -> str:
    from ic_desk.dossier import _usd as u

    return u(v)


def render_radar_markdown(r: dict[str, Any]) -> str:
    from ic_desk.dossier import _table

    md = [
        f"# Market Radar — last {r['days']} days",
        f"**Generated:** {r['generated_at']}",
        "",
        "What big players did this week, market-wide. Each item links to its source filing. "
        "Use `ic-desk dossier <ticker>` to go deeper on anything here.",
        "",
    ]
    hits = r.get("portfolio_hits") or []
    md.append("## 1. Touching your portfolio or watchlist")
    md.append(_table(["Symbol", "Status", "What", "Detail", "Link"],
                     [[h["symbol"], h["status"], h["section"], h["detail"], h.get("url", "")] for h in hits])
              if hits else "_Nothing this week._\n")

    st = r.get("stakes") or {}
    a = st.get("activist_13d") or {}
    md.append(f"## 2. Activist stakes (13D) — {a.get('originals', 0)} new, {a.get('total_filings', 0)} total incl. amendments")
    md.append(_table(
        ["Date", "Form", "Company", "Tickers", "Filer(s)", "Filer type", "Link"],
        [[x["file_date"], x["form"], x["subject"]["name"], ", ".join(x["subject"]["tickers"]),
          ", ".join(f["name"] for f in x["filers"]),
          ", ".join(filter(None, (f.get("category") for f in x["filers"]))) or "", x["url"]]
         for x in (a.get("filings") or [])[:40]],
    ))
    g = st.get("new_5pct_holders") or {}
    md.append(f"## 3. New 5%+ stakes by non-index holders (13G) — {len(g.get('non_passive_new') or [])} of {g.get('scanned', 0)} scanned")
    md.append(_table(
        ["Date", "Company", "Tickers", "Filer(s)", "Filer book", "Link"],
        [[x["file_date"], x["subject"]["name"], ", ".join(x["subject"]["tickers"]),
          ", ".join(f["name"] for f in x["filers"]),
          _usd(max([f.get("book_usd") or 0 for f in x["filers"]] or [0])), x["url"]]
         for x in (g.get("non_passive_new") or [])[:40]],
    ))

    ins = r.get("insider_buying") or {}
    md.append(f"## 4. Insider buying (Form 4 open-market purchases) — {ins.get('filings_parsed', 0)} of {ins.get('form4_filings_in_window', 0)} filings checked")
    md.append(_table(
        ["Ticker", "Cluster?", "Insiders", "Total bought", "Largest buys"],
        [[x["ticker"], "yes" if x["cluster"] else "", x["insiders"], _usd(x["total_bought_usd"]),
          "; ".join(f"{t['insider']} ({t['role']}) {_usd(t['value_usd'])} on {t['date']}" for t in x["transactions"][:3])]
         for x in (ins.get("results") or [])[:30]],
    ))
    if ins.get("note"):
        md.append(ins["note"] + "\n")

    cot = (r.get("cot_extremes") or {}).get("assets") or []
    md.append("## 5. Futures positioning (CFTC) — speculators vs their 3-year range")
    md.append(_table(
        ["Asset", "Report", "Speculator net", "Δ4w", "3y percentile", "z", "Other groups (percentile)", "Flags"],
        [[x["name"], x["report_date"], f"{x['net']:,}", x["change_4w"], x["percentile"], x["zscore"],
          "; ".join(f"{k.split(' ')[0]} {v}" for k, v in x["other_groups_percentile"].items()),
          "; ".join(x["flags"])] for x in cot],
    ))
    md.append("Percentile 100 = most long in 3 years, 0 = most short. FX futures are quoted as the currency vs USD; see config/assets.yaml cot_note.\n")

    tp = (r.get("tracked_players") or {}).get("funds_with_filings") or []
    md.append("## 6. Tracked funds' own filings")
    md.append(_table(["Fund", "Filings"],
                     [[f["fund_name"], "; ".join(
                         f"{x['form']} {x['filing_date']}" + (f" on {x['subject']['name']}" if x.get("subject") else "") + f" {x['url']}"
                         for x in f["filings"][:6])] for f in tp])
              if tp else "_No filings by tracked funds in the window._\n")

    tf = r.get("thirteen_f") or {}
    if tf:
        md.append(f"## 7. Latest 13F quarter highlights ({tf.get('period')} vs {tf.get('compared_with')})")
        md.append("These change only when a new quarter is loaded (`ic-desk 13f sync`).\n")
        md.append("**New concentrated positions**\n")
        md.append(_table(["Filer", "Category", "Book", "Security", "Weight"],
                         [[x["filer"], x["category"], _usd(x["book_usd"]), x["issuer"], f"{x['weight_pct']}%"]
                          for x in tf.get("new_concentrated_positions", [])]))
        md.append("**Big conviction adds**\n")
        md.append(_table(["Filer", "Category", "Book", "Security", "Weight (prev)"],
                         [[x["filer"], x["category"], _usd(x["book_usd"]), x["issuer"], f"{x['weight_pct']}% ({x['prev_weight_pct']}%)"]
                          for x in tf.get("big_conviction_adds", [])]))
        md.append("**Most new discretionary buyers**\n")
        md.append(_table(["Security", "New holders", "New $", "Avg weight"],
                         [[x["issuer"], x["new_holders"], _usd(x["new_value_usd"]), f"{x['avg_weight_pct']}%"]
                          for x in tf.get("most_new_buyers", [])]))

    rv = r.get("recent_voices") or []
    md.append("## 8. Voices recorded this week")
    md.append(_table(["Asset", "Date", "Speaker", "Organization", "Stance", "Verified", "Quote"],
                     [[v["asset"], v["published_date"], v["speaker"], v["organization"], v["stance"],
                       {1: "yes", 0: "NO"}.get(v["verified"], "unchecked"), v["quote"][:160]] for v in rv])
              if rv else "_None._\n")

    md.append("## Data gaps")
    gaps = r.get("data_gaps") or []
    md.append("\n".join(f"- **{g['section']}**: {g['error']}" for g in gaps) + "\n" if gaps else "_None._\n")
    return "\n".join(md).rstrip() + "\n"


def save_radar(r: dict[str, Any], root: Path | None = None) -> dict[str, str]:
    import json

    out_dir = reports_dir(root) / date.today().isoformat()
    out_dir.mkdir(parents=True, exist_ok=True)
    md = out_dir / "market-radar.md"
    js = out_dir / "market-radar.json"
    md.write_text(render_radar_markdown(r), encoding="utf-8")
    js.write_text(json.dumps(r, indent=2, default=str), encoding="utf-8")
    return {"markdown": str(md), "json": str(js)}
