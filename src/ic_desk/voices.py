"""Voices: what big players are saying about an asset.

Three parts:
- `filing_mentions`: deterministic. EDGAR full-text search over filings where managers and
  activists write in their own words (fund shareholder reports N-CSR/N-CSRS, activist 13Ds,
  dissident proxy letters, exempt solicitations), returning verbatim excerpts with links.
- `stake_filers`: who filed 5%+ ownership reports (13D/13G) on the company.
- A voices store (research.db `voices` table) where curated quotes are recorded with speaker,
  date, source and stance. `add_voice` fetches the source and checks that the quote appears
  verbatim, so a memo can't put words in someone's mouth without the record showing it.
- `voice_targets`: who to look for, built from the ownership engine (conviction holders,
  biggest buyers and sellers, new positions, exits, tracked funds), with search queries.
"""

from __future__ import annotations

import io
import re
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup

from ic_desk.config import load_funds
from ic_desk.db import connect

EFTS_URL = "https://efts.sec.gov/LATEST/search-index"
SEC_ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{adsh}/{filename}"
BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"

# Filings where investors speak in their own words.
# EDGAR full-text search matches amendments under their root form; listing a "/A" form in the
# filter makes the search return nothing, so only root forms are used.
VOICE_FORMS = [
    "N-CSR", "N-CSRS",  # fund shareholder reports: manager commentary on contributors/detractors
    "SC 13D", "SCHEDULE 13D",  # activist purpose & letters
    "DFAN14A", "PX14A6G",  # dissident proxy material, exempt solicitations (shareholder letters)
]
STAKE_FORMS = ["SC 13D", "SCHEDULE 13D", "SC 13G", "SCHEDULE 13G"]
STANCES = {"bullish", "bearish", "neutral", "mixed"}
SILENT_CATEGORIES = {"index_or_broad", "market_maker_or_options", "market_maker", "holdings_withheld"}
SOURCE_TYPES = {"letter", "interview", "conference", "podcast", "filing", "news", "social", "research", "other"}

_LEGAL_SUFFIX = {
    "INC", "INC.", "CORP", "CORP.", "CORPORATION", "CO", "CO.", "COMPANY", "LTD", "LTD.", "LIMITED", "PLC",
    "SA", "S.A.", "NV", "N.V.", "AG", "SE", "LLC", "L.L.C.", "LP", "L.P.", "/DE/", "/NEW/", "HOLDINGS", "GROUP",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def company_search_name(title: str) -> str:
    """'TAIWAN SEMICONDUCTOR MANUFACTURING CO LTD' -> 'Taiwan Semiconductor Manufacturing'; 'APPLE INC' -> 'Apple Inc'."""
    tokens = [t for t in re.split(r"\s+", (title or "").strip()) if t]
    core = list(tokens)
    while core and core[-1].upper().strip(",") in _LEGAL_SUFFIX:
        core.pop()
    if not core:
        core = tokens
    if len(core) == 1 and len(tokens) > 1 and len(core[0]) < 6:
        core = tokens[:2]  # a short single word ("Apple", "Intel") is too broad without its suffix
    return " ".join(w.capitalize() if w.isupper() else w for w in core).strip(" ,")


def short_filer_name(name: str) -> str:
    tokens = [t for t in re.split(r"\s+", (name or "").strip().strip(",")) if t]
    while len(tokens) > 1 and (tokens[-1].upper().strip(",") in _LEGAL_SUFFIX or tokens[-1] in {"&", "AND", "and"}):
        tokens.pop()
    return " ".join(tokens).strip(" ,&")


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def quote_in_text(quote: str, page_text: str) -> bool:
    """True if the quote appears verbatim (ignoring case, punctuation and whitespace).

    Ellipses split a quote into fragments that must appear in order.
    """
    haystack = _normalize(page_text)
    fragments = [f for f in re.split(r"\.\.\.|…|\[\.\.\.\]", quote or "") if _normalize(f)]
    if not fragments:
        return False
    pos = 0
    for frag in fragments:
        needle = _normalize(frag)
        idx = haystack.find(needle, pos)
        if idx < 0:
            return False
        pos = idx + len(needle)
    return True


def _html_to_text(html: str) -> str:
    import warnings

    from bs4 import XMLParsedAsHTMLWarning

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)  # SEC .xml primary docs parse fine as HTML
        soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" ")).strip()


