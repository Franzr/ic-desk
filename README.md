# IC Desk — Investment Committee research for Claude Code

Institutional-style research on any **stock, ETF, commodity, currency, crypto asset, index or rates market**. It answers three questions:

1. **What is the best evidence-based view of this asset?** Bull Case, Bear Case and an IC Decision (verdict, scenarios, sizing, tripwires), all argued from one shared fact pack.
2. **Who owns it, and who has been buying or selling?** SEC 13F data for ~9,000 institutions (not just a watchlist of famous funds), insiders (Form 4), 5%+ holders and activists (13D/13G), and CFTC futures positioning.
3. **What are the big players — including ones you don't know yet — doing and saying?** Discovery of new concentrated bets, a weekly market radar, and quotes from managers recorded with their source and checked word for word.

It is a Claude Code plugin (8 skills) plus a Python command-line tool, `ic-desk`, that fetches and cleans the data. Everything runs on your machine with free public data: SEC EDGAR, CFTC, Yahoo Finance, OpenFIGI.

*Research notes for discussion, not investment advice.*

## Install (Claude Code)

**Requirements:** Claude Code, about 1.5 GB of free disk space, and an email address for SEC EDGAR (the SEC requires automated clients to identify themselves). The setup skill installs [uv](https://docs.astral.sh/uv/) if you don't have it (it asks first).

1. Add the marketplace and install the plugin (in Claude Code):
   ```
   /plugin marketplace add Franzr/ic-desk
   /plugin install ic-desk@ic-desk
   ```
   On recent Claude Code versions one line also works: `/plugin install ic-desk --marketplace Franzr/ic-desk`.
   Or, from a local copy of this folder: `/plugin marketplace add /path/to/ic-desk`, then the same install line.
2. Ask Claude: **"Set up IC Desk."** The `ic-desk-setup` skill will, asking before each step:
   - install the `ic-desk` tool from the plugin's own source (`uv tool install`);
   - create your IC Desk home at `~/.ic-desk` (or `$IC_DESK_HOME`) and set your SEC contact email;
   - download the SEC 13F data (~550 MB; repeat each quarter with `ic-desk 13f sync`).
3. Try:
   - *"Full IC on TSMC"* · *"Give me the best possible view of copper"* → `ic-memo`
   - *"What did the big players do this week?"* → `market-radar`
   - *"What are Druckenmiller and Tepper buying? Who are the new big buyers I don't follow?"* → `smart-money-intel`
   - *"Bull case on NVDA"* · *"Bear case on USD/JPY"* · *"Synthesize bull vs bear on gold"*
   - *"Add AAPL to my watchlist"* · *"Weekly review of my portfolio"* → `portfolio-monitor`

**Updating:** `/plugin update ic-desk`, then ask Claude to "update IC Desk" (reinstalls the tool from the new plugin version). Your home folder is never overwritten.

## Where your files live

`ic-desk doctor` prints the paths and anything still to set up. The home folder is chosen in this order:
1. `$IC_DESK_HOME`;
2. a folder at or above the current directory that contains `config/funds.yaml` (a copy of this repository used in place);
3. `~/.ic-desk`.

| Folder | Contents |
|---|---|
| `config/` | `funds.yaml` (tracked funds), `assets.yaml` (commodities/FX/crypto mapping), `portfolio.yaml`, `letters.yaml`, `web_sources.yaml` |
| `data/` | `ownership.duckdb` (13F store, ~1 GB), `research.db` (library and recorded voices), caches |
| `reports/<date>/` | dossiers, memos, radar reports |
| `library/` | your PDFs and notes (`ic-desk library sync`) |

## Developing / using this repository in place

```bash
uv sync                                   # dev environment (pytest included)
uv run pytest                             # 35 tests, no network
uv tool install --editable .              # put `ic-desk` on your PATH, running this checkout's code
claude --plugin-dir .                     # start Claude Code with the skills loaded from this folder
claude plugin validate .                  # check the plugin and marketplace manifests
```

When you work inside this folder, the repository itself is your IC Desk home (`config/`, `data/`, `reports/`, `library/` here); those folders are git-ignored so your portfolio and research are never shared. Before sharing, run `claude plugin validate .` and bump the version in `pyproject.toml`, `src/ic_desk/__init__.py`, `.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json`.

## Ownership Engine (all 13F filers)

`ic-desk 13f sync` loads the SEC's quarterly bulk Form 13F data sets into `data/ownership.duckdb`, so ownership is analysed asset-first across ~9,000 institutions per quarter instead of a hand-picked list. The engine:
- compares the same two calendar quarters for every filer (latest complete quarter vs. the one before);
- applies 13F-HR/A restatements and adds "new holdings" amendments;
- follows 13F-NT notices to the manager that reports the holdings (e.g. Pershing Square L.P. → Pershing Square Inc.);
- flags confidential treatment (e.g. Norges Bank) so withheld holdings are never mistaken for sales;
- repairs values reported in thousands (or 1000x too high), share counts in the wrong units, and stock splits;
- measures weights against each filer's long book, excluding option notional;
- infers each filer's category from its footprint (index/broad, quant/high-turnover, market-maker/options, diversified, concentrated, active). Tracked funds keep the category set in `funds.yaml`.

Tickers are resolved to CUSIPs with SEC's ticker list plus OpenFIGI (free, no key; results cached). Pass a CUSIP or `--no-openfigi` to stay offline.

## Asset Dossier & Voices

`ic-desk dossier <asset> --save` writes `reports/<date>/<asset>-dossier.md` (and `.json`): the shared fact pack the Bull, Bear and IC Synthesis agents argue from. Each section is fetched independently; failures are listed under **Data gaps** instead of being guessed.

- **Stocks/ETFs:** market & valuation, all-filer 13F ownership map, Form 4 insiders (pre-planned 10b5-1 vs discretionary sales), 13D/13G 5%+ holders (and the company's own 5%+ stakes in others), recent material filings, voices, voice targets, research from major firms (Street ratings and targets, recorded firm views, coverage gaps), library hits.
- **Commodities, FX, crypto, indices, rates** (`config/assets.yaml`): price, CFTC Commitments of Traders for the main contract with 3-year percentiles and z-scores, and 13F holders of proxy ETFs/stocks.

**Voices** answer "what are the big players saying?":
- `voices filings` searches EDGAR full text for fund shareholder reports (N-CSR/N-CSRS), activist 13Ds and proxy letters, and returns verbatim prose excerpts (holdings tables and leveraged/option-income ETF boilerplate are filtered out).
- `voices targets` picks whose commentary matters (tracked funds, conviction holders, biggest buyers/sellers, new positions, exits; index funds and market makers skipped) and suggests searches.
- `voices add` records a quote with speaker, date, stance and source; the source is fetched and the quote must appear verbatim (`verified` = 1 found, 0 not found, null couldn't fetch). Stored in `data/research.db`.

## Managing Your Data & Sources

Everything personal lives in your IC Desk home (`ic-desk doctor` shows where): human-editable YAML under `config/`, a drop-in `library/`, `reports/` and `data/`. Defaults ship in `src/ic_desk/defaults/` and are copied by `ic-desk init`.
- `config/funds.yaml` — Tracked 13F institutional managers (SEC CIKs)
- `config/letters.yaml` — Recurring fund letters & macro memos (Bridgewater, Oaktree, Pershing Square, etc.)
- `config/web_sources.yaml` — Preferred web sources & publications by asset class (stock, commodity, fx)
- `config/assets.yaml` — Commodities, FX, crypto, indices and rates: price symbol, CFTC market, proxy ETFs, who to listen to
- `library/` — Drop any PDFs, earnings transcripts, or private research notes here, then run `ic-desk library sync`

## Skills

| Skill | Use it for | Output |
|---|---|---|
| `ic-desk-setup` | Install/update the tool, set the SEC contact, load 13F data | a working desk (`ic-desk doctor` all green) |
| `ic-memo` | Full IC on one asset, end to end | dossier, bull, bear and IC decision memos |
| `bull-case` / `bear-case` | One side of the argument | `<asset>-bull.md` / `<asset>-bear.md` |
| `ic-synthesis` | Verdict, scenarios, sizing, tripwires; proposes the watchlist entry | `<asset>-ic-decision.md` |
| `market-radar` | Weekly market-wide scan of what big players did | `market-radar.md` + `market-radar-briefing.md` |
| `smart-money-intel` | 13F overlap, consensus buys/sells, investor profiles, discovery | `smart-money-13f-analysis.md` (on request) |
| `portfolio-monitor` | Weekly review of holdings and watchlist | `portfolio-weekly-review.md` |

All skills share the rules in `references/`: `evidence-rules.md` (every number sourced and dated, quotes verified, data gaps reported, no use of non-public data), `ownership-glossary.md` (13F statuses, holder categories, insider and COT interpretation) and `commands.md` (CLI reference).

## Market Radar

`ic-desk radar --save` scans the last 7 days market-wide: activist 13Ds, new 13G stakes by non-index holders, open-market insider buying (clusters and large buys, 10b5-1 plans flagged), CFTC positioning extremes for every asset in `config/assets.yaml`, filings by tracked funds, and the latest 13F quarter's discovery highlights. Anything touching `config/portfolio.yaml` is listed first. Takes about 2–3 minutes; `--only stakes,cot` runs a subset, `--max-form4 1500` widens insider coverage.

## CLI Reference

```bash
ic-desk sources list               # view configured 13F funds, letters, and web sources
ic-desk 13f sync                   # load SEC bulk 13F data sets: every filer, 4 comparable quarters (~550 MB download, ~750 MB store)
ic-desk 13f status                 # loaded quarters, filer counts, comparison period
ic-desk holders TSM                # every 13F holder: conviction, buyers/sellers, new, exits, options, flow by category
ic-desk players discover           # market-wide: new concentrated bets, big adds, most new buyers, new large filers
ic-desk players show "lone pine"   # profile any filer by name or CIK; `players follow <CIK>` adds it to funds.yaml
ic-desk 13f lookup TSM             # tracked funds only: new buys, adds, multi-quarter conviction
ic-desk dossier TSM --alias TSMC --save   # one fact pack: market, ownership, insiders, 5% holders, filings, voices
ic-desk radar --save                 # weekly: activist 13Ds, new 5% stakes, insider buying, COT extremes, tracked funds
ic-desk dossier gold --save        # commodities/FX/crypto/indices: CFTC positioning percentiles + proxy-ETF holders
ic-desk voices targets TSM         # whose commentary to look for, with search queries
ic-desk voices filings "Taiwan Semiconductor" --alias TSMC  # verbatim excerpts from fund reports & activist filings
ic-desk voices add TSM --org "..." --stance bullish --quote "..." --url ...  # record a quote; verified against its source
ic-desk research firms             # the 66 tracked research firms (sell-side, asset managers, alternatives, independents, official)
ic-desk research street TSM        # Street ratings, price targets, upgrades/downgrades (Yahoo Finance)
ic-desk research coverage TSM      # which tracked firms have a recorded view, and searches for the gaps
ic-desk 13f overlap --exclude-quants  # common holdings across fundamental tracked funds
ic-desk 13f movers --direction bought --exclude-quants  # most bought assets last quarter
ic-desk 13f top-bets --min-weight 5   # concentrated high-conviction bets (>=5% weight)
ic-desk library sync               # index local PDFs/notes in library/ and configured letters
ic-desk library search "TSMC"      # full-text search across all indexed letters & memos
ic-desk market TSM                 # factual market, valuation & FINRA short interest snapshot
ic-desk filings recent TSM         # highest-priority SEC filings (Form 4, 13D/13G, 8-K/6-K, 10-K/Q/20-F, N-PORT, SHO)
ic-desk filings form4 NVDA         # parsed Form 4 insider buying & selling transactions
ic-desk filings cot COPPER         # weekly CFTC Commitment of Traders (COT) positioning for commodities & FX
ic-desk portfolio list             # view current holdings & watchlist in config/portfolio.yaml
ic-desk portfolio status           # live valuation, P&L, asset-class weights & price triggers
ic-desk monitor --days 7           # 7-day radar for filings, short interest, 13F/COT & tripwires
```

## License and disclaimer

MIT — see [LICENSE](LICENSE). IC Desk produces research notes for discussion, not investment advice. It uses free public data (SEC EDGAR, CFTC, Yahoo Finance, OpenFIGI); follow each provider's terms, including the SEC's fair-access rules (identify yourself with `ic-desk init --email`, keep request rates low).
