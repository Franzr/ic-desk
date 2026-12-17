"""All-filers ownership engine built on the SEC's bulk Form 13F data sets.

Instead of scraping a hand-picked list of funds, this module loads every 13F
filer's holdings (roughly 8,000-10,000 institutions per quarter) into a local
DuckDB store, so any security can be analysed asset-first: who holds it, who
bought or sold it, how much of their book it is, and which unfamiliar players
are making concentrated bets.

Data handling rules (each fixes a known pitfall of raw 13F data):
- Amendments: a RESTATEMENT replaces the original report; NEW HOLDINGS
  amendments are added on top of it.
- Notices (13F-NT): the filer's holdings are reported by another manager. The
  period is marked "reported by <manager>" instead of being treated as missing
  or stale.
- Values reported in thousands instead of dollars (about 3% of filings) are
  detected against the cross-filer median price and rescaled.
- Weights are measured against the filer's long book (shares + principal, no
  options), so option notional never dilutes stock weights.
- Every comparison uses the same two calendar quarters for all filers.
- Stock splits between quarters are detected per CUSIP so holders are not shown
  as buying 10x more shares.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import time
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import duckdb
import requests

from ic_desk.config import data_dir, load_funds

DATASETS_PAGE_URL = "https://www.sec.gov/data-research/sec-markets-data/form-13f-data-sets"
SEC_BASE_URL = "https://www.sec.gov"
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
OPENFIGI_URL = "https://api.openfigi.com/v3/mapping"

# Inferred categories that mostly reflect passive, index or market-making flows
# rather than a discretionary view on a single security.
PASSIVE_CATEGORIES = {"index_or_broad", "market_maker_or_options"}

# Categories configured in funds.yaml `style`.
CONFIGURED_STYLE_CATEGORIES = {
    "quant-market-maker": "market_maker",
    "quantitative": "quant",
    "multi-manager-pod": "pod_shop",
}

_FUND_LIKE_RE = re.compile(
    r"\b(ETF|ETFS|ISHARES|SPDR|PROSHARES|DIREXION|INVESCO QQQ|SELECT SECTOR|VANGUARD|"
    r"SCHWAB STRATEGIC|WISDOMTREE|GLOBAL X|VANECK|FUND|FDS|TR UNIT|INDEX|DFA|DIMENSIONAL|"
    r"JPMORGAN EXCHANGE|FIRST TR|AMPLIFY|PIMCO|AVANTIS)\b"
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS datasets (
    name VARCHAR PRIMARY KEY, url VARCHAR, loaded_at TIMESTAMP,
    submissions BIGINT, info_rows BIGINT
);
CREATE TABLE IF NOT EXISTS raw_sub (
    acc VARCHAR, filing_date DATE, form VARCHAR, cik VARCHAR, period DATE, dataset VARCHAR
);
CREATE TABLE IF NOT EXISTS raw_cover (
    acc VARCHAR, amendment_type VARCHAR, manager_name VARCHAR, report_type VARCHAR,
    file_number VARCHAR, dataset VARCHAR
);
CREATE TABLE IF NOT EXISTS raw_other (
    acc VARCHAR, cik VARCHAR, file_number VARCHAR, name VARCHAR, dataset VARCHAR
);
CREATE TABLE IF NOT EXISTS raw_summary (
    acc VARCHAR, entry_total BIGINT, value_total DOUBLE, confidential_omitted BOOLEAN, dataset VARCHAR
);
CREATE TABLE IF NOT EXISTS raw_info (
    acc VARCHAR, issuer VARCHAR, class VARCHAR, cusip VARCHAR, figi VARCHAR,
    value DOUBLE, shares DOUBLE, sh_type VARCHAR, putcall VARCHAR, dataset VARCHAR
);
CREATE TABLE IF NOT EXISTS cusip_map (
    cusip VARCHAR PRIMARY KEY, ticker VARCHAR, name VARCHAR, security_type VARCHAR,
    tickers_json VARCHAR, fetched_at TIMESTAMP
);
"""


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


def store_path(root: Path | None = None) -> Path:
    return data_dir(root) / "ownership.duckdb"


NOT_LOADED_MESSAGE = "13F ownership data is not loaded yet. Run `ic-desk 13f sync` (about 550 MB, a few minutes)."


class OwnershipDataMissing(RuntimeError):
    """The 13F store has not been built yet."""


def connect_store(
    path: Path | None = None, *, read_only: bool = False, must_exist: bool = False
) -> duckdb.DuckDBPyConnection:
    """Open the ownership store. Queries pass must_exist=True so a missing store is reported, not created."""
    target = path or store_path()
    if (read_only or must_exist) and not target.exists():
        raise OwnershipDataMissing(f"{NOT_LOADED_MESSAGE} (looked for {target})")
    if read_only:
        return duckdb.connect(str(target), read_only=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = duckdb.connect(str(target))
    conn.execute(_SCHEMA_SQL)
    return conn


def _rows(conn: duckdb.DuckDBPyConnection, sql: str, params: Iterable[Any] | None = None) -> list[dict[str, Any]]:
    cur = conn.execute(sql, list(params or []))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _has_derived(conn: duckdb.DuckDBPyConnection) -> bool:
    return bool(
        conn.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = 'filer_period'"
        ).fetchone()[0]
    )


# ---------------------------------------------------------------------------
# Download & load
# ---------------------------------------------------------------------------


def _dataset_end(name: str) -> date | None:
    m = re.search(r"(\d{2}[a-z]{3}\d{4})-(\d{2}[a-z]{3}\d{4})_form13f", name, re.I)
    if m:
        return datetime.strptime(m.group(2).lower(), "%d%b%Y").date()
    m = re.search(r"(\d{4})q([1-4])_form13f", name, re.I)
    if m:
        year, q = int(m.group(1)), int(m.group(2))
        return date(year, q * 3, 28)
    return None


def list_available_datasets(user_agent: str, session: requests.Session | None = None) -> list[dict[str, Any]]:
    """List the SEC's published bulk 13F data sets, newest first."""
    s = session or requests.Session()
    resp = s.get(DATASETS_PAGE_URL, headers={"User-Agent": user_agent}, timeout=30)
    resp.raise_for_status()
    seen: dict[str, dict[str, Any]] = {}
    for href in re.findall(r'href="([^"]+_form13f\.zip)"', resp.text, re.I):
        name = href.rsplit("/", 1)[-1]
        end = _dataset_end(name)
        if end is None or name in seen:
            continue
        url = href if href.startswith("http") else SEC_BASE_URL + href
        seen[name] = {"name": name, "url": url, "end": end}
    return sorted(seen.values(), key=lambda d: d["end"], reverse=True)


def _tsv(path: Path) -> str:
    p = str(path).replace("'", "''")
    return (
        f"read_csv('{p}', delim='\\t', header=true, quote='', escape='', "
        "all_varchar=true, ignore_errors=true, null_padding=true)"
    )


