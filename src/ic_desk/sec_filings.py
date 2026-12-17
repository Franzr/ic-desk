from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import requests

from ic_desk.config import load_funds

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
SEC_DOC_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{doc}"

# CFTC Public Reporting Socrata API (free, no key required)
CFTC_DISAGG_COMMODITIES_URL = "https://publicreporting.cftc.gov/resource/72hh-3qpy.json"
CFTC_TFF_FINANCIAL_URL = "https://publicreporting.cftc.gov/resource/gpe5-46if.json"

HIGHEST_PRIORITY_FORMS: tuple[str, ...] = (
    "4",
    "4/A",
    "SC 13D",
    "SC 13D/A",
    "SCHEDULE 13D",
    "SCHEDULE 13D/A",
    "SC 13G",
    "SC 13G/A",
    "SCHEDULE 13G",
    "SCHEDULE 13G/A",
    "8-K",
    "8-K/A",
    "6-K",
    "10-K",
    "10-Q",
    "20-F",
    "NPORT-P",
    "SHO",
)

_FORM4_CODE_LABELS = {
    "P": "Open-Market Purchase",
    "S": "Open-Market Sale",
    "A": "Grant / Award",
    "M": "Option Exercise",
    "F": "Tax Withholding",
    "G": "Gift",
    "D": "Disposition to Issuer",
    "C": "Conversion",
}


def _sec_headers(user_agent: str) -> dict[str, str]:
    return {
        "User-Agent": user_agent,
        "Accept-Encoding": "gzip, deflate",
    }


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def resolve_ticker_cik(symbol: str, root: Path | None = None) -> dict[str, str]:
    """Resolve a U.S. stock ticker (e.g. TSM, NVDA, AAPL) to its 10-digit SEC CIK."""
    from ic_desk.ownership import _sec_tickers  # cached on disk for 7 days

    target = symbol.strip().upper()
    tickers = _sec_tickers(root)
    hit = tickers.get(target) or tickers.get(target.replace(".", "-"))
    if hit:
        return {"ticker": target, "cik": hit["cik"], "title": hit["title"]}

    raise ValueError(f"Ticker '{symbol}' not found in SEC company_tickers.json")


def fetch_recent_filings(
    symbol_or_cik: str,
    forms: list[str] | None = None,
    limit: int = 25,
    root: Path | None = None,
) -> dict[str, Any]:
    """Fetch recent SEC EDGAR filings (Form 4, 13D/13G, 8-K/6-K, 10-K/10-Q/20-F, etc.)."""
    user_agent, _ = load_funds(root)
    headers = _sec_headers(user_agent)

    if symbol_or_cik.strip().isdigit():
        cik = symbol_or_cik.strip().zfill(10)
        resolved = {"ticker": "", "cik": cik, "title": ""}
    else:
        resolved = resolve_ticker_cik(symbol_or_cik, root=root)
        cik = resolved["cik"]
        time.sleep(0.12)

    resp = requests.get(SEC_SUBMISSIONS_URL.format(cik=cik), headers=headers, timeout=30)
    resp.raise_for_status()
    sub = resp.json()

    recent = sub.get("filings", {}).get("recent", {})
    all_forms = recent.get("form", [])
    accs = recent.get("accessionNumber", [])
    fdates = recent.get("filingDate", [])
    rdates = recent.get("reportDate", [])
    docs = recent.get("primaryDocument", [])
    descs = recent.get("primaryDocDescription", [])
    items_list = recent.get("items", [])

    allowed = {f.strip().upper() for f in (forms or HIGHEST_PRIORITY_FORMS)}
    cik_int = int(cik)
    results: list[dict[str, Any]] = []

    for idx, form in enumerate(all_forms):
        form_u = str(form).upper()
        if form_u not in allowed:
            continue
        acc = accs[idx] if idx < len(accs) else ""
        doc = docs[idx] if idx < len(docs) else ""
        acc_nodash = acc.replace("-", "")
        # Strip XSL prefix if present so URL points to raw XML/HTML document
        raw_doc = doc.split("/", 1)[-1] if "/" in doc else doc
        url = SEC_DOC_URL.format(cik_int=cik_int, acc_nodash=acc_nodash, doc=raw_doc) if raw_doc else ""

        results.append(
            {
                "form": form,
                "filing_date": fdates[idx] if idx < len(fdates) else "",
                "report_date": rdates[idx] if idx < len(rdates) else "",
                "accession_number": acc,
                "description": descs[idx] if idx < len(descs) else "",
                "items": items_list[idx] if idx < len(items_list) else [],
                "url": url,
            }
        )
        if len(results) >= limit:
            break

    return {
        "ticker": resolved["ticker"] or (sub.get("tickers") or [""])[0],
        "cik": cik,
        "entity_name": sub.get("name") or resolved["title"],
        "sic_description": sub.get("sicDescription", ""),
        "filings_count": len(results),
        "filings": results,
    }


