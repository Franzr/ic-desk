from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import yfinance as yf


def fetch_market_snapshot(symbol: str) -> dict[str, Any]:
    """Fetch a clean factual market snapshot for a stock, commodity future, or FX pair."""
    ticker = yf.Ticker(symbol)
    info = ticker.info or {}
    hist = ticker.history(period="1y")

    latest_close = float(hist["Close"].iloc[-1]) if not hist.empty else info.get("regularMarketPrice")
    pct_1m = None
    pct_3m = None
    pct_1y = None

    if len(hist) >= 22:
        pct_1m = round(((hist["Close"].iloc[-1] / hist["Close"].iloc[-22]) - 1.0) * 100.0, 2)
    if len(hist) >= 64:
        pct_3m = round(((hist["Close"].iloc[-1] / hist["Close"].iloc[-64]) - 1.0) * 100.0, 2)
    if len(hist) >= 2:
        pct_1y = round(((hist["Close"].iloc[-1] / hist["Close"].iloc[0]) - 1.0) * 100.0, 2)

    return {
        "symbol": symbol,
        "name": info.get("longName") or info.get("shortName") or symbol,
        "quote_type": info.get("quoteType"),
        "currency": info.get("currency"),
        "sector": info.get("sector"),
        "industry": info.get("industry"),
        "price": round(latest_close, 4) if isinstance(latest_close, (int, float)) else None,
        "52w_low": info.get("fiftyTwoWeekLow"),
        "52w_high": info.get("fiftyTwoWeekHigh"),
        "return_1m_pct": pct_1m,
        "return_3m_pct": pct_3m,
        "return_1y_pct": pct_1y,
        "market_cap": info.get("marketCap"),
        "trailing_pe": info.get("trailingPE"),
        "forward_pe": info.get("forwardPE"),
        "price_to_sales": info.get("priceToSalesTrailing12Months"),
        "gross_margins": info.get("grossMargins"),
        "operating_margins": info.get("operatingMargins"),
        "revenue_growth": info.get("revenueGrowth"),
        "earnings_growth": info.get("earningsGrowth"),
        "dividend_yield": info.get("dividendYield"),
        "short_interest": {
            "shares_short": info.get("sharesShort"),
            "shares_short_prior_month": info.get("sharesShortPriorMonth"),
            "short_ratio_days_to_cover": info.get("shortRatio"),
            "short_pct_of_float": info.get("shortPercentOfFloat"),
            "date_short_interest": info.get("dateShortInterest"),
        },
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
