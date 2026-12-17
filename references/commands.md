# ic-desk Command Reference (for agents)

`ic-desk` is installed as a command-line tool (see the `ic-desk-setup` skill). Every command prints JSON unless noted.

| Setup | Command |
|---|---|
| Where files live, what's missing | `doctor` |
| First run / set SEC contact | `init --email you@domain.com` |
| Version | `--version` |

## Start here
| Need | Command |
|---|---|
| Everything about one asset (fact pack) | `dossier <TICKER or ASSET> --save [--alias TSMC]` → `<reports>/<date>/<asset>-dossier.md` |
| What big players did this week, market-wide | `radar --save [--days 7]` → `<reports>/<date>/market-radar.md` |
| Is the 13F store loaded / which quarter | `13f status` (`13f sync` to load or refresh; new SEC data sets appear quarterly) |

Assets without 13F holders (gold, silver, copper, crude_oil, natural_gas, platinum, uranium, corn, soybeans, usd_jpy, eur_usd, gbp_usd, usd_index, usd_mxn, bitcoin, sp500, ust_10y) are configured in `<config>/assets.yaml`; aliases such as `XAU`, `WTI`, `USDJPY`, `BTC` also work.

## Ownership (SEC 13F, all ~9,000 filers)
| Need | Command |
|---|---|
| Every holder of a security, flows, conviction, new, exits, options | `holders <TICKER|CUSIP|NAME> [--min-book 250e6] [--include-passive]` |
| Profile a filer | `players show <CIK|name>` · find one: `players search <name>` |
| Market-wide new concentrated bets, big adds, crowded new buys | `players discover [--unknown-only]` |
| Track a filer | `players follow <CIK>` (edits <config>/funds.yaml — ask the user first) |
| Tracked funds only | `13f lookup <TICKER> --include-options`, `13f overlap --exclude-quants`, `13f movers --direction bought|sold`, `13f top-bets`, `13f funds` |

## Filings, insiders, positioning, market
| Need | Command |
|---|---|
| Recent SEC filings | `filings recent <TICKER> [--forms "8-K,10-Q"]` |
| Insider trades | `filings form4 <TICKER>` |
| CFTC positioning with 3-year percentiles | `filings cot "<MARKET KEYWORD>" [--type commodity|financial]` |
| Price, valuation, short interest | `market <YAHOO SYMBOL>` |

## Research from major firms
| Need | Command |
|---|---|
| Tracked research firms (66: banks, specialists, asset managers, alternatives, crypto, official) | `research firms [--category sell_side]` |
| Latest rating and price target per broker, rating mix, recent changes | `research street <TICKER>` |
| What each tracked firm has said (recorded) and searches for the gaps | `research coverage <TICKER or ASSET>` |

## Voices
| Need | Command |
|---|---|
| Whose commentary to look for, with searches | `voices targets <TICKER>` |
| Verbatim manager/activist excerpts from SEC filings | `voices filings "<Company name>" [--alias TSMC]` |
| Who filed 13D/13G on a company | `voices stakes "<Company name>" --cik <CIK>` |
| Record a quote (verified against its source) | `voices add <ASSET> --speaker ... --org ... --stance ... --quote "..." --url ... --date YYYY-MM-DD --type ...` |
| List / delete | `voices list <ASSET> [--verified-only]` · `voices remove <ID>` |

## Portfolio
| Need | Command |
|---|---|
| Holdings & watchlist | `portfolio list` · live P&L and triggers: `portfolio status` |
| Add or update (ask the user first) | `portfolio set <SYMBOL> --status WATCHLIST|STARTER|CORE --buy-below ... --stop-below ... --sell-above ... --tripwire "..." --memo <path>` |
| 7-day event radar on holdings | `monitor --days 7` |

## Library
`library sync` (index PDFs/notes in `<library>/`) · `library search "<terms>"` · `library ingest-url <URL>`
