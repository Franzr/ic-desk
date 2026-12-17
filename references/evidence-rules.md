# IC Desk Evidence Rules (all research skills)

These rules apply to every memo the desk writes: Bull Case, Bear Case, IC Decision, Weekly Portfolio Review, Market Radar briefing and Smart Money studies.

## 0. Setup and paths
- `ic-desk doctor` prints where this user's IC Desk lives: `paths.reports`, `paths.config`, `paths.library` (written `<reports>`, `<config>`, `<library>` in the skills). Each user has their own home (default `~/.ic-desk`, or `$IC_DESK_HOME`, or a repository checkout used in place).
- If `ic-desk` is missing, the SEC contact is unset, or the 13F store is empty, use the `ic-desk-setup` skill before researching.
- Never edit `<config>/portfolio.yaml` or `<config>/funds.yaml` unless the user asked for that change.

## 1. The dossier is the shared fact base
- Start from the asset's dossier: `ic-desk dossier <asset> --save` writes `<reports>/<YYYY-MM-DD>/<asset>-dossier.md`.
- Reuse a dossier from the last 7 days; otherwise rebuild it. Rebuild after recording new voices so other agents see them.
- Use the dossier's numbers as written (price, 13F flows, insider totals, COT percentiles). If you refresh a number, say which source and date you used.
- Bull and Bear memos must quote the same figures for the same facts. Disagree about meaning, never about data.

## 2. Every number and claim needs a dated source
- Each numerical claim (growth, margins, multiples, flows, positioning, rate differentials) comes from the dossier, an `ic-desk` command, a filing, or a cited web source with its date and link.
- No source means no claim. Write "not found" rather than estimating.
- Projections are labelled as projections, with their author (company guidance, a named analyst, the IC's own scenario).

## 3. Data gaps are reported, not filled
- Copy every item under the dossier's **Data gaps** into the memo's Data Gaps section.
- Sources the desk cannot see are **out of scope** unless you actually find and cite them: prime-broker crowding reports (Goldman / Morgan Stanley / JPMorgan prime services are client-only), real-time options flow, hedge funds' short books. Never describe their contents from memory.
- Public sources the tool does not fetch, which you may check on the web and cite: UK FCA and EU national regulators' net short disclosures (>= 0.5% of shares, for European/UK listings), SEC N-PORT fund holdings, company investor-relations material, central-bank statements, agency data (EIA, IEA, USDA, World Gold Council).

## 4. Voices: quote only what is verified
- Record each quote you intend to cite: `ic-desk voices add <ASSET> --speaker "<person>" --org "<firm>" --stance bullish|bearish|neutral|mixed --quote "<exact words>" --url <source> --date YYYY-MM-DD --type letter|interview|conference|podcast|filing|news|social|research`.
- The tool fetches the source and checks the words appear verbatim. Cite quotes with `verified = 1`.
- A quote whose source could not be fetched (paywall) may be cited only labelled **(unverified)**. A quote that failed verification is never cited: re-read the source and correct it, or drop it.
- Excerpts in the dossier's "In their own words" section are verbatim from SEC filings and can be cited with their filing link.
- Do not paraphrase a person into a stronger view than their words support. "Trimmed the position" is not "turned bearish".

## 4b. Research from major firms
- The dossier's **Research from major firms** section shows Street ratings and targets (Yahoo Finance, may lag by weeks), research views already recorded, and **gaps**: tracked firms in `<config>/research_firms.yaml` with nothing on file.
- Fill gaps in this order: (1) the firm's own public research (Goldman Sachs Insights, BlackRock Investment Institute, J.P. Morgan Eye on the Market, Morgan Stanley Ideas, Apollo Daily Spark, Oaktree memos...); (2) press reports of client-only notes, recorded as **reported speech** in `--context`. Most sell-side equity reports are client-only: never describe one you have not seen.
- Record each finding as a voice with `--type research --org "<firm>"` so it is verified and appears under that firm.
- A rating or price target is not a thesis. Quote the reasoning, or say only the rating/target.
- Weigh independent and buy-side views (asset managers, alternatives) separately from sell-side ratings: sell-side ratings skew to "buy".

## 5. Ownership data: read it correctly
- Follow `${CLAUDE_PLUGIN_ROOT}/references/ownership-glossary.md` for statuses, holder categories and 13F limits.
- 13F filings arrive up to 45 days after quarter end and show long US-listed positions only. Always say which quarter you are citing.
- A position that disappeared because the holder withheld it, filed a notice, or has not filed yet is **not a sale**.
- Market makers' and index funds' positions are not views. Weight beats count: one manager with 8% of its book in a name says more than ten index funds.

## 6. Writing
- Plain English for a smart reader who is not a specialist. Explain cause and effect; define any unavoidable jargon once.
- Short paragraphs, tables for comparisons, no hype, no doom.
- Put the date and asset class in the header, and a one-line note: *Research notes for discussion, not investment advice.*
- Save memos under `<reports>/<YYYY-MM-DD>/` with the filename the skill specifies, and list the dossier path in the Sources section.

## 7. Before you save: self-check
- [ ] Every number has a source and date.
- [ ] Every quote is verified, or labelled (unverified).
- [ ] Data gaps copied from the dossier and any you hit yourself.
- [ ] Quarter stated for every 13F claim; no "sale" inferred from withheld or missing filings.
- [ ] Figures match the dossier (or the refresh is explained).