def fetch_text(url: str, *, user_agent: str | None = None, max_bytes: int = 15_000_000, timeout: int = 30) -> str:
    """Fetch a web page or PDF and return its plain text."""
    is_sec = "sec.gov" in url
    ua = user_agent if (is_sec and user_agent) else BROWSER_UA
    resp = requests.get(url, headers={"User-Agent": ua}, timeout=timeout, stream=True)
    resp.raise_for_status()
    chunks, size = [], 0
    for chunk in resp.iter_content(chunk_size=1 << 16):
        chunks.append(chunk)
        size += len(chunk)
        if size >= max_bytes:
            break
    body = b"".join(chunks)
    ctype = resp.headers.get("Content-Type", "").lower()
    if "pdf" in ctype or url.lower().endswith(".pdf") or body[:5] == b"%PDF-":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(body))
        return " ".join((p.extract_text() or "") for p in reader.pages)
    return _html_to_text(body.decode(resp.encoding or "utf-8", errors="ignore"))


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z\"“(])|\s[»•|▪■]\s|\s{2,}", text)
    return [re.sub(r"\s+", " ", p).strip() for p in parts if p and p.strip()]


_TABLE_HINTS = re.compile(
    r"holdings table|top ten holdings|top holdings|percentage of (total )?net assets|% of net assets|"
    r"portfolio composition|sector allocation|schedule of (written options|investments)|country allocation|"
    r"accompanying notes|notes to financial statements|statement of (changes|operations|assets)|"
    r"commencement date|purchases and sales of investments|net investment income|financial statements|"
    r"federal (income )?tax|stock split|record date|1940 act|"
    # leveraged / inverse / option-income single-stock ETFs move mechanically; not a view
    r"daily target|seek daily investment results|inverse|2x|option strateg|selling call options|"
    r"income generated (by|from) (its )?(the )?(options|selling)",
    re.I,
)
_PROSE_HINT = re.compile(
    r"\b(is|was|are|were|has|have|had|we|our|contribut\w*|detract\w*|believe\w*|expect\w*|added|sold|bought|"
    r"reduced|increased|initiated|exited|performer\w*|benefit\w*|drove|hurt|helped)\b",
    re.I,
)


# Single-stock leveraged, inverse and option-income ETFs: their reports describe mechanics, not views.
_MECHANICAL_FUND = re.compile(
    r"synthetic (covered call|exposure)|daily target|2x (long|daily)|single[- ]stock|option premiums|yieldmax|"
    r"covered call strateg|seek daily investment results|indirect exposure to the share price",
    re.I,
)


def _is_prose(sentence: str, min_words: int = 10) -> bool:
    words = sentence.split()
    if len(words) < min_words or len(words) > 150:
        return False
    if sentence.count("%") >= 3 or _TABLE_HINTS.search(sentence):
        return False
    if sum(ch.isdigit() for ch in sentence) > 0.15 * len(sentence):
        return False
    return bool(_PROSE_HINT.search(sentence))


def extract_mentions(text: str, patterns: list[str], *, max_excerpts: int = 3, context: int = 1) -> list[str]:
    """Prose sentences mentioning the company (plus the following prose sentence for context)."""
    rx = re.compile("|".join(patterns), re.I)
    sents = _sentences(text)
    out: list[str] = []
    seen: set[str] = set()
    for i, s in enumerate(sents):
        if not rx.search(s) or not _is_prose(s):
            continue  # skip table rows and holdings lists
        following = [x for x in sents[i + 1 : i + 1 + context] if _is_prose(x, min_words=4)]
        excerpt = " ".join([s, *following])
        key = _normalize(excerpt)[:200]
        if key in seen:
            continue
        seen.add(key)
        out.append(excerpt[:1200])
        if len(out) >= max_excerpts:
            break
    return out


