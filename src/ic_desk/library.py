from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader

from ic_desk.config import library_dir, load_letters
from ic_desk.db import connect

SUPPORTED_EXTS = {".pdf", ".md", ".txt"}


def _extract_file_text(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".pdf":
        reader = PdfReader(str(path))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    return path.read_text(encoding="utf-8", errors="ignore")


def index_local_library(
    root: Path | None = None,
    db_file: Path | None = None,
) -> dict[str, int]:
    """Index all .pdf, .md, and .txt files inside library/ into SQLite FTS5."""
    lib_path = library_dir(root)
    conn = connect(db_file)
    indexed = 0
    skipped = 0

    try:
        for file_path in sorted(lib_path.rglob("*")):
            if not file_path.is_file():
                continue
            if file_path.name.lower() == "readme.md":
                continue
            if file_path.suffix.lower() not in SUPPORTED_EXTS:
                continue

            content = _extract_file_text(file_path).strip()
            if not content:
                skipped += 1
                continue

            source_key = f"file:{file_path.relative_to(lib_path)}"
            now_iso = datetime.now(timezone.utc).isoformat()
            with conn:
                conn.execute(
                    """
                    INSERT INTO documents (source_key, title, source_type, fund, published_date, url_or_path, content, indexed_at)
                    VALUES (?, ?, 'local_file', '', '', ?, ?, ?)
                    ON CONFLICT(source_key) DO UPDATE SET
                        title = excluded.title,
                        content = excluded.content,
                        indexed_at = excluded.indexed_at
                    """,
                    (source_key, file_path.stem, str(file_path), content, now_iso),
                )
            indexed += 1
    finally:
        conn.close()

    return {"indexed_files": indexed, "skipped_files": skipped}


def ingest_url(
    url: str,
    title: str = "",
    fund: str = "",
    published_date: str = "",
    db_file: Path | None = None,
) -> dict[str, Any]:
    """Fetch a public web letter or article URL and index its text in SQLite FTS5."""
    resp = requests.get(
        url,
        timeout=25,
        headers={"User-Agent": "Mozilla/5.0 (compatible; ic-desk/0.1)"},
    )
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup(["script", "style", "noscript", "nav", "footer"]):
        tag.decompose()
    page_title = title or (soup.title.string.strip() if soup.title and soup.title.string else url)
    text = "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())

    conn = connect(db_file)
    now_iso = datetime.now(timezone.utc).isoformat()
    source_key = f"url:{url}"
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO documents (source_key, title, source_type, fund, published_date, url_or_path, content, indexed_at)
                VALUES (?, ?, 'web_letter', ?, ?, ?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET
                    title = excluded.title,
                    fund = excluded.fund,
                    published_date = excluded.published_date,
                    content = excluded.content,
                    indexed_at = excluded.indexed_at
                """,
                (source_key, page_title, fund, published_date, url, text, now_iso),
            )
    finally:
        conn.close()

    return {"title": page_title, "url": url, "chars": len(text)}


def _fts_query(query: str) -> str:
    """Quote each whitespace-separated term so punctuation (S&P, AT&T, semi-cap, TSMC's) can't break FTS5."""
    terms = [t for t in query.split() if t.strip()]
    return " ".join('"' + t.replace('"', '""') + '"' for t in terms)


def search_library(
    query: str,
    limit: int = 8,
    db_file: Path | None = None,
    raw: bool = False,
) -> list[dict[str, Any]]:
    """Full-text search across indexed local documents and ingested fund letters.

    Terms are matched as literal words (all must appear). Pass raw=True for FTS5 syntax (OR, NEAR, prefix*).
    """
    if not raw:
        query = _fts_query(query)
        if not query:
            return []
    conn = connect(db_file)
    try:
        rows = conn.execute(
            """
            SELECT d.title, d.source_type, d.fund, d.published_date, d.url_or_path,
                   snippet(documents_fts, 2, '[', ']', '...', 32) AS excerpt
            FROM documents_fts
            JOIN documents d ON d.id = documents_fts.rowid
            WHERE documents_fts MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (query, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def list_configured_letters(root: Path | None = None) -> list[dict[str, Any]]:
    return load_letters(root)