def parse_form4_xml(xml_bytes: bytes) -> dict[str, Any]:
    """Parse an SEC Form 4 XML filing into structured insider transactions."""
    root = ET.fromstring(xml_bytes)

    def _find_text(parent: ET.Element, *path_tags: str) -> str:
        cur: ET.Element | None = parent
        for tag in path_tags:
            if cur is None:
                return ""
            found = None
            for child in cur:
                if _strip_ns(child.tag).lower() == tag.lower():
                    found = child
                    break
            cur = found
        return (cur.text or "").strip() if cur is not None else ""

    owner_name = ""
    owner_title = ""
    is_director = False
    is_officer = False
    is_ten_pct = False

    for elem in root.iter():
        if _strip_ns(elem.tag).lower() == "reportingowner":
            owner_name = _find_text(elem, "reportingOwnerId", "rptOwnerName")
            owner_title = _find_text(elem, "reportingOwnerRelationship", "officerTitle")
            is_director = _find_text(elem, "reportingOwnerRelationship", "isDirector") in ("1", "true", "True")
            is_officer = _find_text(elem, "reportingOwnerRelationship", "isOfficer") in ("1", "true", "True")
            is_ten_pct = _find_text(elem, "reportingOwnerRelationship", "isTenPercentOwner") in ("1", "true", "True")
            break

    role_parts = []
    if owner_title:
        role_parts.append(owner_title)
    elif is_officer:
        role_parts.append("Officer")
    if is_director:
        role_parts.append("Director")
    if is_ten_pct:
        role_parts.append("10% Owner")

    # Rule 10b5-1 pre-planned trades: checkbox on new filings, footnote text on older ones.
    plan_flag = ""
    footnotes = []
    for elem in root.iter():
        tag = _strip_ns(elem.tag).lower()
        if tag == "aff10b5one":
            plan_flag = (elem.text or "").strip()
        elif tag == "footnote":
            footnotes.append("".join(elem.itertext()))
    rule_10b5_1 = plan_flag in ("1", "true", "True") or any("10b5-1" in f for f in footnotes)

    transactions: list[dict[str, Any]] = []
    for elem in root.iter():
        if _strip_ns(elem.tag).lower() != "nonderivativetransaction":
            continue
        tx_date = _find_text(elem, "transactionDate", "value")
        tx_code = _find_text(elem, "transactionCoding", "transactionCode").upper()
        acq_disp = _find_text(elem, "transactionAmounts", "transactionAcquiredDisposedCode", "value").upper()
        shares_str = _find_text(elem, "transactionAmounts", "transactionShares", "value")
        price_str = _find_text(elem, "transactionAmounts", "transactionPricePerShare", "value")
        post_str = _find_text(elem, "postTransactionAmounts", "sharesOwnedFollowingTransaction", "value")

        try:
            shares = float(shares_str.replace(",", "")) if shares_str else 0.0
        except ValueError:
            shares = 0.0
        try:
            price = float(price_str.replace(",", "")) if price_str else None
        except ValueError:
            price = None
        try:
            post_shares = float(post_str.replace(",", "")) if post_str else None
        except ValueError:
            post_shares = None

        transactions.append(
            {
                "date": tx_date,
                "code": tx_code,
                "code_label": _FORM4_CODE_LABELS.get(tx_code, tx_code),
                "acquired_or_disposed": acq_disp,
                "shares": shares,
                "price_usd": price,
                "value_usd": round(shares * price, 2) if (price is not None and shares) else None,
                "post_shares": post_shares,
                "rule_10b5_1_plan": rule_10b5_1,
            }
        )

    return {
        "insider_name": owner_name,
        "role": ", ".join(role_parts) or "Insider",
        "rule_10b5_1_plan": rule_10b5_1,
        "transactions": transactions,
    }