def load_dataset_zip(conn: duckdb.DuckDBPyConnection, zip_path: Path, name: str, url: str = "") -> dict[str, Any]:
    """Load one bulk 13F zip into the raw tables (replacing any earlier load of it)."""
    with tempfile.TemporaryDirectory(dir=zip_path.parent) as tmp:
        tmp_dir = Path(tmp)
        with zipfile.ZipFile(zip_path) as zf:
            members = {Path(m).name.upper(): m for m in zf.namelist()}
            paths: dict[str, Path] = {}
            for table in ("SUBMISSION", "COVERPAGE", "SUMMARYPAGE", "OTHERMANAGER", "INFOTABLE"):
                member = members.get(f"{table}.TSV")
                if member:
                    zf.extract(member, tmp_dir)
                    paths[table] = tmp_dir / member
        if "SUBMISSION" not in paths or "INFOTABLE" not in paths or "COVERPAGE" not in paths:
            raise ValueError(f"{name}: missing SUBMISSION/COVERPAGE/INFOTABLE")

        conn.execute("BEGIN TRANSACTION")
        try:
            for t in ("raw_sub", "raw_cover", "raw_summary", "raw_other", "raw_info"):
                conn.execute(f"DELETE FROM {t} WHERE dataset = ?", [name])
            conn.execute(
                f"""
                INSERT INTO raw_sub
                SELECT trim(ACCESSION_NUMBER), try_strptime(FILING_DATE, '%d-%b-%Y')::DATE,
                       upper(trim(SUBMISSIONTYPE)), lpad(trim(CIK), 10, '0'),
                       try_strptime(PERIODOFREPORT, '%d-%b-%Y')::DATE, ?
                FROM {_tsv(paths['SUBMISSION'])}
                """,
                [name],
            )
            conn.execute(
                f"""
                INSERT INTO raw_cover
                SELECT trim(ACCESSION_NUMBER), upper(trim(AMENDMENTTYPE)), trim(FILINGMANAGER_NAME),
                       upper(trim(REPORTTYPE)), trim(FORM13FFILENUMBER), ?
                FROM {_tsv(paths['COVERPAGE'])}
                """,
                [name],
            )
            if "SUMMARYPAGE" in paths:
                conn.execute(
                    f"""
                    INSERT INTO raw_summary
                    SELECT trim(ACCESSION_NUMBER), try_cast(TABLEENTRYTOTAL AS BIGINT),
                           try_cast(TABLEVALUETOTAL AS DOUBLE), upper(trim(ISCONFIDENTIALOMITTED)) IN ('Y', 'TRUE'), ?
                    FROM {_tsv(paths['SUMMARYPAGE'])}
                    """,
                    [name],
                )
            if "OTHERMANAGER" in paths:
                conn.execute(
                    f"""
                    INSERT INTO raw_other
                    SELECT trim(ACCESSION_NUMBER),
                           CASE WHEN trim(CIK) = '' THEN NULL ELSE lpad(trim(CIK), 10, '0') END,
                           trim(FORM13FFILENUMBER), trim(NAME), ?
                    FROM {_tsv(paths['OTHERMANAGER'])}
                    """,
                    [name],
                )
            conn.execute(
                f"""
                INSERT INTO raw_info
                SELECT trim(ACCESSION_NUMBER), trim(NAMEOFISSUER), trim(TITLEOFCLASS),
                       upper(trim(CUSIP)), nullif(trim(FIGI), ''),
                       try_cast(replace(VALUE, ',', '') AS DOUBLE),
                       try_cast(replace(SSHPRNAMT, ',', '') AS DOUBLE),
                       upper(trim(SSHPRNAMTTYPE)), coalesce(upper(trim(PUTCALL)), ''), ?
                FROM {_tsv(paths['INFOTABLE'])}
                WHERE CUSIP IS NOT NULL AND trim(CUSIP) <> ''
                """,
                [name],
            )
            subs = conn.execute("SELECT count(*) FROM raw_sub WHERE dataset = ?", [name]).fetchone()[0]
            infos = conn.execute("SELECT count(*) FROM raw_info WHERE dataset = ?", [name]).fetchone()[0]
            conn.execute("DELETE FROM datasets WHERE name = ?", [name])
            conn.execute(
                "INSERT INTO datasets VALUES (?, ?, ?, ?, ?)",
                [name, url, datetime.now(timezone.utc).replace(tzinfo=None), subs, infos],
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {"dataset": name, "submissions": subs, "info_rows": infos}


def _download(url: str, dest: Path, user_agent: str, session: requests.Session) -> None:
    part = dest.with_suffix(dest.suffix + ".part")
    with session.get(url, headers={"User-Agent": user_agent}, stream=True, timeout=120) as resp:
        resp.raise_for_status()
        with part.open("wb") as fh:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                fh.write(chunk)
    part.replace(dest)


def sync_bulk(
    windows: int = 5,
    *,
    force: bool = False,
    keep_raw: bool = False,
    root: Path | None = None,
    store: Path | None = None,
) -> dict[str, Any]:
    """Download the newest N bulk 13F data sets (3-month filing windows) and rebuild the store.

    Five windows give four fully comparable quarters plus late filings and amendments.
    """
    user_agent, _ = load_funds(root)
    session = requests.Session()
    raw_dir = data_dir(root) / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    available = list_available_datasets(user_agent, session)[:windows]
    conn = connect_store(store or store_path(root))
    summary: dict[str, Any] = {"loaded": [], "skipped_cached": [], "errors": []}
    try:
        loaded = {r[0] for r in conn.execute("SELECT name FROM datasets").fetchall()}
        for ds in available:
            if ds["name"] in loaded and not force:
                summary["skipped_cached"].append(ds["name"])
                continue
            dest = raw_dir / ds["name"]
            try:
                if not dest.exists():
                    _download(ds["url"], dest, user_agent, session)
                    time.sleep(0.2)
                summary["loaded"].append(load_dataset_zip(conn, dest, ds["name"], ds["url"]))
                if not keep_raw:
                    dest.unlink(missing_ok=True)
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append(f"{ds['name']}: {exc}")
        if summary["loaded"] or force or not _has_derived(conn):
            summary["derived"] = rebuild_derived(conn)
        summary["status"] = store_status(conn)
    finally:
        conn.close()
    return summary


# ---------------------------------------------------------------------------
# Derived tables
# ---------------------------------------------------------------------------

_DERIVED_SQL = [
    # One row per accession (guard against the same accession in two windows).
    """
    CREATE OR REPLACE TABLE filings AS
    SELECT s.acc, s.cik, s.period, s.filing_date, s.form,
           c.amendment_type, c.report_type, c.manager_name, c.file_number
    FROM raw_sub s
    LEFT JOIN raw_cover c ON c.acc = s.acc AND c.dataset = s.dataset
    WHERE s.period IS NOT NULL
    QUALIFY row_number() OVER (PARTITION BY s.acc ORDER BY s.dataset DESC) = 1
    """,
    # Main periods: the quarters the loaded windows actually cover (drops stray old amendments).
    """
    CREATE OR REPLACE TABLE main_periods AS
    WITH c AS (
        SELECT period, count(DISTINCT cik) AS filers FROM filings
        WHERE form LIKE '13F-HR%' GROUP BY period
    )
    SELECT period, filers FROM c WHERE filers >= 0.2 * (SELECT max(filers) FROM c)
    """,
    # Which accessions make up each filer's holdings for a period.
    """
    CREATE OR REPLACE TABLE effective AS
    WITH f AS (SELECT * FROM filings WHERE period IN (SELECT period FROM main_periods)),
    base AS (
        SELECT cik, period, acc, filing_date FROM f
        WHERE form = '13F-HR' AND coalesce(report_type, '') <> '13F NOTICE'
        QUALIFY row_number() OVER (PARTITION BY cik, period ORDER BY filing_date DESC, acc DESC) = 1
    ),
    rest AS (
        SELECT cik, period, acc, filing_date FROM f
        WHERE form = '13F-HR/A' AND coalesce(amendment_type, '') = 'RESTATEMENT'
          AND coalesce(report_type, '') <> '13F NOTICE'
        QUALIFY row_number() OVER (PARTITION BY cik, period ORDER BY filing_date DESC, acc DESC) = 1
    ),
    anchor AS (
        SELECT coalesce(b.cik, r.cik) AS cik, coalesce(b.period, r.period) AS period,
               (r.acc IS NOT NULL AND (b.acc IS NULL OR r.filing_date >= b.filing_date)) AS use_r,
               b.acc AS b_acc, b.filing_date AS b_date, r.acc AS r_acc, r.filing_date AS r_date
        FROM base b FULL OUTER JOIN rest r ON b.cik = r.cik AND b.period = r.period
    ),
    a AS (
        SELECT cik, period,
               CASE WHEN use_r THEN r_acc ELSE b_acc END AS acc,
               CASE WHEN use_r THEN r_date ELSE b_date END AS filing_date,
               CASE WHEN use_r THEN 'restatement' ELSE 'original' END AS basis
        FROM anchor
    )
    SELECT cik, period, acc, filing_date, basis, 'anchor' AS role FROM a
    UNION ALL
    SELECT f.cik, f.period, f.acc, f.filing_date, a.basis, 'new_holdings_amendment' AS role
    FROM f JOIN a ON f.cik = a.cik AND f.period = a.period
    WHERE f.form = '13F-HR/A' AND coalesce(f.amendment_type, '') = 'NEW HOLDINGS'
      AND f.filing_date >= a.filing_date AND f.acc <> a.acc
    """,
    # Consensus period-end price per security (median implied price across filers).
    """
    CREATE OR REPLACE TABLE prices AS
    SELECT e.period, i.cusip, median(i.value / i.shares) AS price, count(*) AS n
    FROM effective e JOIN raw_info i ON i.acc = e.acc
    WHERE i.putcall = '' AND i.sh_type = 'SH' AND i.shares > 0 AND i.value > 0
    GROUP BY e.period, i.cusip
    HAVING count(*) >= 3
    """,
    # Detect filings that report values in thousands instead of dollars.
    """
    CREATE OR REPLACE TABLE acc_quality AS
    SELECT e.acc, median((i.value / i.shares) / p.price) AS price_ratio, count(*) AS n_priced,
           CASE WHEN median((i.value / i.shares) / p.price) BETWEEN 0.0002 AND 0.005 THEN 1000.0
                WHEN median((i.value / i.shares) / p.price) BETWEEN 200 AND 5000 THEN 0.001
                ELSE 1.0 END AS value_scale
    FROM effective e
    JOIN raw_info i ON i.acc = e.acc
    JOIN prices p ON p.period = e.period AND p.cusip = i.cusip
    WHERE i.putcall = '' AND i.sh_type = 'SH' AND i.shares > 0 AND i.value > 0
    GROUP BY e.acc
    """,
    """
    CREATE OR REPLACE TABLE holdings AS
    WITH rows AS (
        -- A principal-amount (PRN) row on a CUSIP that trades as shares is a misreported share position.
        SELECT e.cik, e.period, i.cusip, i.putcall,
               CASE WHEN i.sh_type = 'PRN' AND p.price IS NOT NULL THEN 'SH' ELSE i.sh_type END AS sh_type,
               i.sh_type = 'PRN' AND p.price IS NOT NULL AS prn_as_shares,
               i.issuer, i.class,
               coalesce(i.shares, 0) AS shares_reported,
               -- Filing-level unit fix, applied per row: a row whose own value already matches the
               -- market price is left alone (some filers mix dollar rows into a "thousands" filing).
               coalesce(i.value, 0) * CASE
                   WHEN coalesce(q.value_scale, 1.0) <> 1.0 AND i.putcall = '' AND i.shares > 0 AND p.price > 0
                        AND (i.value / i.shares) / p.price BETWEEN 0.5 AND 2.0 THEN 1.0
                   ELSE coalesce(q.value_scale, 1.0)
               END AS value,
               p.price
        FROM effective e
        JOIN raw_info i ON i.acc = e.acc
        LEFT JOIN acc_quality q ON q.acc = e.acc
        LEFT JOIN prices p ON p.period = e.period AND p.cusip = i.cusip
    ),
    repaired AS (
        -- A share count that disagrees with the reported value by more than 2x (wrong units,
        -- ordinary shares instead of ADSs, typos) is re-derived from value / consensus price.
        SELECT *,
               (putcall = '' AND sh_type = 'SH' AND price > 0 AND value > 0 AND shares_reported > 0
                AND (prn_as_shares OR (value / shares_reported) / price < 0.5 OR (value / shares_reported) / price > 2.0))
                   AS shares_repaired
        FROM rows
    ),
    h AS (
        SELECT cik, period, cusip, putcall, sh_type,
               max(issuer) AS issuer, max(class) AS class,
               sum(CASE WHEN shares_repaired THEN value / price ELSE shares_reported END) AS shares,
               sum(value) AS value,
               bool_or(shares_repaired) AS shares_repaired
        FROM repaired
        GROUP BY cik, period, cusip, putcall, sh_type
    ),
    books AS (
        SELECT cik, period, sum(value) AS book_long FROM h WHERE putcall = '' GROUP BY cik, period
    )
    SELECT h.*,
           CASE WHEN b.book_long > 0 THEN 100.0 * h.value / b.book_long ELSE 0 END AS weight_pct,
           CASE WHEN h.putcall = '' THEN
               row_number() OVER (PARTITION BY h.cik, h.period, h.putcall = '' ORDER BY h.value DESC)
           END AS rank_in_book
    FROM h LEFT JOIN books b ON b.cik = h.cik AND b.period = h.period
    """,
    # Securities directory for name search and resolver candidates.
    """
    CREATE OR REPLACE TABLE securities AS
    SELECT period, cusip, mode(issuer) AS issuer, mode(class) AS class,
           count(DISTINCT cik) AS n_holders, sum(value) AS total_value, sum(shares) AS total_shares
    FROM holdings WHERE putcall = '' GROUP BY period, cusip
    """,
    # Split detection between consecutive main periods.
    """
    CREATE OR REPLACE TABLE splits AS
    WITH mp AS (SELECT period, lag(period) OVER (ORDER BY period) AS prev FROM main_periods),
    pairs AS (
        SELECT mp.period, a.cusip, median(a.shares / b.shares) AS share_ratio, count(*) AS n
        FROM mp
        JOIN holdings a ON a.period = mp.period AND a.putcall = '' AND a.sh_type = 'SH' AND a.shares > 0
        JOIN holdings b ON b.period = mp.prev AND b.cik = a.cik AND b.cusip = a.cusip
             AND b.putcall = '' AND b.sh_type = 'SH' AND b.shares > 0
        GROUP BY mp.period, a.cusip HAVING count(*) >= 5
    )
    SELECT pairs.period, pairs.cusip, pairs.share_ratio, pc.price / pp.price AS price_ratio,
           CASE WHEN pairs.share_ratio >= 1 THEN round(pairs.share_ratio)
                ELSE 1.0 / round(1.0 / pairs.share_ratio) END AS factor
    FROM pairs
    JOIN mp ON mp.period = pairs.period
    JOIN prices pc ON pc.period = pairs.period AND pc.cusip = pairs.cusip
    JOIN prices pp ON pp.period = mp.prev AND pp.cusip = pairs.cusip
    WHERE (pairs.share_ratio >= 1.8 OR pairs.share_ratio <= 0.55)
      AND abs(pairs.share_ratio * (pc.price / pp.price) - 1) < 0.35
    """,
    # Notices: filers whose holdings are reported by another manager.
    """
    CREATE OR REPLACE TABLE notices AS
    WITH fnum AS (
        SELECT file_number, arg_max(cik, filing_date) AS cik FROM filings
        WHERE file_number IS NOT NULL AND file_number <> '' GROUP BY file_number
    ),
    n AS (
        SELECT f.cik, f.period, f.acc, f.filing_date, f.manager_name FROM filings f
        WHERE (f.form LIKE '13F-NT%' OR f.report_type = '13F NOTICE')
          AND f.period IN (SELECT period FROM main_periods)
          AND NOT EXISTS (SELECT 1 FROM effective e WHERE e.cik = f.cik AND e.period = f.period)
        QUALIFY row_number() OVER (PARTITION BY f.cik, f.period ORDER BY f.filing_date DESC) = 1
    )
    SELECT n.cik, n.period, n.acc, n.filing_date, n.manager_name,
           list(DISTINCT o.name) FILTER (WHERE o.name IS NOT NULL) AS reported_by_names,
           list(DISTINCT coalesce(o.cik, fnum.cik)) FILTER (WHERE coalesce(o.cik, fnum.cik) IS NOT NULL) AS reported_by_ciks
    FROM n
    LEFT JOIN raw_other o ON o.acc = n.acc
    LEFT JOIN fnum ON fnum.file_number = o.file_number
    GROUP BY n.cik, n.period, n.acc, n.filing_date, n.manager_name
    """,
    # Latest known name per filer.
    """
    CREATE OR REPLACE TABLE filers AS
    SELECT cik, arg_max(manager_name, filing_date) AS name, max(filing_date) AS last_filing_date
    FROM filings WHERE manager_name IS NOT NULL GROUP BY cik
    """,
    # Per filer per period footprint + turnover + inferred category.
    """
    CREATE OR REPLACE TABLE filer_period AS
    WITH mp AS (SELECT period, lag(period) OVER (ORDER BY period) AS prev FROM main_periods),
    longs AS (SELECT * FROM holdings WHERE putcall = ''),
    agg AS (
        SELECT cik, period,
               sum(value) AS book_long,
               count(DISTINCT cusip) AS n_positions,
               sum(value) FILTER (WHERE rank_in_book <= 10) AS top10_value
        FROM longs GROUP BY cik, period
    ),
    opt AS (
        SELECT cik, period, sum(value) FILTER (WHERE putcall = 'PUT') AS put_notional,
               sum(value) FILTER (WHERE putcall = 'CALL') AS call_notional
        FROM holdings WHERE putcall <> '' GROUP BY cik, period
    ),
    trades AS (
        SELECT coalesce(a.cik, b.cik) AS cik, mp.period,
               sum(abs(coalesce(a.shares, 0) - coalesce(b.shares, 0))
                   * coalesce(pa.price, pb.price, 0)) AS traded_value
        FROM mp
        JOIN longs a ON a.period = mp.period
        FULL OUTER JOIN longs b ON b.period = mp.prev AND b.cik = a.cik AND b.cusip = a.cusip
        LEFT JOIN prices pa ON pa.period = mp.period AND pa.cusip = coalesce(a.cusip, b.cusip)
        LEFT JOIN prices pb ON pb.period = mp.prev AND pb.cusip = coalesce(a.cusip, b.cusip)
        WHERE mp.prev IS NOT NULL
        GROUP BY coalesce(a.cik, b.cik), mp.period
    ),
    anchors AS (
        SELECT e.cik, e.period, e.filing_date, e.basis, f.manager_name,
               coalesce(q.value_scale, 1.0) AS value_scale,
               sm.entry_total AS declared_entries,
               sm.value_total * coalesce(q.value_scale, 1.0) AS declared_value,
               coalesce(sm.confidential_omitted, false) AS confidential_omitted,
               (SELECT count(*) FROM raw_info i WHERE i.acc = e.acc AND i.cusip <> '000000000') AS parsed_entries
        FROM effective e JOIN filings f ON f.acc = e.acc
        LEFT JOIN acc_quality q ON q.acc = e.acc
        LEFT JOIN raw_summary sm ON sm.acc = e.acc
        WHERE e.role = 'anchor'
    ),
    prevbook AS (
        SELECT agg.cik, mp.period, agg.book_long AS prev_book
        FROM mp JOIN agg ON agg.period = mp.prev
    ),
    base AS (
        SELECT an.cik, an.period, an.manager_name, an.filing_date, an.basis,
               an.value_scale <> 1.0 AS value_rescaled,
               an.declared_entries, an.declared_value, an.confidential_omitted, an.parsed_entries,
               (coalesce(an.declared_entries, 0) >= 10
                AND an.parsed_entries < 0.5 * an.declared_entries) AS holdings_incomplete,
               coalesce(agg.book_long, 0) AS book_long,
               coalesce(agg.n_positions, 0) AS n_positions,
               CASE WHEN agg.book_long > 0 THEN agg.top10_value / agg.book_long ELSE NULL END AS top10_share,
               coalesce(opt.put_notional, 0) AS put_notional,
               coalesce(opt.call_notional, 0) AS call_notional,
               CASE WHEN pb.prev_book > 0 AND agg.book_long > 0
                    THEN 0.5 * t.traded_value / ((agg.book_long + pb.prev_book) / 2.0) END AS turnover
        FROM anchors an
        LEFT JOIN agg ON agg.cik = an.cik AND agg.period = an.period
        LEFT JOIN opt ON opt.cik = an.cik AND opt.period = an.period
        LEFT JOIN prevbook pb ON pb.cik = an.cik AND pb.period = an.period
        LEFT JOIN trades t ON t.cik = an.cik AND t.period = an.period
    )
    SELECT *,
        CASE
            WHEN holdings_incomplete THEN 'holdings_withheld'
            WHEN n_positions >= 300
                 AND (put_notional + call_notional) / nullif(book_long + put_notional + call_notional, 0) >= 0.35
                THEN 'market_maker_or_options'
            WHEN n_positions >= 1500 AND coalesce(turnover, 0) >= 0.30 THEN 'quant_or_high_turnover'
            WHEN n_positions >= 1500 THEN 'index_or_broad'
            WHEN n_positions >= 300 AND coalesce(top10_share, 0) < 0.35 THEN 'diversified'
            WHEN coalesce(top10_share, 0) >= 0.5 OR n_positions <= 50 THEN 'concentrated'
            ELSE 'active'
        END AS category
    FROM base
    """,
]


def rebuild_derived(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    """Rebuild all derived tables from the raw tables."""
    started = time.time()
    for sql in _DERIVED_SQL:
        conn.execute(sql)
    return {
        "seconds": round(time.time() - started, 1),
        "holdings_rows": conn.execute("SELECT count(*) FROM holdings").fetchone()[0],
        "rescaled_filings": conn.execute(
            "SELECT count(*) FROM acc_quality WHERE value_scale <> 1.0"
        ).fetchone()[0],
        "detected_splits": conn.execute("SELECT count(*) FROM splits").fetchone()[0],
    }


def store_status(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    datasets = _rows(conn, "SELECT name, loaded_at, submissions, info_rows FROM datasets ORDER BY name")
    if not _has_derived(conn):
        return {"datasets": datasets, "periods": []}
    periods = _rows(
        conn,
        """
        SELECT m.period, m.filers AS filers_with_holdings,
               (SELECT count(*) FROM notices n WHERE n.period = m.period) AS notice_only_filers
        FROM main_periods m ORDER BY m.period DESC
        """,
    )
    p, q = comparison_periods(conn)
    return {"datasets": datasets, "periods": periods, "latest_complete_period": p, "compared_with": q}


# ---------------------------------------------------------------------------
# Periods
# ---------------------------------------------------------------------------


def comparison_periods(conn: duckdb.DuckDBPyConnection, period: date | str | None = None) -> tuple[date | None, date | None]:
    """Return (latest complete period, previous period) shared by every comparison."""
    if not _has_derived(conn):
        raise OwnershipDataMissing(NOT_LOADED_MESSAGE)
    rows = conn.execute("SELECT period, filers FROM main_periods ORDER BY period DESC").fetchall()
    if not rows:
        return None, None
    periods = [r[0] for r in rows]
    if period:
        target = period if isinstance(period, date) else date.fromisoformat(str(period))
        if target not in periods:
            raise ValueError(f"Period {target} not loaded. Available: {[str(p) for p in periods]}")
        idx = periods.index(target)
    else:
        peak = max(r[1] for r in rows)
        idx = next(i for i, r in enumerate(rows) if r[1] >= 0.7 * peak)
    prev = periods[idx + 1] if idx + 1 < len(periods) else None
    return periods[idx], prev


# ---------------------------------------------------------------------------
# Security resolution
# ---------------------------------------------------------------------------

_CUSIP_RE = re.compile(r"^[0-9A-Z]{8}[0-9]$")
_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9]{0,5}([.\-/][A-Z0-9]{1,2})?$")
_NAME_STOPWORDS = {
    "INC", "INCORPORATED", "CORP", "CORPORATION", "CO", "COMPANY", "LTD", "LIMITED", "PLC",
    "SA", "NV", "AG", "SE", "THE", "COM", "CL", "CLASS", "NEW", "ADR", "ADS", "SPONSORED",
    "SPON", "HOLDINGS", "HLDGS", "HOLDING", "GROUP", "GRP", "LP", "LLC", "TRUST", "OF", "AND",
}
_ABBREV = {
    "MANUFACTURING": "MFG", "TECHNOLOGIES": "TECH", "TECHNOLOGY": "TECH", "INTERNATIONAL": "INTL",
    "SEMICONDUCTOR": "SEMICONDUCTOR", "PHARMACEUTICALS": "PHARMA", "COMMUNICATIONS": "COMMUN",
    "INDUSTRIES": "INDS", "FINANCIAL": "FINL", "SYSTEMS": "SYS", "SERVICES": "SVCS",
    "AMERICA": "AMER", "AMERICAN": "AMERN", "RESOURCES": "RES", "ENTERPRISES": "ENTERPRISES",
}


def _name_tokens(name: str) -> list[str]:
    cleaned = re.sub(r"[^A-Z0-9 ]", " ", (name or "").upper().replace("&", " "))
    return [t for t in cleaned.split() if t and t not in _NAME_STOPWORDS]


def _token_match(a: str, b: str) -> bool:
    if a == b:
        return True
    if _ABBREV.get(a) == b or _ABBREV.get(b) == a:
        return True
    shorter, longer = sorted((a, b), key=len)
    return len(shorter) >= 3 and longer.startswith(shorter)


def _name_score(target: str, candidate: str) -> float:
    t, c = _name_tokens(target), _name_tokens(candidate)
    if not t or not c:
        return 0.0
    hits = sum(1 for tok in t if any(_token_match(tok, ct) for ct in c))
    first_bonus = 0.25 if _token_match(t[0], c[0]) else 0.0
    return hits / len(t) + first_bonus


def _sec_tickers(root: Path | None = None, max_age_days: int = 7) -> dict[str, dict[str, Any]]:
    """SEC ticker -> {cik, title}, cached on disk."""
    cache = data_dir(root) / "cache" / "company_tickers.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    fresh = cache.exists() and (time.time() - cache.stat().st_mtime) < max_age_days * 86400
    if not fresh:
        user_agent, _ = load_funds(root)
        try:
            resp = requests.get(SEC_TICKERS_URL, headers={"User-Agent": user_agent}, timeout=30)
            resp.raise_for_status()
            cache.write_text(resp.text, encoding="utf-8")
        except Exception:
            if not cache.exists():
                raise
    data = json.loads(cache.read_text(encoding="utf-8"))
    return {
        str(e.get("ticker", "")).upper(): {"cik": f"{int(e['cik_str']):010d}", "title": str(e.get("title", ""))}
        for e in data.values()
    }


def _norm_ticker(t: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (t or "").upper())


def _openfigi_lookup(conn: duckdb.DuckDBPyConnection, cusips: list[str]) -> dict[str, list[str]]:
    """CUSIP -> list of tickers via OpenFIGI (no API key needed), cached in the store."""
    out: dict[str, list[str]] = {}
    cached = _rows(
        conn,
        "SELECT cusip, tickers_json FROM cusip_map WHERE cusip IN (SELECT unnest(?::VARCHAR[]))",
        [cusips],
    )
    for r in cached:
        out[r["cusip"]] = json.loads(r["tickers_json"] or "[]")
    todo = [c for c in cusips if c not in out]
    for i in range(0, len(todo), 10):
        batch = todo[i : i + 10]
        results = _figi_post([{"idType": "ID_CUSIP", "idValue": c} for c in batch])
        for cusip, result in zip(batch, results):
            data = result.get("data") or []
            us = [d for d in data if str(d.get("exchCode", "")).startswith("U")] or data
            tickers = sorted({str(d.get("ticker", "")) for d in us if d.get("ticker")})
            first = us[0] if us else {}
            out[cusip] = tickers
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO cusip_map VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        cusip,
                        tickers[0] if tickers else None,
                        first.get("name"),
                        first.get("securityType"),
                        json.dumps(tickers),
                        datetime.now(timezone.utc).replace(tzinfo=None),
                    ],
                )
            except duckdb.Error:
                pass  # read-only connection: skip caching
    return out