def _efts(query: str, forms: list[str], start: date, end: date, user_agent: str, page: int = 0) -> dict[str, Any]:
    from urllib.parse import quote as urlquote

    # EFTS does not decode '+' as a space, so encode with %20 explicitly.
    qs = (
        (f"q={urlquote(chr(34) + query + chr(34))}&" if query else "")  # no query = every filing of these forms
        + f"forms={urlquote(','.join(forms))}"
        + f"&dateRange=custom&startdt={start.isoformat()}&enddt={end.isoformat()}"
    )
    if page:
        qs += f"&from={page * 100}"
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            resp = requests.get(f"{EFTS_URL}?{qs}", headers={"User-Agent": user_agent}, timeout=30)
            if resp.status_code >= 500 or resp.status_code == 429:
                raise requests.HTTPError(f"{resp.status_code} from EDGAR full-text search", response=resp)
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            last_exc = exc
            time.sleep(1.5 * (attempt + 1))
    raise last_exc  # type: ignore[misc]


def _hit_url(hit: dict[str, Any]) -> str:
    adsh, _, filename = hit["_id"].partition(":")
    src = hit["_source"]
    cik = str(int((src.get("ciks") or ["0"])[-1]))  # filer CIK; archives resolve under any associated CIK
    return SEC_ARCHIVE_URL.format(cik=cik, adsh=adsh.replace("-", ""), filename=filename)


def _clean_display_name(name: str) -> str:
    return re.sub(r"\s*\((?:CIK|[A-Z0-9, .\-]+)\s*[^)]*\)", "", name).strip()


# ---------------------------------------------------------------------------
# EDGAR: stake filers and filing mentions
# ---------------------------------------------------------------------------


def stake_filers(
    company_name: str,
    *,
    subject_cik: str | None = None,
    days: int = 400,
    root: Path | None = None,
) -> dict[str, Any]:
    """5%+ ownership reports (13D/13G) on the company, newest first.

    With subject_cik, filings where the company itself is the filer (its own 5%+ stakes in other
    companies, e.g. NVIDIA in CoreWeave) are returned separately.
    """
    user_agent, _ = load_funds(root)
    end = date.today()
    data = _efts(company_name, STAKE_FORMS, end - timedelta(days=days), end, user_agent)
    holders_of_company: dict[str, dict[str, Any]] = {}
    company_stakes: dict[str, dict[str, Any]] = {}
    target = subject_cik.zfill(10) if subject_cik else None
    for hit in data.get("hits", {}).get("hits", []):
        src = hit["_source"]
        ciks = [str(c).zfill(10) for c in src.get("ciks") or []]
        names = [_clean_display_name(n) for n in src.get("display_names") or []]
        if not ciks:
            continue
        # EDGAR lists the subject company first, then the filer(s).
        subject = {"name": names[0] if names else "", "cik": ciks[0]}
        filers = [{"name": n, "cik": c} for n, c in zip(names[1:], ciks[1:])]
        adsh = src.get("adsh") or hit["_id"].split(":")[0]
        form = src.get("form") or src.get("file_type")
        row = {
            "form": form,
            "activist_form": "13D" in str(form),
            "file_date": src.get("file_date"),
            "subject": subject,
            "filers": filers,
            "url": _hit_url(hit),
        }
        if target is None or subject["cik"] == target:
            holders_of_company.setdefault(adsh, row)
        elif target in ciks[1:]:
            company_stakes.setdefault(adsh, row)
    newest = lambda rows: sorted(rows.values(), key=lambda r: r["file_date"] or "", reverse=True)  # noqa: E731
    return {
        "company": company_name,
        "days": days,
        "total_hits": data.get("hits", {}).get("total", {}).get("value"),
        "filings": newest(holders_of_company),
        "company_stakes_in_others": newest(company_stakes),
        "note": "13G = passive 5%+ holder; 13D = 5%+ holder that may seek to influence the company (activist).",
    }


