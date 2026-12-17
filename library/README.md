# Research Library

Drop any local research documents here:
- Investor letters (`.pdf`, `.md`, `.txt`)
- Earnings call transcripts
- Sell-side / independent research memos
- Your own trade notes

Then run:
```bash
uv run ic-desk library sync
```
All text will be indexed into `data/research.db` (SQLite FTS5) so the Bull Case (and future Bear Case) agent can search and cite them automatically.
