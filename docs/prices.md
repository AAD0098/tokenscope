# Price sheet and re-pricing

`tokenscope.prices` is an opt-in, offline price sheet. Nothing in the reports, JSON outputs, dashboard or MCP server uses it: weighted units stay a proxy, not billing.

- `SHEET` holds one entry per model: USD per 1M tokens for uncached input, cache read, 5-minute cache write, 1-hour cache write and output, plus `as_of` (the date it was read) and `source` (the page). Seeded 2026-12-18 from Anthropic's pricing page.
- A value that was not verified is `None`. `price(model, uncached=, cache_read=, cache_write_5m=, cache_write_1h=, output=)` returns USD, or **None, never 0**, when the model is not on the sheet, a counter is unknown, or a counter above 0 has no verified price. `quote(...)` returns `(usd, as_of)`, so a number always travels with the date of the rates behind it.
- Models on the sheet (page read 2026-12-18): `claude-sonnet-5-5`, `claude-opus-5-5`, `claude-haiku-5-5` and one Mythos 5.2 / Fable 5.2 row (input 8, output 40, 5m write 10, 1h write 16, cache read 0.20), listed as `claude-mythos-5-2` and `claude-fable-5-2`. The exact API id strings of Mythos and Fable are **not verified**; confirm them before relying on a match (an id not on the sheet is unknown).
- Haiku 5.5 has two tiers: a prompt of up to 100,000 tokens (uncached + cache read + cache writes) is priced at input 0.10 / output 0.50 / 5m 0.125 / 1h 0.20 / read 0.01; above 100,000 at input 0.50 / output 2.50 / 5m 0.625 / 1h 1.00 / read 0.05. The tier follows the whole prompt, never the first rate.
- `reprice_row(row)` prices one ledger row (`quote_row(row)` returns `(usd, as_of)`). It needs the cache-write TTL split (`cache_write_5m_tokens`, `cache_write_1h_tokens`; schema 4): a row whose split is unknown is not priced, because 1h writes cost 2x base input and 5m writes 1.25x.
- To update, add a new dated entry rather than editing an old number.

`tokenscope diagnose --ttl-split` weighs 1h cache writes at 2.0 (5m at the `cache_write` weight) where the split is known; `--weights '{"cache_write_1h": 3}'` overrides the 2.0 (only with this flag). A row with an unknown split stays flat at the `cache_write` weight, and the report's `cache_write_ttl_split` block says how many rows with cache writes used a known split (`rows_split_known`) and how many stayed flat (`rows_flat`). Without the flag writes stay flat at 1.25.