def fetch_form4_summary(
    symbol_or_cik: str,
    limit: int = 12,
    root: Path | None = None,
    *,
    since: str | None = None,
) -> dict[str, Any]:
    """Parse recent Form 4 insider filings. Totals cover transactions dated on/after `since` (if given)."""
    user_agent, _ = load_funds(root)
    headers = _sec_headers(user_agent)

    listing = fetch_recent_filings(symbol_or_cik, forms=["4", "4/A"], limit=limit, root=root)
    parsed_txs: list[dict[str, Any]] = []
    errors: list[str] = []

    for f in listing["filings"]:
        if since and str(f.get("filing_date", "")) < since:
            continue
        url = f.get("url", "")
        if not url or not url.lower().endswith(".xml"):
            continue
        try:
            time.sleep(0.12)
            resp = requests.get(url, headers=headers, timeout=30)
            resp.raise_for_status()
            parsed = parse_form4_xml(resp.content)
            for tx in parsed["transactions"]:
                parsed_txs.append(
                    {
                        "filing_date": f["filing_date"],
                        "insider_name": parsed["insider_name"],
                        "role": parsed["role"],
                        **tx,
                        "url": url,
                    }
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{f['accession_number']}: {exc}")

    window = [t for t in parsed_txs if not since or str(t.get("date") or t["filing_date"]) >= since]
    buys = [t for t in window if t["code"] == "P"]
    sells = [t for t in window if t["code"] == "S"]
    by_insider: dict[str, dict[str, Any]] = {}
    for t in window:
        if t["code"] not in {"P", "S"}:
            continue
        b = by_insider.setdefault(
            t["insider_name"],
            {"insider_name": t["insider_name"], "role": t["role"], "bought_usd": 0.0, "sold_usd": 0.0,
             "bought_shares": 0.0, "sold_shares": 0.0, "planned_10b5_1_sales_usd": 0.0, "last_date": ""},
        )
        val = t["value_usd"] or 0.0
        if t["code"] == "P":
            b["bought_usd"] += val
            b["bought_shares"] += t["shares"]
        else:
            b["sold_usd"] += val
            b["sold_shares"] += t["shares"]
            if t.get("rule_10b5_1_plan"):
                b["planned_10b5_1_sales_usd"] += val
        b["last_date"] = max(b["last_date"], str(t.get("date") or ""))
    insiders = sorted(by_insider.values(), key=lambda b: -(b["bought_usd"] + b["sold_usd"]))
    for b in insiders:
        for k in ("bought_usd", "sold_usd", "planned_10b5_1_sales_usd"):
            b[k] = round(b[k], 2)

    sells_usd = sum(t["value_usd"] or 0.0 for t in sells)
    planned_usd = sum(t["value_usd"] or 0.0 for t in sells if t.get("rule_10b5_1_plan"))
    return {
        "ticker": listing["ticker"],
        "cik": listing["cik"],
        "entity_name": listing["entity_name"],
        "since": since,
        "filings_examined": limit,
        "open_market_buys_count": len(buys),
        "open_market_buys_usd": round(sum(t["value_usd"] or 0.0 for t in buys), 2),
        "open_market_sells_count": len(sells),
        "open_market_sells_usd": round(sells_usd, 2),
        "planned_10b5_1_sells_usd": round(planned_usd, 2),
        "discretionary_sells_usd": round(sells_usd - planned_usd, 2),
        "by_insider": insiders,
        "transactions": window,
        "errors": errors,
        "note": (
            "P = open-market purchase, S = open-market sale. Sales under a Rule 10b5-1 plan were scheduled in "
            "advance and say less about the insider's current view. Only the most recent filings are examined "
            "(see filings_examined)."
        ),
    }


def _cftc_get(url: str, params: dict[str, str]) -> list[dict[str, Any]]:
    resp = requests.get(url, params=params, timeout=30)
    resp.raise_for_status()
    return resp.json()


def _int(v: Any) -> int:
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def _positioning_stats(values: list[int]) -> dict[str, Any]:
    """values newest-first. Percentile and z-score of the latest value vs the history window."""
    if not values:
        return {}
    latest = values[0]
    n = len(values)
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / n
    pct = 100.0 * sum(1 for v in values if v <= latest) / n
    return {
        "latest": latest,
        "change_1w": latest - values[1] if n > 1 else None,
        "change_4w": latest - values[4] if n > 4 else None,
        "change_13w": latest - values[13] if n > 13 else None,
        "min": min(values),
        "max": max(values),
        "percentile": round(pct, 1),
        "zscore": round((latest - mean) / var ** 0.5, 2) if var > 0 else None,
        "weeks": n,
    }


def fetch_cftc_cot(
    market_query: str,
    report_type: str = "auto",
    limit: int = 8,
    history_weeks: int = 156,
) -> dict[str, Any]:
    """CFTC Commitments of Traders for ONE futures market, with ~3-year positioning percentiles.

    The keyword can match several contracts (e.g. GOLD matches COMEX gold and micro gold); the market
    with the largest open interest in the latest report is used and the others are listed.
    """
    q = market_query.strip().upper().replace("'", "''")
    if report_type == "commodity":
        endpoints = [("disaggregated_commodities", CFTC_DISAGG_COMMODITIES_URL)]
    elif report_type == "financial":
        endpoints = [("tff_financial", CFTC_TFF_FINANCIAL_URL)]
    else:
        endpoints = [
            ("disaggregated_commodities", CFTC_DISAGG_COMMODITIES_URL),
            ("tff_financial", CFTC_TFF_FINANCIAL_URL),
        ]

    for label, url in endpoints:
        cands = _cftc_get(
            url,
            {
                "$select": "market_and_exchange_names,report_date_as_yyyy_mm_dd,open_interest_all",
                "$where": f"upper(market_and_exchange_names) like '%{q}%'",
                "$order": "report_date_as_yyyy_mm_dd DESC",
                "$limit": "300",
            },
        )
        if not cands:
            continue
        latest_date = max(c["report_date_as_yyyy_mm_dd"] for c in cands)
        latest = [c for c in cands if c["report_date_as_yyyy_mm_dd"] == latest_date] or cands
        latest.sort(key=lambda c: -_int(c.get("open_interest_all")))
        # An exact market name wins (open interest is in contracts, and micro contracts are tiny:
        # MICRO BITCOIN out-counts the standard BITCOIN contract); otherwise the largest market.
        exact = [c for c in latest if c["market_and_exchange_names"].strip().upper() == q.replace("''", "'")]
        if exact:
            latest = exact + [c for c in latest if c not in exact]
        market = latest[0]["market_and_exchange_names"]
        others = sorted({c["market_and_exchange_names"] for c in latest[1:]})

        rows = _cftc_get(
            url,
            {
                "$where": "market_and_exchange_names = '" + market.replace("'", "''") + "'",
                "$order": "report_date_as_yyyy_mm_dd DESC",
                "$limit": str(max(history_weeks, limit)),
            },
        )
        cleaned: list[dict[str, Any]] = []
        for r in rows:
            base = {
                "report_date": (r.get("report_date_as_yyyy_mm_dd") or "")[:10],
                "market": r.get("market_and_exchange_names", ""),
                "open_interest": _int(r.get("open_interest_all")),
            }
            if label == "disaggregated_commodities":
                mm_l, mm_s = _int(r.get("m_money_positions_long_all")), _int(r.get("m_money_positions_short_all"))
                pm_l, pm_s = _int(r.get("prod_merc_positions_long")), _int(r.get("prod_merc_positions_short"))
                sd_l, sd_s = _int(r.get("swap_positions_long_all")), _int(r.get("swap__positions_short_all"))
                base.update(
                    {
                        "managed_money_long": mm_l,
                        "managed_money_short": mm_s,
                        "managed_money_net": mm_l - mm_s,
                        "producer_merchant_net": pm_l - pm_s,
                        "swap_dealer_net": sd_l - sd_s,
                    }
                )
            else:
                lf_l, lf_s = _int(r.get("lev_money_positions_long")), _int(r.get("lev_money_positions_short"))
                am_l, am_s = _int(r.get("asset_mgr_positions_long")), _int(r.get("asset_mgr_positions_short"))
                dl_l, dl_s = _int(r.get("dealer_positions_long_all")), _int(r.get("dealer_positions_short_all"))
                base.update(
                    {
                        "leveraged_funds_long": lf_l,
                        "leveraged_funds_short": lf_s,
                        "leveraged_funds_net": lf_l - lf_s,
                        "asset_manager_net": am_l - am_s,
                        "dealer_net": dl_l - dl_s,
                    }
                )
            cleaned.append(base)

        if label == "disaggregated_commodities":
            groups = {
                "managed_money_net (speculators: hedge funds, CTAs)": "managed_money_net",
                "producer_merchant_net (commercial hedgers)": "producer_merchant_net",
                "swap_dealer_net": "swap_dealer_net",
            }
        else:
            groups = {
                "leveraged_funds_net (hedge funds, CTAs)": "leveraged_funds_net",
                "asset_manager_net (pensions, mutual funds)": "asset_manager_net",
                "dealer_net (banks)": "dealer_net",
            }
        positioning = {name: _positioning_stats([r[key] for r in cleaned]) for name, key in groups.items()}
        oi = _positioning_stats([r["open_interest"] for r in cleaned])
        return {
            "query": market_query,
            "report_type": label,
            "market": market,
            "other_matching_markets": others,
            "latest_report_date": cleaned[0]["report_date"] if cleaned else None,
            "positioning": positioning,
            "open_interest": oi,
            "records": cleaned[:limit],
            "note": (
                "percentile = where the latest net position sits within the history window (0 = most short, "
                "100 = most long). Readings above ~90 or below ~10 are crowded extremes."
            ),
        }

    return {"query": market_query, "report_type": report_type, "market": None, "records": []}
