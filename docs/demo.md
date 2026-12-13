# tokenscope demo

Writes a deterministic, clearly **synthetic** Hermes-shaped home for screenshots, an animated demo, docs examples and tests. Nothing in it is real usage.

```
tokenscope demo --out DIR [--seed 7] [--days 5] [--anchor now|fixed] [--now EPOCH] [--force]
```

## What it writes (only inside DIR)

- `tokenscope/ledger.sqlite3`, `state.db` for the default profile and `profiles/coder/`, `profiles/reviewer/` (same layout as a Hermes home).
- `tokenscope/outcomes.jsonl`: pass/fail tasks joined to sessions by `session_id` (leaf sessions only, so no task shares calls with another).
- `README.txt` saying the data is synthetic.

Content: 20 sessions / ~700 calls over `--days`; prompts grow to ~150K tokens in some sessions, cache reads ~90% of input, a few idle-gap cache rebuilds, three calls with unknown usage (NULL), three fictional models (`demo-large`, `demo-medium`, `demo-small`), project `acme-api` / `acme-docs`, files such as `src/billing/invoice.py` (read repeatedly), a few ~25-40K-token `mcp__docs__search` results, terminal commands, and delegation from `coder` sessions to default sessions. state.db holds only the columns TokenScope reads; message text is filler.

## Anchor

- `--anchor now` (default): the data ends at the moment of generation, so `profile`, `today`, `week`, `tools`, `waste`, `report` show it immediately. Same seed gives the same shape but not the same timestamps.
- `--anchor fixed`: ends at a constant epoch (2026-05-28 UTC). Same seed gives byte-identical files; reports that look back from the current time show nothing unless you pass a large `--days`. Tests use this.
- `--now EPOCH` pins the end explicitly.

## Safety

DIR must not exist or be empty. `--force` replaces a previous demo only (DIR must hold a `README.txt` starting with `TOKENSCOPE DEMO DATA`); any other non-empty directory is refused with exit 2, so a real Hermes home cannot be overwritten by mistake. `--force` deletes only the files this command writes (a fixed list of names, plus SQLite `-wal/-shm/-journal` siblings), never a directory tree, and only if the existing ledgers hold `demo_` session ids. DIR and every directory or file on that list must be a real entry: a symlink or junction anywhere on it is refused (exit 2) and nothing outside DIR is touched.

```
tokenscope demo --out ./demo-home
tokenscope profile --home ./demo-home
tokenscope profile --home ./demo-home --session <8-char hash from the report>
tokenscope report  --home ./demo-home --out demo.html
```
