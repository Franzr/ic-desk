from __future__ import annotations

import sqlite3
from pathlib import Path

from ic_desk.config import db_path

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS filings_13f (
    accession_number TEXT PRIMARY KEY,
    fund_id TEXT NOT NULL,
    fund_name TEXT NOT NULL,
    cik TEXT NOT NULL,
    filing_date TEXT NOT NULL,
    period_of_report TEXT NOT NULL,
    total_value_usd INTEGER NOT NULL DEFAULT 0,
    fetched_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_filings_fund_period
    ON filings_13f (fund_id, period_of_report DESC);

CREATE TABLE IF NOT EXISTS holdings_13f (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    accession_number TEXT NOT NULL,
    fund_id TEXT NOT NULL,
    period_of_report TEXT NOT NULL,
    issuer_name TEXT NOT NULL,
    title_of_class TEXT,
    cusip TEXT NOT NULL,
    value_usd INTEGER NOT NULL,
    shares INTEGER NOT NULL,
    put_call TEXT NOT NULL DEFAULT '',
    portfolio_pct REAL NOT NULL DEFAULT 0.0,
    FOREIGN KEY (accession_number) REFERENCES filings_13f(accession_number) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_holdings_fund_period
    ON holdings_13f (fund_id, period_of_report DESC);

CREATE INDEX IF NOT EXISTS idx_holdings_cusip
    ON holdings_13f (cusip);

CREATE INDEX IF NOT EXISTS idx_holdings_issuer
    ON holdings_13f (issuer_name);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    source_type TEXT NOT NULL,
    fund TEXT NOT NULL DEFAULT '',
    published_date TEXT NOT NULL DEFAULT '',
    url_or_path TEXT NOT NULL,
    content TEXT NOT NULL,
    indexed_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
    title,
    fund,
    content,
    content='documents',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS documents_ai AFTER INSERT ON documents BEGIN
    INSERT INTO documents_fts(rowid, title, fund, content)
    VALUES (new.id, new.title, new.fund, new.content);
END;

CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
    INSERT INTO documents_fts(documents_fts, rowid, title, fund, content)
    VALUES('delete', old.id, old.title, old.fund, old.content);
END;

CREATE TABLE IF NOT EXISTS voices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asset TEXT NOT NULL,
    speaker TEXT NOT NULL DEFAULT '',
    organization TEXT NOT NULL DEFAULT '',
    cik TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    stance TEXT NOT NULL DEFAULT 'neutral',
    quote TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT 'other',
    source_title TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    published_date TEXT NOT NULL DEFAULT '',
    verified INTEGER,
    verify_note TEXT NOT NULL DEFAULT '',
    added_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_voices_asset ON voices (asset, published_date DESC);

CREATE TRIGGER IF NOT EXISTS documents_au AFTER UPDATE ON documents BEGIN
    INSERT INTO documents_fts(documents_fts, rowid, title, fund, content)
    VALUES('delete', old.id, old.title, old.fund, old.content);
    INSERT INTO documents_fts(rowid, title, fund, content)
    VALUES (new.id, new.title, new.fund, new.content);
END;
"""


def connect(path: Path | None = None) -> sqlite3.Connection:
    target = path or db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(SCHEMA_SQL)
    return conn