_LAST_FIGI_CALL = [0.0]


def _figi_post(payload: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """POST to OpenFIGI, spaced >= 2.6 s apart (unauthenticated limit: 25 requests/minute), retrying once on 429."""
    for attempt in range(2):
        wait = 2.6 - (time.time() - _LAST_FIGI_CALL[0])
        if wait > 0:
            time.sleep(wait)
        resp = requests.post(OPENFIGI_URL, json=payload, timeout=20)
        _LAST_FIGI_CALL[0] = time.time()
        if resp.status_code == 429 and attempt == 0:
            time.sleep(10)
            continue
        resp.raise_for_status()
        return resp.json()
    return []


def _openfigi_ticker_name(ticker: str) -> str | None:
    """Security name for a US ticker via OpenFIGI (e.g. GDX -> 'VANECK GOLD MINERS ETF')."""
    result = _figi_post([{"idType": "TICKER", "idValue": ticker, "exchCode": "US"}])
    data = (result or [{}])[0].get("data") or []
    return data[0].get("name") if data else None


def resolve_security(
    conn: duckdb.DuckDBPyConnection,
    query: str,
    period: date,
    *,
    root: Path | None = None,
    use_openfigi: bool = True,
) -> dict[str, Any]:
    """Resolve a ticker, CUSIP or issuer name to the CUSIP(s) used in 13F filings."""
    q = query.strip().upper()

    def _candidates(where: str, params: list[Any], limit: int = 40) -> list[dict[str, Any]]:
        return _rows(
            conn,
            f"""
            SELECT cusip, issuer, class, n_holders, total_value FROM securities
            WHERE period = ? AND {where}
            ORDER BY n_holders DESC LIMIT {int(limit)}
            """,
            [period, *params],
        )

    if _CUSIP_RE.match(q):
        rows = _candidates("cusip = ?", [q], 1)
        return {
            "query": query,
            "method": "cusip",
            "cusips": [q],
            "issuer": rows[0]["issuer"] if rows else None,
            "class": rows[0]["class"] if rows else None,
            "confirmed": bool(rows),
            "alternatives": [],
        }

    tickers: dict[str, dict[str, Any]] = {}
    if _TICKER_RE.match(q):
        try:
            tickers = _sec_tickers(root)
        except Exception:  # noqa: BLE001
            tickers = {}
    sec_hit = tickers.get(q) or tickers.get(q.replace(".", "-"))
    if not sec_hit and _TICKER_RE.match(q) and use_openfigi:
        # Many ETFs are missing from SEC's ticker list (they file under a trust); use OpenFIGI's name instead.
        try:
            figi_name = _openfigi_ticker_name(q)
        except Exception:  # noqa: BLE001
            figi_name = None
        if figi_name:
            sec_hit = {"title": figi_name, "cik": None}

    if sec_hit:
        title = sec_hit["title"]
        toks = _name_tokens(title)
        first = toks[0] if toks else q
        cands = _candidates("upper(issuer) LIKE ?", [f"%{first[:12]}%"], 60)
        for c in cands:
            c["name_score"] = round(_name_score(title, f"{c['issuer']} {c['class'] or ''}"), 3)
        cands = [c for c in cands if c["name_score"] >= 0.5]
        cands.sort(key=lambda c: (-c["name_score"], -c["n_holders"]))
        confirmed: list[dict[str, Any]] = []
        figi_error = None
        if use_openfigi and cands:
            try:
                figi = _openfigi_lookup(conn, [c["cusip"] for c in cands[:20]])
                want = _norm_ticker(q)
                confirmed = [c for c in cands[:20] if want in {_norm_ticker(t) for t in figi.get(c["cusip"], [])}]
            except Exception as exc:  # noqa: BLE001
                figi_error = str(exc)
        if not confirmed and use_openfigi:
            # The SEC title can be a trust/registrant name ("VANECK ETF TRUST"); retry with the security's own name.
            try:
                figi_name = _openfigi_ticker_name(q)
                ftoks = _name_tokens(figi_name or "")
                if ftoks:
                    alt = _candidates("upper(issuer) LIKE ?", [f"%{ftoks[0][:12]}%"], 80)
                    for c in alt:
                        c["name_score"] = round(_name_score(figi_name, f"{c['issuer']} {c['class'] or ''}"), 3)
                    alt = sorted([c for c in alt if c["name_score"] >= 0.5], key=lambda c: (-c["name_score"], -c["n_holders"]))
                    if alt:
                        figi = _openfigi_lookup(conn, [c["cusip"] for c in alt[:20]])
                        want = _norm_ticker(q)
                        confirmed = [c for c in alt[:20] if want in {_norm_ticker(t) for t in figi.get(c["cusip"], [])}]
                        if confirmed:
                            cands = alt
                            title = figi_name
            except Exception as exc:  # noqa: BLE001
                figi_error = figi_error or str(exc)
        if confirmed:
            chosen = confirmed
            method = "ticker+openfigi"
        elif cands and cands[0]["name_score"] >= 1.0:
            chosen = cands[:1]  # every name token matched: safe enough without OpenFIGI
            method = "ticker+name_match_unconfirmed"
        else:
            chosen = []  # a loose name match picks the wrong security (e.g. a fund family's other ETF)
            method = "ticker_unresolved"
        chosen_set = {c["cusip"] for c in chosen}
        return {
            "query": query,
            "method": method,
            "hint": None if chosen else "Could not confirm the CUSIP for this ticker; pass the CUSIP directly (see alternatives).",
            "sec_title": title,
            "sec_cik": sec_hit["cik"],
            "cusips": sorted(chosen_set),
            "issuer": chosen[0]["issuer"] if chosen else None,
            "class": chosen[0]["class"] if chosen else None,
            "confirmed": bool(confirmed),
            "openfigi_error": figi_error,
            "alternatives": [
                {k: c[k] for k in ("cusip", "issuer", "class", "n_holders")}
                for c in cands[:8]
                if c["cusip"] not in chosen_set
            ],
        }

    # Free-text issuer name.
    cands = _candidates("upper(issuer) LIKE ?", [f"%{q}%"], 20)
    return {
        "query": query,
        "method": "name_match",
        "cusips": [cands[0]["cusip"]] if cands else [],
        "issuer": cands[0]["issuer"] if cands else None,
        "class": cands[0]["class"] if cands else None,
        "confirmed": False,
        "alternatives": [
            {k: c[k] for k in ("cusip", "issuer", "class", "n_holders")} for c in cands[1:8]
        ],
    }


# ---------------------------------------------------------------------------
# Followed funds (config/funds.yaml)
# ---------------------------------------------------------------------------


def followed_universe(
    conn: duckdb.DuckDBPyConnection, period: date | None, root: Path | None = None
) -> dict[str, dict[str, Any]]:
    """Map CIK -> followed-fund metadata, redirecting 13F-NT filers to the manager that reports for them."""
    _, funds = load_funds(root)
    out: dict[str, dict[str, Any]] = {}
    for f in funds:
        cik = str(f.get("cik", "")).strip().zfill(10)
        style = str(f.get("style", "")).lower()
        out[cik] = {
            "fund_id": f.get("id"),
            "fund_name": f.get("name"),
            "style": style,
            "configured_category": CONFIGURED_STYLE_CATEGORIES.get(style, "fundamental"),
            "via": None,
        }
    if period is None or not out:
        return out
    notices = _rows(
        conn,
        """
        SELECT n.cik, n.reported_by_names, n.reported_by_ciks FROM notices n
        WHERE n.period = ? AND n.cik IN (SELECT unnest(?::VARCHAR[]))
        """,
        [period, list(out)],
    )
    for n in notices:
        meta = out[n["cik"]]
        meta["notice_only"] = True
        reporters = []
        for rcik in n["reported_by_ciks"] or []:
            if rcik in out:
                continue
            filed = conn.execute(
                "SELECT book_long FROM filer_period WHERE cik = ? AND period = ?", [rcik, period]
            ).fetchone()
            if filed:
                reporters.append(rcik)
        # One reporter = a straight replacement (e.g. Pershing Square L.P. -> Pershing Square Inc.).
        # Several reporters = holdings split across other managers' books (e.g. Oaktree inside Brookfield,
        # Russell and Hartree): shown in lookups, excluded from cross-fund counts.
        consolidated = len(reporters) > 1
        for rcik in reporters:
            rname = conn.execute("SELECT name FROM filers WHERE cik = ?", [rcik]).fetchone()
            out[rcik] = {
                **meta,
                "via": rname[0] if rname else rcik,
                "consolidated": consolidated,
                "via_note": (
                    f"{meta['fund_name']} filed a 13F notice for {period}; its holdings are reported inside "
                    + (
                        f"{len(reporters)} other managers' 13Fs, mixed with their own holdings. Treat weights as "
                        "the reporter's, not the fund's."
                        if consolidated
                        else "this manager's 13F, which may also include affiliated entities' holdings."
                    )
                ),
            }
    return out


# ---------------------------------------------------------------------------
# Position changes (core comparison)
# ---------------------------------------------------------------------------


COMPARABLE_STATUSES = {"NEW", "ADDED", "TRIMMED", "UNCHANGED", "EXITED"}
# Held last quarter, but this quarter's position is unknown (not filed yet, notice, or withheld).
UNKNOWN_CURRENT_STATUSES = {"HOLDINGS_WITHHELD", "EXITED_OR_CONFIDENTIAL", "NO_CURRENT_FILING", "REPORTED_BY_OTHER"}


def _status(
    sh: float,
    prev_sh: float,
    filed_cur: bool,
    filed_prev: bool,
    notice_cur: bool,
    *,
    cur_incomplete: bool = False,
    cur_confidential: bool = False,
    prev_incomplete: bool = False,
) -> str:
    if sh > 0:
        if not filed_prev:
            return "FIRST_SEEN"  # no prior-quarter filing to compare against
        if prev_incomplete:
            return "NO_PRIOR_DATA"  # prior filing's holdings were withheld (confidential treatment)
        if prev_sh <= 0:
            return "NEW"
        rel = (sh - prev_sh) / prev_sh
        if rel > 0.001:
            return "ADDED"
        if rel < -0.001:
            return "TRIMMED"
        return "UNCHANGED"
    if prev_sh > 0:
        if filed_cur and cur_incomplete:
            return "HOLDINGS_WITHHELD"  # filed, but the holdings table was withheld or not published
        if filed_cur and cur_confidential:
            return "EXITED_OR_CONFIDENTIAL"  # filer omitted some positions under confidential treatment
        if filed_cur:
            return "EXITED"
        if notice_cur:
            return "REPORTED_BY_OTHER"
        return "NO_CURRENT_FILING"
    return "NONE"


def position_changes(
    conn: duckdb.DuckDBPyConnection,
    period: date,
    prev: date | None,
    *,
    cusips: list[str] | None = None,
    ciks: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Long (non-option) position changes per filer and CUSIP between two aligned quarters."""
    filters = []
    params: list[Any] = []
    if cusips is not None:
        filters.append("cusip IN (SELECT unnest(?::VARCHAR[]))")
        params.append(cusips)
    if ciks is not None:
        filters.append("cik IN (SELECT unnest(?::VARCHAR[]))")
        params.append(ciks)
    where = (" AND " + " AND ".join(filters)) if filters else ""

    sql = f"""
    WITH cur AS (
        SELECT cik, cusip, sum(shares) AS sh, sum(value) AS val, sum(weight_pct) AS w,
               min(rank_in_book) AS rk, max(issuer) AS issuer
        FROM holdings WHERE period = ? AND putcall = ''{where} GROUP BY cik, cusip
    ),
    prv AS (
        SELECT cik, cusip, sum(shares) AS sh, sum(value) AS val, sum(weight_pct) AS w, max(issuer) AS issuer
        FROM holdings WHERE period = ? AND putcall = ''{where} GROUP BY cik, cusip
    ),
    j AS (
        SELECT coalesce(cur.cik, prv.cik) AS cik, coalesce(cur.cusip, prv.cusip) AS cusip,
               coalesce(cur.issuer, prv.issuer) AS issuer,
               coalesce(cur.sh, 0) AS shares, coalesce(cur.val, 0) AS value_usd,
               coalesce(cur.w, 0) AS weight_pct, cur.rk AS rank_in_book,
               coalesce(prv.sh, 0) AS prev_shares_raw, coalesce(prv.val, 0) AS prev_value_usd,
               coalesce(prv.w, 0) AS prev_weight_pct
        FROM cur FULL OUTER JOIN prv ON cur.cik = prv.cik AND cur.cusip = prv.cusip
    )
    SELECT j.*, coalesce(sp.factor, 1.0) AS split_factor,
           pc.price AS price, pp.price AS prev_price,
           fp.cik IS NOT NULL AS filed_cur, fq.cik IS NOT NULL AS filed_prev,
           nt.cik IS NOT NULL AS notice_cur,
           fl.name AS filer_name, fp.book_long, fp.n_positions, fp.category, fp.turnover,
           coalesce(fp.holdings_incomplete, false) AS cur_incomplete,
           coalesce(fp.confidential_omitted, false) AS cur_confidential,
           coalesce(fq.holdings_incomplete, false) AS prev_incomplete,
           fq.category AS prev_category, fq.book_long AS prev_book_long
    FROM j
    LEFT JOIN splits sp ON sp.period = ? AND sp.cusip = j.cusip
    LEFT JOIN prices pc ON pc.period = ? AND pc.cusip = j.cusip
    LEFT JOIN prices pp ON pp.period = ? AND pp.cusip = j.cusip
    LEFT JOIN filer_period fp ON fp.cik = j.cik AND fp.period = ?
    LEFT JOIN filer_period fq ON fq.cik = j.cik AND fq.period = ?
    LEFT JOIN notices nt ON nt.cik = j.cik AND nt.period = ?
    LEFT JOIN filers fl ON fl.cik = j.cik
    """
    prev_param = prev or date(1900, 1, 1)
    all_params = [period, *params, prev_param, *params, period, period, prev_param, period, prev_param, period]
    rows = _rows(conn, sql, all_params)
    for r in rows:
        factor = float(r["split_factor"] or 1.0)
        prev_adj = float(r["prev_shares_raw"]) * factor
        r["prev_shares"] = round(prev_adj, 2)
        r["status"] = _status(
            float(r["shares"]), prev_adj, bool(r["filed_cur"]), bool(r["filed_prev"]) and prev is not None,
            bool(r["notice_cur"]),
            cur_incomplete=bool(r["cur_incomplete"]),
            cur_confidential=bool(r["cur_confidential"]),
            prev_incomplete=bool(r["prev_incomplete"]),
        )
        delta = float(r["shares"]) - prev_adj
        r["shares_change"] = round(delta, 2) if r["status"] in COMPARABLE_STATUSES else None
        r["shares_change_pct"] = round(100.0 * delta / prev_adj, 2) if (prev_adj > 0 and r["shares_change"] is not None) else None
        price = r["price"] or r["prev_price"]
        if r["shares_change"] is not None and price:
            r["flow_usd_est"] = round(delta * float(price), 0)
        elif r["shares_change"] is not None and r["status"] == "EXITED" and r["prev_price"]:
            r["flow_usd_est"] = -round(prev_adj * float(r["prev_price"]), 0)
        else:
            r["flow_usd_est"] = None
        r["weight_pct"] = round(float(r["weight_pct"]), 3)
        r["prev_weight_pct"] = round(float(r["prev_weight_pct"]), 3)
    return rows


# ---------------------------------------------------------------------------
# holders: who owns a security and who's changing
# ---------------------------------------------------------------------------


def _holder_view(r: dict[str, Any], followed: dict[str, dict[str, Any]]) -> dict[str, Any]:
    fmeta = followed.get(r["cik"])
    inferred = r["category"] or r["prev_category"]
    out = {
        "cik": r["cik"],
        "filer": r["filer_name"],
        "category": fmeta["configured_category"] if (fmeta and not fmeta.get("via")) else inferred,
        "inferred_category": inferred,
        "followed": fmeta["fund_id"] if fmeta else None,
        "status": r["status"],
        "shares": r["shares"],
        "value_usd": round(float(r["value_usd"])),
        "prev_value_usd": round(float(r["prev_value_usd"])),
        "weight_pct": r["weight_pct"],
        "prev_weight_pct": r["prev_weight_pct"],
        "rank_in_book": r["rank_in_book"],
        "shares_change": r["shares_change"],
        "shares_change_pct": r["shares_change_pct"],
        "flow_usd_est": r["flow_usd_est"],
        "book_usd": round(float(r["book_long"] or r["prev_book_long"] or 0)),
        "n_positions": r["n_positions"],
    }
    if fmeta and fmeta.get("via"):
        out["via"] = fmeta["via"]
        out["via_note"] = fmeta.get("via_note")
    return out


def holders(
    query: str,
    *,
    period: str | None = None,
    limit: int = 15,
    min_weight: float = 2.0,
    min_book: float = 250e6,
    include_passive: bool = False,
    use_openfigi: bool = True,
    root: Path | None = None,
    store: Path | None = None,
) -> dict[str, Any]:
    """Every 13F holder of a security: top holders, conviction holders, buyers, sellers, new and exits."""
    conn = connect_store(store or store_path(root), must_exist=True)  # writable: caches OpenFIGI lookups
    try:
        p, q = comparison_periods(conn, period)
        if p is None:
            raise OwnershipDataMissing(NOT_LOADED_MESSAGE)
        sec = resolve_security(conn, query, p, root=root, use_openfigi=use_openfigi)
        if not sec["cusips"]:
            return {"security": sec, "error": "No matching security in 13F data for this period."}
        rows = [r for r in position_changes(conn, p, q, cusips=sec["cusips"]) if r["status"] != "NONE"]
        followed = followed_universe(conn, p, root)
        notice_names = {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT cik, reported_by_names FROM notices WHERE period = ? AND cik IN (SELECT unnest(?::VARCHAR[]))",
                [p, list(followed)],
            ).fetchall()
        }
        options = _options_summary(conn, p, q, sec["cusips"], followed, limit)
        split = conn.execute(
            "SELECT factor FROM splits WHERE period = ? AND cusip IN (SELECT unnest(?::VARCHAR[]))",
            [p, sec["cusips"]],
        ).fetchone()
        price_now = conn.execute(
            "SELECT max(price) FROM prices WHERE period = ? AND cusip IN (SELECT unnest(?::VARCHAR[]))",
            [p, sec["cusips"]],
        ).fetchone()[0]
        price_prev = conn.execute(
            "SELECT max(price) FROM prices WHERE period = ? AND cusip IN (SELECT unnest(?::VARCHAR[]))",
            [q, sec["cusips"]],
        ).fetchone()[0] if q else None
    finally:
        conn.close()

    current = [r for r in rows if r["shares"] > 0]
    comparable = [r for r in rows if r["status"] in COMPARABLE_STATUSES]
    views = {r["cik"]: _holder_view(r, followed) for r in rows}

    def active(r: dict[str, Any]) -> bool:
        return include_passive or (r["category"] or r["prev_category"]) not in PASSIVE_CATEGORIES

    def top(rs: list[dict[str, Any]], key, n: int = limit) -> list[dict[str, Any]]:
        return [views[r["cik"]] for r in sorted(rs, key=key)[:n]]

    shares_now = sum(float(r["shares"]) for r in current)
    by_cat: dict[str, dict[str, Any]] = {}
    for r in rows:
        cat = r["category"] or r["prev_category"] or "unknown"
        b = by_cat.setdefault(cat, {"holders": 0, "value_usd": 0.0, "net_flow_usd_est": 0.0, "buyers": 0, "sellers": 0, "new": 0, "exited": 0})
        if r["shares"] > 0:
            b["holders"] += 1
            b["value_usd"] += float(r["value_usd"])
        if r["flow_usd_est"] is not None:
            b["net_flow_usd_est"] += float(r["flow_usd_est"])
        b["buyers"] += r["status"] in {"NEW", "ADDED"}
        b["sellers"] += r["status"] in {"TRIMMED", "EXITED"}
        b["new"] += r["status"] == "NEW"
        b["exited"] += r["status"] == "EXITED"
    for b in by_cat.values():
        b["value_usd"] = round(b["value_usd"])
        b["net_flow_usd_est"] = round(b["net_flow_usd_est"])

    status_counts: dict[str, int] = {}
    for r in rows:
        status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1

    top10_value = sum(sorted((float(r["value_usd"]) for r in current), reverse=True)[:10])
    total_value = sum(float(r["value_usd"]) for r in current)

    followed_rows = [views[r["cik"]] for r in rows if r["cik"] in followed]
    followed_ids_seen = {followed[r["cik"]]["fund_id"] for r in rows if r["cik"] in followed}
    followed_not_holding = []
    for cik, meta in followed.items():
        if meta.get("via") or meta["fund_id"] in followed_ids_seen:
            continue
        entry = {"fund_id": meta["fund_id"], "fund_name": meta["fund_name"]}
        if meta.get("notice_only"):
            entry["notice_only"] = True
            entry["holdings_reported_by"] = notice_names.get(cik)
        followed_not_holding.append(entry)

    return {
        "security": {**sec, "price_period_end": price_now, "price_prev_period_end": price_prev},
        "period": p,
        "compared_with": q,
        "split_adjustment": float(split[0]) if split else None,
        "summary": {
            "holders_now": len(current),
            "status_counts": status_counts,
            "shares_held_by_13f_filers": round(shares_now),
            "value_held_usd": round(total_value),
            "top10_holders_share_of_13f_value_pct": round(100 * top10_value / total_value, 1) if total_value else None,
            "net_shares_change_comparable_filers": round(
                sum(float(r["shares"]) - float(r["prev_shares"]) for r in comparable)
            ),
            "net_flow_usd_est_comparable_filers": round(
                sum(float(r["flow_usd_est"] or 0) for r in comparable)
            ),
            "by_category": dict(sorted(by_cat.items(), key=lambda kv: -kv[1]["value_usd"])),
        },
        "top_holders_by_value": top(current, lambda r: -float(r["value_usd"])),
        "conviction_holders": top(
            [r for r in current if r["weight_pct"] >= min_weight and float(r["book_long"] or 0) >= min_book and active(r)],
            lambda r: -r["weight_pct"],
        ),
        "biggest_buyers": top(
            [r for r in rows if r["status"] in {"NEW", "ADDED"} and active(r) and r["flow_usd_est"]],
            lambda r: -float(r["flow_usd_est"]),
        ),
        "biggest_sellers": top(
            [r for r in rows if r["status"] in {"TRIMMED", "EXITED"} and active(r) and r["flow_usd_est"]],
            lambda r: float(r["flow_usd_est"]),
        ),
        "new_positions": top(
            [r for r in rows if r["status"] == "NEW" and active(r) and float(r["book_long"] or 0) >= min_book],
            lambda r: (-r["weight_pct"], -float(r["value_usd"])),
        ),
        "exits": top(
            [r for r in rows if r["status"] == "EXITED" and active(r) and float(r["prev_book_long"] or 0) >= min_book],
            lambda r: (-r["prev_weight_pct"], -float(r["prev_value_usd"])),
        ),
        "prior_holders_without_current_data": top(
            [r for r in rows if r["status"] in UNKNOWN_CURRENT_STATUSES],
            lambda r: -float(r["prev_value_usd"]),
        ),
        "options": options,
        "followed_funds": followed_rows,
        "followed_funds_not_holding": followed_not_holding,
        "notes": [
            "13F data is filed up to 45 days after quarter end and shows US-listed long positions only (no shorts).",
            "flow_usd_est = change in shares x period-end consensus price; it ignores intra-quarter trading.",
            "Categories are inferred from each filer's 13F footprint (positions, turnover, concentration, options) "
            "unless configured in funds.yaml; treat them as hints.",
            "Biggest buyers/sellers, new positions and exits exclude index/broad and market-maker filers unless "
            "--include-passive is set.",
            "Some parent companies and their subsidiaries both file 13Fs, so a few holdings may appear twice.",
            "HOLDINGS_WITHHELD / EXITED_OR_CONFIDENTIAL: the filer used confidential treatment, so a missing "
            "position is not evidence of a sale (e.g. Norges Bank withholds its full table in some quarters).",
            "Data repairs applied: values reported in thousands (or 1000x too high) are rescaled; share counts "
            "inconsistent with value (wrong units, ADS vs ordinary, PRN instead of SH) are re-derived from value.",
        ],
    }


def _options_summary(
    conn: duckdb.DuckDBPyConnection,
    p: date,
    q: date | None,
    cusips: list[str],
    followed: dict[str, dict[str, Any]],
    limit: int,
) -> dict[str, Any]:
    rows = _rows(
        conn,
        """
        SELECT h.period, h.cik, f.name AS filer, h.putcall, sum(h.value) AS notional, sum(h.shares) AS shares,
               fp.category
        FROM holdings h
        LEFT JOIN filers f ON f.cik = h.cik
        LEFT JOIN filer_period fp ON fp.cik = h.cik AND fp.period = h.period
        WHERE h.period IN (?, ?) AND h.putcall <> '' AND h.cusip IN (SELECT unnest(?::VARCHAR[]))
        GROUP BY ALL
        """,
        [p, q or p, cusips],
    )
    out: dict[str, Any] = {}
    for kind in ("PUT", "CALL"):
        cur = [r for r in rows if r["period"] == p and r["putcall"] == kind]
        prev = [r for r in rows if q and r["period"] == q and r["putcall"] == kind]
        out[kind.lower()] = {
            "holders": len(cur),
            "notional_usd": round(sum(float(r["notional"]) for r in cur)),
            "prev_notional_usd": round(sum(float(r["notional"]) for r in prev)) if q else None,
            "top": [
                {
                    "cik": r["cik"],
                    "filer": r["filer"],
                    "category": r["category"],
                    "followed": followed.get(r["cik"], {}).get("fund_id"),
                    "notional_usd": round(float(r["notional"])),
                    "underlying_shares": round(float(r["shares"])),
                }
                for r in sorted(cur, key=lambda r: -float(r["notional"]))[: max(5, limit // 2)]
            ],
        }
    puts, calls = out["put"]["notional_usd"], out["call"]["notional_usd"]
    out["put_call_notional_ratio"] = round(puts / calls, 2) if calls else None
    out["note"] = (
        "13F option rows show the notional value of the underlying shares; most large put/call books belong to "
        "market makers hedging client flow, so they are rarely a directional view."
    )
    return out


# ---------------------------------------------------------------------------
# players: profile, search, discover
# ---------------------------------------------------------------------------


def search_players(text: str, limit: int = 20, root: Path | None = None, store: Path | None = None) -> list[dict[str, Any]]:
    conn = connect_store(store or store_path(root), read_only=True)
    try:
        p, _ = comparison_periods(conn)
        return _rows(
            conn,
            """
            SELECT f.cik, f.name, f.last_filing_date, fp.book_long AS book_usd, fp.n_positions, fp.category,
                   fp.period AS latest_period,
                   (SELECT count(*) FROM notices n WHERE n.cik = f.cik AND n.period = ?) > 0 AS notice_only_latest
            FROM filers f
            LEFT JOIN filer_period fp ON fp.cik = f.cik
                 AND fp.period = (SELECT max(period) FROM filer_period x WHERE x.cik = f.cik)
            WHERE upper(f.name) LIKE ?
            ORDER BY coalesce(fp.book_long, 0) DESC
            LIMIT ?
            """,
            [p, f"%{text.strip().upper()}%", limit],
        )
    finally:
        conn.close()


def _resolve_filer(conn: duckdb.DuckDBPyConnection, query: str) -> tuple[str | None, list[dict[str, Any]]]:
    q = query.strip()
    if q.isdigit():
        return q.zfill(10), []
    matches = _rows(
        conn,
        """
        SELECT f.cik, f.name, coalesce(max(fp.book_long), 0) AS book_usd FROM filers f
        LEFT JOIN filer_period fp ON fp.cik = f.cik
        WHERE upper(f.name) LIKE ? GROUP BY f.cik, f.name ORDER BY book_usd DESC LIMIT 10
        """,
        [f"%{q.upper()}%"],
    )
    return (matches[0]["cik"] if matches else None), matches[1:]


def player_profile(
    query: str,
    *,
    top: int = 15,
    changes: int = 10,
    period: str | None = None,
    root: Path | None = None,
    store: Path | None = None,
) -> dict[str, Any]:
    """Profile one 13F filer: book history, style, top holdings, and latest-quarter moves."""
    conn = connect_store(store or store_path(root), read_only=True)
    try:
        cik, others = _resolve_filer(conn, query)
        if not cik:
            return {"query": query, "error": "No 13F filer matches that name or CIK."}
        p, q = comparison_periods(conn, period)
        name = conn.execute("SELECT name FROM filers WHERE cik = ?", [cik]).fetchone()
        history = _rows(
            conn,
            """
            SELECT period, filing_date, basis, value_rescaled, round(book_long) AS book_usd, n_positions,
                   round(top10_share * 100, 1) AS top10_pct, round(turnover * 100, 1) AS turnover_pct,
                   round(put_notional) AS put_notional_usd, round(call_notional) AS call_notional_usd, category,
                   confidential_omitted, holdings_incomplete, declared_entries, round(declared_value) AS declared_value_usd
            FROM filer_period WHERE cik = ? ORDER BY period DESC
            """,
            [cik],
        )
        notices = _rows(
            conn,
            "SELECT period, filing_date, reported_by_names, reported_by_ciks FROM notices WHERE cik = ? ORDER BY period DESC",
            [cik],
        )
        rows = position_changes(conn, p, q, ciks=[cik])
        followed = followed_universe(conn, p, root)
    finally:
        conn.close()

    def view(r: dict[str, Any]) -> dict[str, Any]:
        return {
            "cusip": r["cusip"],
            "issuer": r["issuer"],
            "status": r["status"],
            "weight_pct": r["weight_pct"],
            "prev_weight_pct": r["prev_weight_pct"],
            "value_usd": round(float(r["value_usd"])),
            "shares": r["shares"],
            "shares_change_pct": r["shares_change_pct"],
            "flow_usd_est": r["flow_usd_est"],
        }

    held = [r for r in rows if r["shares"] > 0]
    return {
        "cik": cik,
        "name": name[0] if name else None,
        "followed": followed.get(cik, {}).get("fund_id"),
        "period": p,
        "compared_with": q,
        "latest_footprint": history[0] if history else None,
        "history": history,
        "notices": notices,
        "top_holdings": [view(r) for r in sorted(held, key=lambda r: -float(r["value_usd"]))[:top]],
        "biggest_buys": [
            view(r)
            for r in sorted(
                [r for r in rows if r["status"] in {"NEW", "ADDED"} and r["flow_usd_est"]],
                key=lambda r: -float(r["flow_usd_est"]),
            )[:changes]
        ],
        "biggest_sells": [
            view(r)
            for r in sorted(
                [r for r in rows if r["status"] in {"TRIMMED", "EXITED"} and r["flow_usd_est"]],
                key=lambda r: float(r["flow_usd_est"]),
            )[:changes]
        ],
        "new_positions": [view(r) for r in sorted([r for r in rows if r["status"] == "NEW"], key=lambda r: -r["weight_pct"])[:changes]],
        "exits": [view(r) for r in sorted([r for r in rows if r["status"] == "EXITED"], key=lambda r: -r["prev_weight_pct"])[:changes]],
        "other_matches": others,
    }


def discover_players(
    *,
    period: str | None = None,
    min_book: float = 250e6,
    min_weight: float = 5.0,
    min_add_pp: float = 3.0,
    limit: int = 25,
    unknown_only: bool = False,
    include_etfs: bool = False,
    root: Path | None = None,
    store: Path | None = None,
) -> dict[str, Any]:
    """Market-wide scan for notable moves by discretionary filers, including ones you don't follow yet."""
    conn = connect_store(store or store_path(root), read_only=True)
    try:
        p, q = comparison_periods(conn, period)
        if q is None:
            raise RuntimeError("Need at least two loaded quarters to discover changes.")
        followed = followed_universe(conn, p, root)
        excluded = sorted(PASSIVE_CATEGORIES | {"quant_or_high_turnover"})
        base_cte = """
        WITH cur AS (
            SELECT cik, cusip, sum(shares) AS sh, sum(value) AS val, sum(weight_pct) AS w
            FROM holdings WHERE period = ? AND putcall = '' GROUP BY cik, cusip
        ),
        prv AS (
            SELECT cik, cusip, sum(shares) AS sh, sum(value) AS val, sum(weight_pct) AS w
            FROM holdings WHERE period = ? AND putcall = '' GROUP BY cik, cusip
        ),
        fp AS (SELECT * FROM filer_period WHERE period = ?),
        fq AS (SELECT cik FROM filer_period WHERE period = ? AND NOT holdings_incomplete),
        sec AS (
            SELECT s.cusip, s.issuer, s.class, coalesce(sp.n_holders, 0) AS prev_holders
            FROM securities s LEFT JOIN securities sp ON sp.cusip = s.cusip AND sp.period = ?
            WHERE s.period = ?
        )
        """
        params = [p, q, p, q, q, p]
        new_conc = _rows(
            conn,
            base_cte
            + """
            SELECT cur.cik, fl.name AS filer, fp.category, round(fp.book_long) AS book_usd, fp.n_positions,
                   cur.cusip, sec.issuer, sec.class, round(cur.w, 2) AS weight_pct, round(cur.val) AS value_usd,
                   coalesce(sec.prev_holders, 0) < 5 AS new_listing_or_cusip
            FROM cur
            JOIN fp ON fp.cik = cur.cik
            JOIN fq ON fq.cik = cur.cik
            LEFT JOIN prv ON prv.cik = cur.cik AND prv.cusip = cur.cusip
            LEFT JOIN sec ON sec.cusip = cur.cusip
            LEFT JOIN filers fl ON fl.cik = cur.cik
            WHERE prv.cik IS NULL AND cur.w >= ? AND fp.book_long >= ?
              AND fp.category NOT IN (SELECT unnest(?::VARCHAR[]))
            ORDER BY cur.w DESC
            LIMIT 400
            """,
            params + [min_weight, min_book, excluded],
        )
        big_adds = _rows(
            conn,
            base_cte
            + """
            SELECT cur.cik, fl.name AS filer, fp.category, round(fp.book_long) AS book_usd, fp.n_positions,
                   cur.cusip, sec.issuer, sec.class, round(cur.w, 2) AS weight_pct, round(prv.w, 2) AS prev_weight_pct,
                   round(100.0 * (cur.sh - prv.sh * coalesce(sp.factor, 1.0)) / (prv.sh * coalesce(sp.factor, 1.0)), 1) AS shares_change_pct,
                   round(cur.val) AS value_usd
            FROM cur
            JOIN prv ON prv.cik = cur.cik AND prv.cusip = cur.cusip
            JOIN fp ON fp.cik = cur.cik
            LEFT JOIN splits sp ON sp.period = ? AND sp.cusip = cur.cusip
            LEFT JOIN sec ON sec.cusip = cur.cusip
            LEFT JOIN filers fl ON fl.cik = cur.cik
            WHERE prv.sh > 0 AND cur.w - prv.w >= ?
              AND cur.sh >= 1.25 * prv.sh * coalesce(sp.factor, 1.0)
              AND fp.book_long >= ? AND fp.category NOT IN (SELECT unnest(?::VARCHAR[]))
            ORDER BY cur.w - prv.w DESC
            LIMIT 400
            """,
            params + [p, min_add_pp, min_book, excluded],
        )
        consensus_new = _rows(
            conn,
            base_cte
            + """
            SELECT cur.cusip, sec.issuer, sec.class, any_value(sec.prev_holders) AS prev_holders,
                   any_value(sec.prev_holders) < 5 AS new_listing_or_cusip, count(*) AS new_holders,
                   round(sum(cur.val)) AS new_value_usd, round(avg(cur.w), 2) AS avg_weight_pct,
                   round(max(cur.w), 2) AS max_weight_pct,
                   list(fl.name ORDER BY cur.w DESC)[1:6] AS top_new_holders
            FROM cur
            JOIN fp ON fp.cik = cur.cik
            JOIN fq ON fq.cik = cur.cik
            LEFT JOIN prv ON prv.cik = cur.cik AND prv.cusip = cur.cusip
            LEFT JOIN sec ON sec.cusip = cur.cusip
            LEFT JOIN filers fl ON fl.cik = cur.cik
            WHERE prv.cik IS NULL AND fp.book_long >= ? AND cur.w >= 0.5
              AND fp.category NOT IN (SELECT unnest(?::VARCHAR[]))
            GROUP BY cur.cusip, sec.issuer, sec.class
            ORDER BY new_holders DESC, new_value_usd DESC
            LIMIT 200
            """,
            params + [min_book, excluded],
        )
        new_filers = _rows(
            conn,
            """
            SELECT fp.cik, fl.name AS filer, fp.category, round(fp.book_long) AS book_usd, fp.n_positions,
                   round(fp.top10_share * 100, 1) AS top10_pct
            FROM filer_period fp
            LEFT JOIN filers fl ON fl.cik = fp.cik
            WHERE fp.period = ? AND fp.book_long >= ?
              AND NOT EXISTS (SELECT 1 FROM filer_period x WHERE x.cik = fp.cik AND x.period < ?)
              AND NOT EXISTS (SELECT 1 FROM notices n WHERE n.cik = fp.cik AND n.period < ?)
            ORDER BY fp.book_long DESC
            LIMIT ?
            """,
            [p, max(min_book, 1e9), p, p, limit],
        )
    finally:
        conn.close()

    for r in consensus_new:
        # A holder base that roughly doubles in one quarter is almost always a CUSIP change or listing event.
        if r["new_holders"] >= 20 and r["new_holders"] >= 0.5 * (r["prev_holders"] or 0):
            r["new_listing_or_cusip"] = True

    def keep(r: dict[str, Any]) -> bool:
        if not include_etfs and _FUND_LIKE_RE.search(f"{r.get('issuer') or ''} {r.get('class') or ''}".upper()):
            return False
        if unknown_only and r.get("cik") in followed:
            return False
        return True

    def tag(rs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for r in rs:
            if not keep(r):
                continue
            if "cik" in r:
                r["followed"] = followed.get(r["cik"], {}).get("fund_id")
            out.append(r)
            if len(out) >= limit:
                break
        return out

    return {
        "period": p,
        "compared_with": q,
        "filters": {
            "min_book_usd": min_book,
            "min_weight_pct": min_weight,
            "min_add_pp": min_add_pp,
            "excluded_categories": excluded,
            "unknown_only": unknown_only,
            "include_etfs": include_etfs,
        },
        "new_concentrated_positions": tag(new_conc),
        "big_conviction_adds": tag(big_adds),
        "most_new_buyers": tag([r for r in consensus_new if not r["new_listing_or_cusip"]]),
        "new_listings_or_cusip_changes": tag([r for r in consensus_new if r["new_listing_or_cusip"]]),
        "new_large_filers": tag(new_filers),
        "notes": [
            "Lists exclude index/broad, market-maker/options and high-turnover quant filers to focus on discretionary bets.",
            "ETFs and funds are excluded from the security side unless --include-etfs is set.",
            "new_listing_or_cusip=true marks securities with almost no 13F holders last quarter: IPOs, spin-offs, "
            "or a CUSIP change from a reorganisation; 'new' holders there are often not fresh buying decisions.",
            "Private-equity and venture filers often show 100% positions after an IPO or merger; check the filer's "
            "profile before reading it as a market bet.",
            "Use `ic-desk players show <cik>` to profile any filer, and `ic-desk players follow <cik>` to track it.",
        ],
    }


def follow_player(
    cik: str,
    *,
    fund_id: str | None = None,
    style: str | None = None,
    notes: str = "",
    root: Path | None = None,
    store: Path | None = None,
) -> dict[str, Any]:
    """Add a filer from the ownership store to config/funds.yaml."""
    from ic_desk.config import add_fund

    padded = cik.strip().zfill(10)
    name = None
    category = None
    try:
        conn = connect_store(store or store_path(root), read_only=True)
        try:
            row = conn.execute("SELECT name FROM filers WHERE cik = ?", [padded]).fetchone()
            name = row[0] if row else None
            cat = conn.execute(
                "SELECT category FROM filer_period WHERE cik = ? ORDER BY period DESC LIMIT 1", [padded]
            ).fetchone()
            category = cat[0] if cat else None
        finally:
            conn.close()
    except OwnershipDataMissing:
        pass
    if not name:
        raise ValueError(f"CIK {padded} not found in the ownership store; pass a known 13F filer CIK.")
    slug = fund_id or re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:40]
    inferred_style = {
        "quant_or_high_turnover": "quantitative",
        "market_maker_or_options": "quant-market-maker",
    }.get(category or "", style or "")
    entry = add_fund(
        fund_id=slug,
        name=name,
        cik=padded,
        style=style or inferred_style or (category or ""),
        notes=notes or f"Added from ownership discovery (inferred category: {category}).",
        root=root,
    )
    return {"followed": entry}
