# Ownership Glossary: reading 13F, insider, stake and COT data

## Position statuses (`holders`, `13f lookup`, dossier)
Every comparison uses the same two calendar quarters for all filers (latest complete quarter vs the one before).

| Status | Meaning |
|---|---|
| NEW | Filed both quarters; held it now, not before |
| ADDED / TRIMMED | Share count up / down (split-adjusted) |
| UNCHANGED | Same share count |
| EXITED | Filed this quarter and no longer holds it |
| FIRST_SEEN | No filing last quarter to compare with (new filer or late filer) — not a new buy |
| NO_PRIOR_DATA | Last quarter's holdings were withheld — change unknown |
| HOLDINGS_WITHHELD | Filed, but the holdings table was withheld under confidential treatment (e.g. Norges Bank) — **not a sale** |
| EXITED_OR_CONFIDENTIAL | Missing now, but the filer omitted some positions confidentially — may or may not be a sale |
| REPORTED_BY_OTHER | Filed a 13F-NT notice: another manager reports its holdings (see `via`) |
| NO_CURRENT_FILING | Has not filed this quarter (yet) — unknown |

`flow_usd_est` = change in shares x quarter-end price. It ignores trading within the quarter.

## Holder categories
**Configured** (tracked funds in `<config>/funds.yaml`, by `style`):
- **fundamental** — discretionary managers (Berkshire, Pershing Square, Baupost, Appaloosa, Duquesne, Coatue, Third Point, Oaktree, Bridgewater). Primary source for conviction and for "who to listen to".
- **quant** — systematic funds (Renaissance, Two Sigma, D. E. Shaw, AQR). Their changes signal momentum or factor regimes, not a thesis.
- **pod_shop** — multi-manager platforms (Citadel Advisors, Millennium, Point72, Balyasny). Heavy ownership = crowding and sharp earnings-day moves when tight stop-losses trigger.
- **market_maker** — Jane Street, Susquehanna. Their stock and option books hedge client flow; never read them as directional bets.

**Inferred** for every other filer, from its 13F footprint (treat as a hint, check with `ic-desk players show <CIK>`):
- **index_or_broad** — 1,500+ positions, low turnover: index funds, banks, giant asset managers. Mostly mechanical flows.
- **quant_or_high_turnover** — 1,500+ positions, high turnover.
- **market_maker_or_options** — large option books relative to stock holdings.
- **diversified** — 300+ positions, top 10 under 35% of the book.
- **concentrated** — top 10 at least 50% of the book, or 50 positions or fewer. Includes hedge funds and family offices, but also private-equity/venture holders of post-IPO stakes and donor-advised vehicles; check before calling it a market bet.
- **active** — everything in between.
- **holdings_withheld** — this quarter's table was withheld.

## What the data cannot show
- **13F:** long US-listed equities, ADRs, ETFs and listed options only; no short sales, non-US shares, bonds, or cash; up to 45 days late; option rows show the notional value of the underlying shares, not premiums.
- **Some parent companies and subsidiaries both file**, so a holding can appear twice.
- **Weights** are measured against each filer's long 13F book, not its total assets.

## Insiders (Form 4)
- Only **P** (open-market purchase) and **S** (open-market sale) are trading decisions; grants, option exercises and tax withholding are compensation mechanics.
- Sales under a **Rule 10b5-1 plan** were scheduled months ahead and say little about today's view. Discretionary sales and **cluster buying** (2+ insiders buying in the open market) say more.
- Foreign private issuers (20-F/6-K filers such as TSMC) do not file Form 4.

## 5%+ holders
- **13G** = passive holder crossing 5%. **13D** = 5%+ holder that may seek to influence the company (activist). A 13D/A can mean a campaign is escalating, settling or ending — read it.

## Futures positioning (CFTC Commitments of Traders)
- **Commodities:** managed money (hedge funds, CTAs) = speculators; producer/merchant = commercial hedgers; swap dealers = banks intermediating.
- **Financial futures (FX, indices, rates, crypto):** leveraged funds = speculators; asset managers = pensions and mutual funds; dealers = banks.
- **Percentile** = where the latest net position sits in its 3-year range (0 = most short, 100 = most long). Above ~90 or below ~10 is a crowded extreme: fuel for a reversal if the story changes, not a timing signal on its own.
- **FX futures are quoted as the currency vs USD**: net long yen futures is a bet on a *stronger yen* (lower USD/JPY). Check each asset's `cot_note` in `<config>/assets.yaml`.
- Speculators and commercial hedgers at opposite extremes is the classic setup the bear or bull case should address.
