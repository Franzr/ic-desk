from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from ic_desk.config import (
    add_fund,
    add_letter,
    load_funds,
    load_letters,
    load_web_sources,
    remove_fund,
)
from ic_desk.library import index_local_library, ingest_url, search_library
from ic_desk import __version__
from ic_desk.home import doctor, init_home
from ic_desk.dossier import build_dossier, render_markdown, save_dossier
from ic_desk.market import fetch_market_snapshot
from ic_desk.radar import build_radar, render_radar_markdown, save_radar
from ic_desk.ownership import (
    connect_store,
    discover_players,
    follow_player,
    holders,
    player_profile,
    search_players,
    store_status,
)
from ic_desk.portfolio import (
    load_portfolio,
    monitor_portfolio,
    portfolio_status,
    remove_position,
    upsert_position,
)
from ic_desk.sec_13f import (
    consensus_holdings,
    high_conviction_bets,
    list_synced_funds,
    lookup_position,
    quarterly_movers,
    sync_13f,
)
from ic_desk.sec_filings import fetch_cftc_cot, fetch_form4_summary, fetch_recent_filings
from ic_desk.voices import (
    add_voice,
    filing_mentions,
    list_voices,
    remove_voice,
    stake_filers,
    voice_targets,
)


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, default=str))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ic-desk",
        description="Investment Committee Desk — institutional 13F, library, and market data CLI",
    )
    parser.add_argument("--version", action="version", version=f"ic-desk {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # setup
    p_init = sub.add_parser("init", help="Create your IC Desk home (config, data, library, reports) and set your SEC contact")
    p_init.add_argument("--email", default=None, help="Contact email for SEC EDGAR's required User-Agent")
    p_init.add_argument("--home", default=None, help="Folder to use (default: $IC_DESK_HOME or ~/.ic-desk)")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config files with the defaults")
    sub.add_parser("doctor", help="Show where IC Desk keeps its files and what still needs setting up")

    # sources
    p_src = sub.add_parser("sources", help="Manage tracked 13F funds, letters, and web sources")
    src_sub = p_src.add_subparsers(dest="src_cmd", required=True)
    src_sub.add_parser("list", help="List all configured funds, letters, and web sources")

    p_add_fund = src_sub.add_parser("add-fund", help="Add or update a tracked 13F fund")
    p_add_fund.add_argument("--id", required=True)
    p_add_fund.add_argument("--name", required=True)
    p_add_fund.add_argument("--cik", required=True)
    p_add_fund.add_argument("--manager", default="")
    p_add_fund.add_argument("--style", default="")
    p_add_fund.add_argument("--notes", default="")

    p_rm_fund = src_sub.add_parser("remove-fund", help="Remove a tracked 13F fund by id")
    p_rm_fund.add_argument("id")

    p_add_let = src_sub.add_parser("add-letter", help="Add or update a tracked investor letter URL")
    p_add_let.add_argument("--id", required=True)
    p_add_let.add_argument("--fund", required=True)
    p_add_let.add_argument("--url", required=True)
    p_add_let.add_argument("--author", default="")
    p_add_let.add_argument("--cadence", default="")

    # 13f
    p_13f = sub.add_parser("13f", help="Sync and query SEC EDGAR 13F institutional holdings")
    f13_sub = p_13f.add_subparsers(dest="f13_cmd", required=True)

    p_sync = f13_sub.add_parser("sync", help="Load the SEC bulk 13F data sets (every filer) into the local store")
    p_sync.add_argument("--quarters", type=int, default=4, help="Comparable quarters to load (loads N+1 filing windows)")
    p_sync.add_argument("--windows", type=int, default=None, help="Exact number of 3-month filing windows to load")
    p_sync.add_argument("--force", action="store_true", help="Reload windows that are already loaded")
    p_sync.add_argument("--keep-raw", action="store_true", help="Keep the downloaded zip files in data/raw/")
    p_sync.add_argument("--fund", action="append", help=argparse.SUPPRESS)

    f13_sub.add_parser("status", help="Show loaded 13F data sets, quarters and the comparison period")

    p_lookup = f13_sub.add_parser("lookup", help="Look up fund activity & conviction for a stock/CUSIP")
    p_lookup.add_argument("query", help="Issuer name substring (e.g. 'TAIWAN SEMICONDUCTOR') or CUSIP")
    p_lookup.add_argument("--include-options", action="store_true")

    p_f13_funds = f13_sub.add_parser("funds", help="Summarize all synced 13F funds and their top holdings")
    p_f13_funds.add_argument("--top", type=int, default=5)
    p_f13_funds.add_argument("--include-options", action="store_true")

    p_overlap = f13_sub.add_parser("overlap", help="Find common holdings owned across multiple tracked funds")
    p_overlap.add_argument("--min-funds", type=int, default=2)
    p_overlap.add_argument("--limit", type=int, default=20)
    p_overlap.add_argument("--exclude-quants", action="store_true", help="Exclude quant, pod-shop and market-maker funds (per funds.yaml style)")
    p_overlap.add_argument("--include-options", action="store_true")

    p_movers = f13_sub.add_parser("movers", help="Find assets bought or sold by the most tracked funds last quarter")
    p_movers.add_argument("--direction", choices=["bought", "sold"], default="bought")
    p_movers.add_argument("--min-funds", type=int, default=2)
    p_movers.add_argument("--limit", type=int, default=20)
    p_movers.add_argument("--exclude-quants", action="store_true", help="Exclude quant, pod-shop and market-maker funds (per funds.yaml style)")
    p_movers.add_argument("--include-options", action="store_true")

    p_topbets = f13_sub.add_parser("top-bets", help="List concentrated high-conviction bets (>= min weight %) across funds")
    p_topbets.add_argument("--min-weight", type=float, default=5.0)
    p_topbets.add_argument("--include-quants", action="store_true")
    p_topbets.add_argument("--include-options", action="store_true")

    # holders (asset-first ownership)
    p_hold = sub.add_parser(
        "holders",
        help="Every 13F holder of a security: top holders, conviction, buyers, sellers, new, exits, options",
    )
    p_hold.add_argument("query", help="Ticker (TSM), CUSIP (874039100) or issuer name (\"TAIWAN SEMICONDUCTOR\")")
    p_hold.add_argument("--period", default=None, help="Quarter end to analyse (YYYY-MM-DD); default latest complete")
    p_hold.add_argument("--limit", type=int, default=15)
    p_hold.add_argument("--min-weight", type=float, default=2.0, help="Min portfolio weight %% for conviction holders")
    p_hold.add_argument("--min-book", type=float, default=250e6, help="Min filer book size in USD for conviction/new/exit lists")
    p_hold.add_argument("--include-passive", action="store_true", help="Include index/broad and market-maker filers in flow lists")
    p_hold.add_argument("--no-openfigi", action="store_true", help="Resolve tickers by name only (offline)")

    # players (filer-first)
    p_pl = sub.add_parser("players", help="Find, profile, follow and discover 13F filers (big players)")
    pl_sub = p_pl.add_subparsers(dest="pl_cmd", required=True)
    p_pl_search = pl_sub.add_parser("search", help="Find 13F filers by name")
    p_pl_search.add_argument("text")
    p_pl_search.add_argument("--limit", type=int, default=20)
    p_pl_show = pl_sub.add_parser("show", help="Profile a filer: book history, style, top holdings, latest moves")
    p_pl_show.add_argument("query", help="CIK or name")
    p_pl_show.add_argument("--top", type=int, default=15)
    p_pl_show.add_argument("--changes", type=int, default=10)
    p_pl_show.add_argument("--period", default=None)
    p_pl_follow = pl_sub.add_parser("follow", help="Add a filer (by CIK) to config/funds.yaml")
    p_pl_follow.add_argument("cik")
    p_pl_follow.add_argument("--id", dest="fund_id", default=None)
    p_pl_follow.add_argument("--style", default=None)
    p_pl_follow.add_argument("--notes", default="")
    p_pl_disc = pl_sub.add_parser(
        "discover", help="Market-wide scan: new concentrated bets, big adds, crowded new buys, new large filers"
    )
    p_pl_disc.add_argument("--period", default=None)
    p_pl_disc.add_argument("--min-book", type=float, default=250e6)
    p_pl_disc.add_argument("--min-weight", type=float, default=5.0)
    p_pl_disc.add_argument("--min-add-pp", type=float, default=3.0)
    p_pl_disc.add_argument("--limit", type=int, default=25)
    p_pl_disc.add_argument("--unknown-only", action="store_true", help="Hide funds already in funds.yaml")
    p_pl_disc.add_argument("--include-etfs", action="store_true")

    # dossier
    p_dos = sub.add_parser(
        "dossier",
        help="One fact pack for an asset: market, 13F ownership, insiders, 5%% holders, filings, voices, COT, proxies",
    )
    p_dos.add_argument("query", help="Stock/ETF ticker (TSM) or configured asset (gold, copper, USDJPY, bitcoin...)")
    p_dos.add_argument("--days", type=int, default=90, help="Lookback for filings and insider trades (default 90)")
    p_dos.add_argument("--voices-days", type=int, default=365, help="Lookback for filing excerpts (default 365)")
    p_dos.add_argument("--max-voice-docs", type=int, default=8)
    p_dos.add_argument("--no-filing-voices", action="store_true", help="Skip EDGAR fund-report/activist excerpts")
    p_dos.add_argument("--alias", action="append", default=[], help="Extra company name/abbreviation to match (e.g. TSMC)")
    p_dos.add_argument("--no-openfigi", action="store_true")
    p_dos.add_argument("--save", action="store_true", help="Write reports/<date>/<asset>-dossier.md and .json")
    p_dos.add_argument("--format", choices=["json", "md"], default="json")

    # radar
    p_rad = sub.add_parser(
        "radar",
        help="Weekly market-wide scan: activist 13Ds, new 5%% stakes, insider buying, COT extremes, tracked funds, 13F",
    )
    p_rad.add_argument("--days", type=int, default=7)
    p_rad.add_argument("--max-form4", type=int, default=600, help="Max Form 4 filings to parse for insider buying")
    p_rad.add_argument("--only", default="", help="Comma list of sections: stakes,insiders,cot,players,13f,voices")
    p_rad.add_argument("--save", action="store_true", help="Write reports/<date>/market-radar.md and .json")
    p_rad.add_argument("--format", choices=["json", "md"], default="json")

    # research
    p_res = sub.add_parser("research", help="Research from major firms: Street ratings/targets, recorded views, coverage gaps")
    res_sub = p_res.add_subparsers(dest="res_cmd", required=True)
    p_res_f = res_sub.add_parser("firms", help="List tracked research firms (config/research_firms.yaml)")
    p_res_f.add_argument("--category", default=None, help="sell_side, asset_manager, alternatives, independent, crypto, official")
    p_res_s = res_sub.add_parser("street", help="Latest rating and price target per broker for a stock (Yahoo Finance)")
    p_res_s.add_argument("ticker")
    p_res_s.add_argument("--days", type=int, default=365)
    p_res_c = res_sub.add_parser("coverage", help="Per tracked firm: rating, recorded research views, and searches for gaps")
    p_res_c.add_argument("asset", help="Ticker or configured asset (gold, bitcoin...)")
    p_res_c.add_argument("--max-priority", type=int, default=2)

    # voices
    p_v = sub.add_parser("voices", help="What big players are saying: targets, filing excerpts, verified quotes")
    v_sub = p_v.add_subparsers(dest="v_cmd", required=True)
    p_vt = v_sub.add_parser("targets", help="Whose commentary to look for (from 13F holders), with search queries")
    p_vt.add_argument("ticker")
    p_vt.add_argument("--max", type=int, default=15)
    p_vt.add_argument("--min-book", type=float, default=1e9)
    p_vf = v_sub.add_parser("filings", help="Verbatim excerpts from fund reports, activist 13Ds and proxy letters")
    p_vf.add_argument("company", help="Company name as written in filings (e.g. \"Taiwan Semiconductor\")")
    p_vf.add_argument("--alias", action="append", default=[], help="Extra pattern to match (e.g. TSMC)")
    p_vf.add_argument("--days", type=int, default=365)
    p_vf.add_argument("--max-docs", type=int, default=8)
    p_vs = v_sub.add_parser("stakes", help="Who filed 13D/13G (5%%+) on the company")
    p_vs.add_argument("company")
    p_vs.add_argument("--cik", default=None, help="Company CIK, to drop filings about other companies")
    p_vs.add_argument("--days", type=int, default=400)
    p_va = v_sub.add_parser("add", help="Record a quote; the source is fetched to check the quote is verbatim")
    p_va.add_argument("asset", help="Ticker or asset id (TSM, GOLD...)")
    p_va.add_argument("--quote", required=True, help="Exact words. Use ... between non-adjacent fragments")
    p_va.add_argument("--speaker", default="")
    p_va.add_argument("--org", default="")
    p_va.add_argument("--role", default="")
    p_va.add_argument("--cik", default="")
    p_va.add_argument("--stance", required=True, choices=["bullish", "bearish", "neutral", "mixed"])
    p_va.add_argument("--url", default="", help="Source URL (web page or PDF)")
    p_va.add_argument("--date", default="", help="Publication date YYYY-MM-DD")
    p_va.add_argument("--type", dest="source_type", default="other",
                      choices=["letter", "interview", "conference", "podcast", "filing", "news", "social", "research", "other"])
    p_va.add_argument("--title", default="", help="Source title")
    p_va.add_argument("--context", default="", help="One-line paraphrase of the surrounding argument")
    p_va.add_argument("--no-verify", action="store_true", help="Skip fetching the source (recorded as unchecked)")
    p_vl = v_sub.add_parser("list", help="List recorded voices")
    p_vl.add_argument("asset", nargs="?", default=None)
    p_vl.add_argument("--since", default=None)
    p_vl.add_argument("--stance", default=None)
    p_vl.add_argument("--verified-only", action="store_true")
    p_vr = v_sub.add_parser("remove", help="Delete a recorded voice by id")
    p_vr.add_argument("id", type=int)

    # library
    p_lib = sub.add_parser("library", help="Index and search local PDFs/notes and fund letters")
    lib_sub = p_lib.add_subparsers(dest="lib_cmd", required=True)
    lib_sub.add_parser("sync", help="Index all files in library/")

    p_ingest = lib_sub.add_parser("ingest-url", help="Fetch and index a public letter/article URL")
    p_ingest.add_argument("url")
    p_ingest.add_argument("--title", default="")
    p_ingest.add_argument("--fund", default="")
    p_ingest.add_argument("--date", default="")

    p_search = lib_sub.add_parser("search", help="Full-text search across indexed library documents")
    p_search.add_argument("query")
    p_search.add_argument("--limit", type=int, default=8)
    p_search.add_argument("--raw", action="store_true", help="Pass the query to SQLite FTS5 unescaped (advanced syntax)")

    # market
    p_mkt = sub.add_parser("market", help="Fetch factual market snapshot (stock, commodity, FX + FINRA short interest)")
    p_mkt.add_argument("symbol", help="Yahoo Finance symbol (e.g. TSM, HG=F, CL=F, JPY=X)")

    # filings
    p_fil = sub.add_parser("filings", help="Fetch highest-priority SEC filings (Form 4, 13D/13G, 8-K, 10-K/Q/20-F, N-PORT, SHO) & CFTC COT")
    fil_sub = p_fil.add_subparsers(dest="fil_cmd", required=True)

    p_fil_recent = fil_sub.add_parser("recent", help="List recent high-priority SEC EDGAR filings for a ticker or CIK")
    p_fil_recent.add_argument("symbol", help="Ticker (e.g. TSM, NVDA) or 10-digit SEC CIK")
    p_fil_recent.add_argument("--forms", default="", help="Comma-separated form types (e.g. '4,SC 13D,SC 13G,8-K,10-K,10-Q,20-F')")
    p_fil_recent.add_argument("--limit", type=int, default=25)

    p_fil_f4 = fil_sub.add_parser("form4", help="Parse recent Form 4 insider buying/selling transactions for a ticker or CIK")
    p_fil_f4.add_argument("symbol", help="Ticker (e.g. NVDA, AAPL) or 10-digit SEC CIK")
    p_fil_f4.add_argument("--limit", type=int, default=12)

    p_fil_cot = fil_sub.add_parser("cot", help="Fetch latest CFTC Commitment of Traders (COT) positioning for a commodity or FX market")
    p_fil_cot.add_argument("query", help="Market keyword (e.g. COPPER, CRUDE OIL, GOLD, JAPANESE YEN, EURO FX)")
    p_fil_cot.add_argument("--type", dest="report_type", choices=["auto", "commodity", "financial"], default="auto")
    p_fil_cot.add_argument("--limit", type=int, default=8)

    # portfolio
    p_port = sub.add_parser("portfolio", help="Manage current holdings, watchlist, and live P&L/trigger status")
    port_sub = p_port.add_subparsers(dest="port_cmd", required=True)
    port_sub.add_parser("list", help="List raw portfolio holdings and watchlist from config/portfolio.yaml")
    port_sub.add_parser("status", help="Fetch live prices, unrealized P&L, asset-class weights, and price triggers")

    p_pset = port_sub.add_parser("set", help="Add or update a holding or watchlist entry")
    p_pset.add_argument("symbol", help="Ticker / Yahoo Finance symbol (e.g. AAPL, HG=F, JPY=X)")
    p_pset.add_argument("--name", default=None)
    p_pset.add_argument(
        "--asset-class", choices=["stock", "etf", "commodity", "fx", "crypto", "index", "rates"], default=None
    )
    p_pset.add_argument("--status", choices=["CORE", "STARTER", "WATCHLIST"], default=None)
    p_pset.add_argument("--quantity", type=float, default=None)
    p_pset.add_argument("--avg-cost", type=float, default=None)
    p_pset.add_argument("--entry-date", default=None)
    p_pset.add_argument("--target-weight", type=float, default=None)
    p_pset.add_argument("--memo", default=None, help="Path to linked IC Decision Memo")
    p_pset.add_argument("--issuer", default=None, help="CUSIP or issuer substring for 13F lookup")
    p_pset.add_argument("--cot-market", default=None, help="CFTC COT keyword for commodities/FX")
    p_pset.add_argument("--buy-below", type=float, default=None)
    p_pset.add_argument("--stop-below", type=float, default=None)
    p_pset.add_argument("--sell-above", type=float, default=None)
    p_pset.add_argument("--tripwire", action="append", default=None, help="Qualitative tripwire (repeatable)")
    p_pset.add_argument("--notes", default=None)

    p_prm = port_sub.add_parser("remove", help="Remove a symbol from config/portfolio.yaml")
    p_prm.add_argument("symbol")

    # monitor
    p_mon = sub.add_parser("monitor", help="Run event, filing, COT, and tripwire radar across the portfolio")
    p_mon.add_argument("--days", type=int, default=7, help="Lookback window in days for new filings (default: 7)")
    p_mon.add_argument("--symbol", default=None, help="Optional single symbol to monitor")

    return parser


def main(argv: list[str] | None = None) -> None:
    from ic_desk.ownership import OwnershipDataMissing

    try:
        _main(argv)
    except OwnershipDataMissing as exc:
        _print_json({"error": str(exc)})
        sys.exit(2)


def _main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "init":
        from pathlib import Path

        email = args.email
        if email is None and sys.stdin.isatty():
            email = input("Email for SEC EDGAR's User-Agent (required by the SEC): ").strip() or None
        _print_json(init_home(Path(args.home) if args.home else None, email=email, force=args.force))
        return
    if args.command == "doctor":
        _print_json(doctor())
        return

    if args.command == "sources":
        if args.src_cmd == "list":
            _, funds = load_funds()
            _print_json(
                {
                    "funds": funds,
                    "letters": load_letters(),
                    "web_sources": load_web_sources(),
                }
            )
        elif args.src_cmd == "add-fund":
            entry = add_fund(
                fund_id=args.id,
                name=args.name,
                cik=args.cik,
                manager=args.manager,
                style=args.style,
                notes=args.notes,
            )
            _print_json({"added": entry})
        elif args.src_cmd == "remove-fund":
            removed = remove_fund(args.id)
            _print_json({"removed": removed, "id": args.id})
        elif args.src_cmd == "add-letter":
            entry = add_letter(
                letter_id=args.id,
                fund=args.fund,
                url=args.url,
                author=args.author,
                cadence=args.cadence,
            )
            _print_json({"added": entry})

    elif args.command == "13f":
        if args.f13_cmd == "sync":
            _print_json(
                sync_13f(
                    quarters=args.quarters,
                    fund_ids=args.fund,
                    windows=args.windows,
                    force=args.force,
                    keep_raw=args.keep_raw,
                )
            )
        elif args.f13_cmd == "status":
            conn = connect_store(read_only=True)
            try:
                _print_json(store_status(conn))
            finally:
                conn.close()
        elif args.f13_cmd == "lookup":
            _print_json(lookup_position(args.query, include_options=args.include_options))
        elif args.f13_cmd == "funds":
            _print_json(list_synced_funds(top_n=args.top, include_options=args.include_options))
        elif args.f13_cmd == "overlap":
            _print_json(
                consensus_holdings(
                    min_funds=args.min_funds,
                    limit=args.limit,
                    include_options=args.include_options,
                    exclude_quants=args.exclude_quants,
                )
            )
        elif args.f13_cmd == "movers":
            _print_json(
                quarterly_movers(
                    direction=args.direction,
                    min_funds=args.min_funds,
                    limit=args.limit,
                    include_options=args.include_options,
                    exclude_quants=args.exclude_quants,
                )
            )
        elif args.f13_cmd == "top-bets":
            _print_json(
                high_conviction_bets(
                    min_weight_pct=args.min_weight,
                    exclude_quants=not args.include_quants,
                    include_options=args.include_options,
                )
            )

    elif args.command == "holders":
        _print_json(
            holders(
                args.query,
                period=args.period,
                limit=args.limit,
                min_weight=args.min_weight,
                min_book=args.min_book,
                include_passive=args.include_passive,
                use_openfigi=not args.no_openfigi,
            )
        )

    elif args.command == "players":
        if args.pl_cmd == "search":
            _print_json(search_players(args.text, limit=args.limit))
        elif args.pl_cmd == "show":
            _print_json(player_profile(args.query, top=args.top, changes=args.changes, period=args.period))
        elif args.pl_cmd == "follow":
            _print_json(follow_player(args.cik, fund_id=args.fund_id, style=args.style, notes=args.notes))
        elif args.pl_cmd == "discover":
            _print_json(
                discover_players(
                    period=args.period,
                    min_book=args.min_book,
                    min_weight=args.min_weight,
                    min_add_pp=args.min_add_pp,
                    limit=args.limit,
                    unknown_only=args.unknown_only,
                    include_etfs=args.include_etfs,
                )
            )

    elif args.command == "dossier":
        d = build_dossier(
            args.query,
            days=args.days,
            voices_days=args.voices_days,
            max_voice_docs=args.max_voice_docs,
            filing_voices=not args.no_filing_voices,
            aliases=args.alias,
            use_openfigi=not args.no_openfigi,
        )
        if args.save:
            d["saved_to"] = save_dossier(d)
        if args.format == "md":
            print(render_markdown(d))
        elif args.save:
            _print_json({"saved_to": d["saved_to"], "data_gaps": d["data_gaps"], "next_steps": d["next_steps"]})
        else:
            _print_json(d)

    elif args.command == "radar":
        only = {x.strip() for x in args.only.split(",") if x.strip()} or None
        r = build_radar(days=args.days, max_form4=args.max_form4, sections=only)
        if args.save:
            r["saved_to"] = save_radar(r)
        if args.format == "md":
            print(render_radar_markdown(r))
        elif args.save:
            _print_json({"saved_to": r["saved_to"], "portfolio_hits": r["portfolio_hits"], "data_gaps": r["data_gaps"]})
        else:
            _print_json(r)

    elif args.command == "research":
        from ic_desk.research import load_firms, research_coverage, street_view

        if args.res_cmd == "firms":
            firms = load_firms()
            if args.category:
                firms = [f for f in firms if f.get("category") == args.category]
            _print_json(firms)
        elif args.res_cmd == "street":
            _print_json(street_view(args.ticker.upper(), days=args.days))
        elif args.res_cmd == "coverage":
            from ic_desk.assets import match_asset
            from ic_desk.voices import company_search_name

            asset = match_asset(args.asset)
            if asset:
                key, cls, company, street = asset["id"].upper(), asset.get("asset_class", "commodity"), asset.get("name", ""), None
            else:
                from ic_desk.ownership import _sec_tickers

                key, cls = args.asset.upper(), "stock"
                company = company_search_name((_sec_tickers().get(key) or {}).get("title") or key)
                street = street_view(key)
            # Same firm selection as the dossier (sector tags add tech/AI/energy specialists).
            from ic_desk.dossier import _SECTOR_TAGS

            tags: set[str] = set()
            if cls == "stock":
                try:
                    snap = fetch_market_snapshot(key)
                    tags = set(_SECTOR_TAGS.get(str(snap.get("sector") or "").lower(), set()))
                    if "semiconductor" in str(snap.get("industry") or "").lower():
                        tags.add("semis")
                except Exception:  # noqa: BLE001
                    pass
            _print_json(
                research_coverage(
                    asset_key=key, asset_class=cls, company=company, ticker=None,
                    voices=list_voices(key, limit=500), street=street, extra_tags=tags,
                    max_priority=args.max_priority,
                )
            )

    elif args.command == "voices":
        if args.v_cmd == "targets":
            from ic_desk.ownership import _sec_tickers
            from ic_desk.voices import company_search_name

            h = holders(args.ticker, limit=25)
            title = (_sec_tickers().get(args.ticker.upper()) or {}).get("title") or args.ticker
            _print_json(
                voice_targets(
                    h, ticker=args.ticker.upper(), company=company_search_name(title),
                    max_targets=args.max, min_book=args.min_book,
                )
            )
        elif args.v_cmd == "filings":
            import re as _re

            pats = [_re.escape(args.company)] + [_re.escape(a) for a in args.alias]
            _print_json(filing_mentions(args.company, patterns=pats, days=args.days, max_docs=args.max_docs))
        elif args.v_cmd == "stakes":
            _print_json(stake_filers(args.company, subject_cik=args.cik, days=args.days))
        elif args.v_cmd == "add":
            _print_json(
                add_voice(
                    args.asset, quote=args.quote, speaker=args.speaker, organization=args.org, role=args.role,
                    cik=args.cik, stance=args.stance, source_url=args.url, published_date=args.date,
                    source_type=args.source_type, source_title=args.title, context=args.context,
                    verify=not args.no_verify,
                )
            )
        elif args.v_cmd == "list":
            _print_json(list_voices(args.asset, since=args.since, stance=args.stance, verified_only=args.verified_only))
        elif args.v_cmd == "remove":
            _print_json({"removed": remove_voice(args.id), "id": args.id})

    elif args.command == "library":
        if args.lib_cmd == "sync":
            _print_json(index_local_library())
        elif args.lib_cmd == "ingest-url":
            _print_json(
                ingest_url(
                    url=args.url,
                    title=args.title,
                    fund=args.fund,
                    published_date=args.date,
                )
            )
        elif args.lib_cmd == "search":
            _print_json(search_library(args.query, limit=args.limit, raw=args.raw))

    elif args.command == "market":
        _print_json(fetch_market_snapshot(args.symbol))

    elif args.command == "filings":
        if args.fil_cmd == "recent":
            forms = [f.strip() for f in args.forms.split(",") if f.strip()] if args.forms else None
            _print_json(fetch_recent_filings(args.symbol, forms=forms, limit=args.limit))
        elif args.fil_cmd == "form4":
            _print_json(fetch_form4_summary(args.symbol, limit=args.limit))
        elif args.fil_cmd == "cot":
            _print_json(fetch_cftc_cot(args.query, report_type=args.report_type, limit=args.limit))

    elif args.command == "portfolio":
        if args.port_cmd == "list":
            _print_json(load_portfolio())
        elif args.port_cmd == "status":
            _print_json(portfolio_status())
        elif args.port_cmd == "set":
            entry = upsert_position(
                args.symbol,
                name=args.name,
                asset_class=args.asset_class,
                status=args.status,
                quantity=args.quantity,
                avg_cost=args.avg_cost,
                entry_date=args.entry_date,
                target_weight_pct=args.target_weight,
                memo_path=args.memo,
                issuer_query=args.issuer,
                cot_market=args.cot_market,
                buy_below=args.buy_below,
                stop_below=args.stop_below,
                sell_above=args.sell_above,
                tripwires=args.tripwire,
                notes=args.notes,
            )
            _print_json({"saved": entry})
        elif args.port_cmd == "remove":
            removed = remove_position(args.symbol)
            _print_json({"removed": removed, "symbol": args.symbol.upper()})

    elif args.command == "monitor":
        _print_json(monitor_portfolio(days=args.days, symbol=args.symbol))


if __name__ == "__main__":
    main(sys.argv[1:])
