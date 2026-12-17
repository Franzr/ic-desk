---
name: ic-memo
description: >-
  Runs the full Investment Committee workflow on one asset: builds the dossier, researches what
  big players are saying (recording verified quotes), writes the Bull and Bear memos, then the IC
  Decision. Use when the user asks for a full IC on X, a complete analysis, "the best possible view"
  of a stock, commodity, currency, crypto asset or index, or "should I buy X" with no existing memos.
  Produces <reports>/<date>/<asset>-dossier.md, -bull.md, -bear.md and -ic-decision.md.
---

# Full IC Workflow (IC Desk)

You run the desk end to end for one asset. The sub-skills hold the detailed instructions; this skill orders them so every memo argues from the same facts and the same verified voices.

Read first: `${CLAUDE_PLUGIN_ROOT}/references/evidence-rules.md`, `${CLAUDE_PLUGIN_ROOT}/references/ownership-glossary.md`, `${CLAUDE_PLUGIN_ROOT}/references/commands.md`.

Run `ic-desk doctor` once per session. If `ic-desk` is not found or doctor lists fixes, use the `ic-desk-setup` skill first. `<reports>`, `<config>` and `<library>` below mean the folders doctor prints under `paths`.

## 1. Scope (one line to the user)
Name the asset, its class and the ticker/alias you will use (e.g. "TSMC — stock, `TSM --alias TSMC`"; "gold — commodity, `gold`"). If the name is ambiguous (several share classes, an ADR and a local listing), say which you picked.

## 2. Fact pack
1. `ic-desk 13f status` — if the store is empty or a newer SEC quarter is published, run `ic-desk 13f sync` (several minutes; tell the user).
2. `ic-desk dossier <asset> --save [--alias ...]` and read it, including **Data gaps**.

## 3. Voices pass (before either memo)
Both memos must see the same voices, so collect them once:
1. Work through the dossier's **Voice targets** and the asset's "who to listen to" list. Cover both sides: buyers/conviction holders *and* sellers/exits/skeptics.
2. For each, search for recent letters, memos, interviews, conference talks or podcasts that mention the asset or its key driver.
3. Record each usable quote with `ic-desk voices add ...`, stance tagged honestly. Aim for 4–10 recorded quotes across both stances; say so if serious skeptics (or supporters) cannot be found.
4. **Research from major firms:** work through the dossier's research section. For the priority-1 firms in the gaps list (Goldman Sachs, Morgan Stanley, J.P. Morgan, BofA, Citi, UBS, Bernstein, BlackRock Investment Institute, J.P. Morgan Asset Management, Bridgewater, Oaktree, Apollo; for crypto also Fidelity Digital Assets and Bitwise), search their public research and press coverage of their notes, and record findings with `ic-desk voices add <ASSET> --type research --org "<firm>" ...`. Also check press for rating or target changes after the Street data's `data_through` date. Aim for views from at least 6 firms across sell-side, asset managers and alternatives, and say which firms had nothing accessible.
5. Rebuild the dossier: `ic-desk dossier <asset> --save`.

## 4. Bull and Bear memos
- Follow the `bull-case` skill and the `bear-case` skill.
- If your environment can run sub-agents in parallel, run the two memos at the same time, giving each the dossier path and these instructions; otherwise write the bull memo first and the bear memo second (the bear memo then attacks the bull's specific claims).
- Both memos must use the dossier's figures and the recorded voices.

## 5. IC Decision
Follow the `ic-synthesis` skill: reconcile facts, settle the debates, decide, write the memo, and offer (do not run without consent) the `portfolio set` command for the watchlist entry.

## 6. Report back
Give the user:
- the four file paths;
- the verdict, conviction and horizon in one line;
- the 2–3 facts that decided it;
- what the big players are doing and saying, in two sentences;
- the nearest upgrade trigger and kill-switch;
- data gaps that limit confidence.
