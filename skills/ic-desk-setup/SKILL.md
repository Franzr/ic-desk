---
name: ic-desk-setup
description: >-
  Installs and configures the IC Desk: the ic-desk command-line tool, the user's IC Desk home
  (config, data, reports), the SEC contact email, and the 13F ownership data. Use on first use of
  any IC Desk skill, when `ic-desk` is not found, when `ic-desk doctor` lists fixes, after the
  plugin was updated, or when the user asks to set up, update or check the IC Desk.
---

# IC Desk Setup

Get the user from a fresh plugin install to a working desk. Ask before each step that installs software, sends the user's email anywhere, or downloads large data, and say what it does.

## 1. Check what is there
Run `ic-desk --version` and `ic-desk doctor`.
- If both work and doctor reports `"ok": true`, compare the version with this plugin's version in `${CLAUDE_PLUGIN_ROOT}/.claude-plugin/plugin.json`. If they match, setup is done: tell the user and stop. If the plugin is newer, go to step 2 to update the tool.
- Otherwise continue with the first step that is missing.

## 2. Install (or update) the command-line tool
The tool's source ships inside this plugin, so no download from GitHub is needed.
1. Check `uv --version`. If uv is missing, tell the user it is Astral's Python package manager and ask before installing it with their preferred method: `brew install uv` (macOS with Homebrew) or the official installer `curl -LsSf https://astral.sh/uv/install.sh | sh`.
2. Ask, then run: `uv tool install --force --reinstall "${CLAUDE_PLUGIN_ROOT}"`
   This installs `ic-desk` into its own isolated environment and puts it on the PATH (uv prints a hint if the PATH needs updating; follow it, or run `uv tool update-shell`).
3. Confirm with `ic-desk --version`.

## 3. Create the IC Desk home and set the SEC contact
SEC EDGAR requires automated clients to identify themselves with a contact email in the User-Agent; the email is sent to the SEC with each request and stored in the user's own config. Ask the user which email to use (do not guess it, and do not use one found elsewhere without asking). Then run:

`ic-desk init --email <their email>`

This creates `~/.ic-desk/` (or `$IC_DESK_HOME`) with `config/` (tracked funds, letters, web sources, asset map, an empty portfolio), `data/`, `library/` and `reports/`. Existing config files are kept.

## 4. Load the 13F ownership data
Explain: it downloads the SEC's bulk 13F data sets (about 550 MB, 4 comparable quarters for ~9,000 institutions) and builds a ~1 GB local store; it takes a few minutes and needs re-running when the SEC publishes a new quarter (late Feb, May, Aug, Nov). Ask, then run `ic-desk 13f sync` (in the background if your environment allows; it prints a summary when done).

Until it finishes, the dossier still works but its ownership section will be listed under data gaps.

## 5. Confirm and orient
Run `ic-desk doctor` and show the user:
- where their files live (`paths`);
- that the SEC contact is set and the 13F store is loaded;
- what to try next:
  - "Full IC on <ticker or asset>" (`ic-memo` skill)
  - "What did the big players do this week?" (`market-radar`)
  - "What are Druckenmiller and Tepper buying?" (`smart-money-intel`)
  - "Add NVDA to my watchlist" (`portfolio-monitor`)
- that tracked funds live in `<config>/funds.yaml` (add any filer with `ic-desk players follow <CIK>`), and commodities/FX/crypto mappings in `<config>/assets.yaml`.

## Notes
- **Moving the home:** set `IC_DESK_HOME=/path/to/folder` in the shell profile, then run `ic-desk init --email ...` once there.
- **Uninstall:** `uv tool uninstall ic-desk`; the home folder is left in place and can be deleted by the user.
- Everything the desk writes is research notes, not investment advice.