def filing_mentions(
    company_name: str,
    *,
    patterns: list[str] | None = None,
    days: int = 365,
    forms: list[str] | None = None,
    max_docs: int = 8,
    per_doc: int = 3,
    root: Path | None = None,
) -> dict[str, Any]:
    """Verbatim excerpts about the company from fund reports, activist filings and proxy letters."""
    user_agent, _ = load_funds(root)
    end = date.today()
    use_forms = forms or VOICE_FORMS
    use_forms = [f for f in use_forms if not f.upper().endswith("/A")]
    data = _efts(company_name, use_forms, end - timedelta(days=days), end, user_agent)
    hits = data.get("hits", {}).get("hits", [])
    by_adsh: dict[str, dict[str, Any]] = {}
    for hit in hits:
        adsh = hit["_id"].split(":")[0]
        by_adsh.setdefault(adsh, hit)  # first (most relevant) document of each filing
    ordered = sorted(by_adsh.values(), key=lambda h: h["_source"].get("file_date") or "", reverse=True)
    pats = patterns or [re.escape(company_name)]
    docs: list[dict[str, Any]] = []
    seen_excerpts: set[str] = set()
    errors: list[str] = []
    for hit in ordered:
        if len(docs) >= max_docs:
            break
        src = hit["_source"]
        url = _hit_url(hit)
        try:
            time.sleep(0.15)
            text = fetch_text(url, user_agent=user_agent)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{url}: {exc}")
            continue
        if _MECHANICAL_FUND.search(text):
            continue
        excerpts = [
            e for e in extract_mentions(text, pats, max_excerpts=per_doc)
            if _normalize(e)[:160] not in seen_excerpts
        ]
        if not excerpts:
            continue  # only holdings-table / boilerplate mentions, or repeats of an earlier filing
        seen_excerpts.update(_normalize(e)[:160] for e in excerpts)
        docs.append(
            {
                "filer": _clean_display_name((src.get("display_names") or [""])[0]),
                "filer_cik": str((src.get("ciks") or [""])[0]).zfill(10),
                "form": src.get("form") or src.get("file_type"),
                "file_date": src.get("file_date"),
                "url": url,
                "excerpts": excerpts,
            }
        )
    return {
        "company": company_name,
        "forms": use_forms,
        "days": days,
        "total_hits": data.get("hits", {}).get("total", {}).get("value"),
        "documents_scanned": min(len(ordered), max_docs + len(errors)),
        "documents": docs,
        "errors": errors,
        "note": (
            "Excerpts are verbatim text from SEC filings. Fund reports (N-CSR/N-CSRS) usually explain why a "
            "holding helped or hurt performance; 13D and proxy filings carry activists' stated intentions."
        ),
    }


# ---------------------------------------------------------------------------
# Voices store
# ---------------------------------------------------------------------------


def asset_key(asset: str) -> str:
    return asset.strip().upper()


def add_voice(
    asset: str,
    *,
    quote: str,
    speaker: str = "",
    organization: str = "",
    stance: str = "neutral",
    source_url: str = "",
    published_date: str = "",
    source_type: str = "other",
    source_title: str = "",
    role: str = "",
    cik: str = "",
    context: str = "",
    verify: bool = True,
    root: Path | None = None,
    db_file: Path | None = None,
    fetcher=None,
) -> dict[str, Any]:
    """Record a quote. With verify=True the source is fetched and the quote must appear verbatim."""
    stance = stance.lower().strip()
    if stance not in STANCES:
        raise ValueError(f"stance must be one of {sorted(STANCES)}")
    source_type = source_type.lower().strip()
    if source_type not in SOURCE_TYPES:
        raise ValueError(f"source type must be one of {sorted(SOURCE_TYPES)}")
    if not quote.strip():
        raise ValueError("quote is required")
    if published_date:
        date.fromisoformat(published_date)  # validates YYYY-MM-DD

    verified: int | None = None
    note = "not checked"
    if verify and source_url:
        try:
            user_agent, _ = load_funds(root)
            text = (fetcher or (lambda u: fetch_text(u, user_agent=user_agent)))(source_url)
            if quote_in_text(quote, text):
                verified, note = 1, "quote found verbatim in source"
            elif not (text or "").strip():
                # Bot challenges (e.g. HTTP 202 with an empty body) are not evidence the quote is wrong.
                verified, note = None, "could not verify: source returned no readable text (blocked or bot challenge); retry later"
            else:
                verified, note = 0, "quote NOT found in fetched source text: check wording or source"
        except Exception as exc:  # noqa: BLE001
            verified, note = None, f"could not fetch source to verify ({exc.__class__.__name__}: {str(exc)[:120]})"
    elif verify:
        note = "no source URL: cannot verify"

    now = datetime.now(timezone.utc).isoformat()
    conn = connect(db_file)
    try:
        with conn:
            cur = conn.execute(
                """
                INSERT INTO voices (asset, speaker, organization, cik, role, stance, quote, context,
                    source_type, source_title, source_url, published_date, verified, verify_note, added_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    asset_key(asset), speaker, organization, cik.zfill(10) if cik else "", role, stance,
                    quote.strip(), context, source_type, source_title, source_url, published_date,
                    verified, note, now,
                ),
            )
            vid = cur.lastrowid
        row = conn.execute("SELECT * FROM voices WHERE id = ?", (vid,)).fetchone()
        return dict(row)
    finally:
        conn.close()


def list_voices(
    asset: str | None = None,
    *,
    since: str | None = None,
    stance: str | None = None,
    verified_only: bool = False,
    limit: int = 100,
    db_file: Path | None = None,
) -> list[dict[str, Any]]:
    clauses, params = [], []
    if asset:
        clauses.append("asset = ?")
        params.append(asset_key(asset))
    if since:
        clauses.append("published_date >= ?")
        params.append(since)
    if stance:
        clauses.append("stance = ?")
        params.append(stance.lower())
    if verified_only:
        clauses.append("verified = 1")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    conn = connect(db_file)
    try:
        rows = conn.execute(
            f"SELECT * FROM voices {where} ORDER BY published_date DESC, id DESC LIMIT ?", (*params, limit)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def remove_voice(voice_id: int, db_file: Path | None = None) -> bool:
    conn = connect(db_file)
    try:
        with conn:
            cur = conn.execute("DELETE FROM voices WHERE id = ?", (voice_id,))
        return cur.rowcount > 0
    finally:
        conn.close()


def voices_summary(asset: str, db_file: Path | None = None) -> dict[str, Any]:
    rows = list_voices(asset, db_file=db_file, limit=500)
    by_stance: dict[str, int] = {}
    for r in rows:
        by_stance[r["stance"]] = by_stance.get(r["stance"], 0) + 1
    return {
        "count": len(rows),
        "verified": sum(1 for r in rows if r["verified"] == 1),
        "failed_verification": sum(1 for r in rows if r["verified"] == 0),
        "unchecked": sum(1 for r in rows if r["verified"] is None),
        "by_stance": by_stance,
        "voices": rows,
    }


# ---------------------------------------------------------------------------
# Targets: who to look for
# ---------------------------------------------------------------------------


def voice_targets(
    holders_result: dict[str, Any],
    *,
    ticker: str,
    company: str,
    max_targets: int = 15,
    min_book: float = 1e9,
    root: Path | None = None,
    db_file: Path | None = None,
) -> dict[str, Any]:
    """Pick the holders whose views matter most and suggest searches for their commentary."""
    _, funds = load_funds(root)
    managers = {f.get("id"): f.get("manager", "") for f in funds}
    recorded = list_voices(ticker, db_file=db_file, limit=500)
    recorded_orgs = {_normalize(r["organization"]) for r in recorded if r["organization"]}

    picks: dict[str, dict[str, Any]] = {}

    def add(h: dict[str, Any], why: str, priority: int) -> None:
        cik = h.get("cik")
        if not cik:
            return
        if cik in picks:
            picks[cik]["reasons"].append(why)
            picks[cik]["priority"] = min(picks[cik]["priority"], priority)
            return
        picks[cik] = {
            "cik": cik,
            "filer": h.get("filer"),
            "category": h.get("category"),
            "followed": h.get("followed"),
            "manager": managers.get(h.get("followed")) or "",
            "status": h.get("status"),
            "weight_pct": h.get("weight_pct"),
            "flow_usd_est": h.get("flow_usd_est"),
            "book_usd": h.get("book_usd"),
            "reasons": [why],
            "priority": priority,
        }

    def big(h: dict[str, Any]) -> bool:
        return (h.get("book_usd") or 0) >= min_book

    def silent(h: dict[str, Any]) -> bool:
        # Index funds and market makers hold for mechanical reasons and rarely publish views on a name.
        return h.get("category") in SILENT_CATEGORIES or h.get("inferred_category") in SILENT_CATEGORIES

    for h in holders_result.get("followed_funds", []):
        if h.get("consolidated") or "other managers' 13Fs" in (h.get("via_note") or ""):
            continue  # the reporter's book is not the fund's own view
        if h.get("category") == "market_maker":
            continue
        weight = h.get("weight_pct") or 0
        notable = h.get("status") in {"NEW", "EXITED"} or weight >= 2 or abs(h.get("shares_change_pct") or 0) >= 25
        if h.get("category") == "fundamental":
            add(h, f"tracked fund, {h.get('status')} (weight {weight}%)", 1 if notable else 3)
        elif notable:
            add(h, f"tracked {h.get('category')} fund, {h.get('status')} (weight {weight}%)", 4)
    for h in [x for x in holders_result.get("conviction_holders", []) if big(x) and not silent(x)][:5]:
        add(h, f"conviction holder: {h['weight_pct']}% of its book", 2)
    for h in [x for x in holders_result.get("biggest_buyers", []) if big(x) and not silent(x)][:5]:
        add(h, f"big buyer: ~${(h.get('flow_usd_est') or 0) / 1e6:,.0f}M ({h['status']})", 2)
    for h in [x for x in holders_result.get("biggest_sellers", []) if big(x) and not silent(x)][:5]:
        add(h, f"big seller: ~${(h.get('flow_usd_est') or 0) / 1e6:,.0f}M ({h['status']})", 2)
    for h in [x for x in holders_result.get("new_positions", []) if big(x) and not silent(x)][:3]:
        add(h, f"new position: {h['weight_pct']}% of its book", 3)
    for h in [x for x in holders_result.get("exits", []) if big(x) and not silent(x)][:3]:
        add(h, f"exited (was {h.get('prev_weight_pct')}% of its book)", 3)

    targets = sorted(picks.values(), key=lambda t: (t["priority"], -(abs(t.get("flow_usd_est") or 0))))[:max_targets]
    year = date.today().year
    for t in targets:
        name = short_filer_name(t["filer"] or "")
        t["already_recorded"] = _normalize(name) in recorded_orgs
        queries = [
            f'"{name}" "{company}" letter OR memo OR commentary {year}',
            f'"{name}" {ticker} interview OR conference OR podcast',
        ]
        lead = t["manager"].split("/")[0].strip() if t["manager"] else ""
        if lead and not re.search(r"desk|committee|team", lead, re.I):
            queries.insert(0, f'"{lead}" {company} {year}')
        t["search_queries"] = queries
    return {
        "ticker": ticker,
        "company": company,
        "period": holders_result.get("period"),
        "targets": targets,
        "already_recorded_voices": len(recorded),
        "how_to_record": (
            f'ic-desk voices add {ticker} --speaker "<person>" --org "<firm>" --stance bullish|bearish|neutral|mixed '
            '--quote "<exact words>" --url <source> --date YYYY-MM-DD --type letter|interview|conference|podcast|filing|news|social|research'
        ),
    }
