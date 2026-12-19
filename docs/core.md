# TokenScope core and Hermes observer

TokenScope runs in **observe** mode only. It does not change prompts, responses, routing, retries, cache settings, or tools. It does not make provider calls or read credentials. Enabling the Hermes plugin starts a per-process worker for the selected profile; the dashboard and reporting CLI need not run in the same process.

## Install and remove

Install from GitHub (Hermes v1.0 or newer):

```bash
hermes plugins install bdaly3412/tokenscope --enable
hermes gateway restart   # or restart whichever Hermes process you use
```

To try it on one profile first, add `-p <profile>` to both commands. Full steps, updates and uninstall: [README](../README.md#install).

Earlier versions of this page described a manual copy into `plugins/tokenscope/`; the repository root is now the plugin, so the installer does that.

Confirm the Hermes invocation targets that same profile before enabling. Restart the target Hermes process after enabling so discovery runs. No install into Hermes’ managed Python is needed. The plugin resolves `get_hermes_home() / 'tokenscope' / 'ledger.sqlite3'` during registration; it never combines profiles.

Review the [per-profile storage settings](ledger-pilot.md) before starting. The defaults are a 64 MiB admission budget and a seven-day replay window. Leave `TOKENSCOPE_CONTEXT_FIXTURE_PORT` unset for normal observation; the loopback harness opts in only inside its disposable child.

For the reporting CLI, use `hermes tokenscope <command>` once the plugin is installed, `python -m tokenscope` from a checkout, or `uv tool install git+https://github.com/bdaly3412/tokenscope@v0.10.0` (Python 3.11+, the same floor as Hermes; no runtime dependencies). `--db` overrides discovery and comes before the command.

```bash
tokenscope stats
tokenscope status
tokenscope doctor
tokenscope task inspect 'hermes:YOUR_HERMES_TASK_ID'
tokenscope task export --unallocated > unallocated.json
```

`status` reports ledger presence, cumulative writer counters and latest recorded completion timestamp, not process liveness. `doctor` also checks WAL mode and SQLite integrity, reports `study_mode`, and lists `warnings` (study mode on, ledger near its size ceiling, or a `tokenscope` launcher on PATH that no longer starts, with the command that fixes it; it never fixes anything itself). `status` and `doctor` show `last_errors`: the class and first 200 characters of the newest write / maintenance failure behind the `write_errors` / `maintenance_errors` counters, with file paths replaced; it exits nonzero for a missing or incompatible ledger. `task export` emits a JSON array of metadata rows; `inspect` puts the same rows in an object with the task ID. Inspect/export produce no rows for an unknown task. Use approved storage for these exports: IDs, model names, and timing are metadata, not anonymous data.

To uninstall, run `hermes plugins disable tokenscope` for the same profile, stop its Hermes processes, and remove only its `plugins/tokenscope/` directory. Remove the separate dashboard drop-in from that profile if installed, unset any TokenScope environment overrides for the profile, then restart and verify neither plugin loads. Retain `$HERMES_HOME/tokenscope/` for reporting or delete it separately after stopping all readers and writers; SQLite sidecars belong with the ledger. Uninstall the CLI with `python -m pip uninstall tokenscope` in its separate environment, if installed.

See the [named-profile rollback evidence](ledger-pilot.md#named-profile-selection-and-rollback-evidence): the pytest named-profile test verifies removal and restart; the self-contained offline install (`tests/offline_install_gate.py rollback`) completes the real `plugins disable` transaction, file removal and replay. The [subscription pilot](subscription-pilot.md#rollback) lists the exact rollback commands for the isolated pilot profile.

## Accounting contract

From 0.6 a side table `request_timing(event_id, first_chunk_at, finish_reason)` holds stream timing for main calls whose hook carried `first_chunk_at`; `requests` is unchanged. See [latency.md](latency.md).

- `tokenscope.core.summary(db_path)` returns JSON-compatible `requests`, `input_tokens`, `output_tokens`, `cached_input_tokens`, `cache_write_tokens`, `reasoning_tokens`, `tasks`, `coverage`, and `account`. `tasks` partitions all observed rows. Missing ledger: empty totals, not proof of no use.
- TokenScope listens to `post_api_request`, `api_request_error`, and `post_auxiliary_call`, never turn summaries or request bodies. Main-loop retries share a logical request ID/start; a failure adds the supplied end time and retry counter to its identity, while the eventual success is separate. Auxiliary retries use the per-attempt start and retry counter. Exact hook replays are idempotent. Absent identity is counted as invalid; missing timestamps make attempt deduplication less precise. A streamed auxiliary handoff counts as observed activity, not a confirmed completion or a usage report.
- Hermes v0.23.3 emits **canonical** usage. Anthropic Messages reports disjoint uncached input, cache read, and cache creation; OpenAI Chat/Responses prompt totals already include cache, and Hermes splits them for its canonical fields. Hermes’ Chat normalizer also recognizes provider-specific aliases such as DeepSeek `prompt_cache_hit_tokens` and Kimi `cached_tokens`. The ledger uses canonical `prompt_tokens`, or `input_tokens + cache_read_tokens + cache_write_tokens` when all three canonical buckets exist. Cache read and creation are subsets of that **total**, not additional input. Reasoning/thinking is a subset of reported output, never added again. Ordinary native auxiliary adapters may translate to Chat shape before Hermes canonicalizes usage. Any adapter error or upstream normalization loss cannot be repaired from these hooks; in particular, Hermes may report canonical zero for an omitted detail, and a provider-reported cache count is not proof of effective savings.
- Usage omitted by Hermes is stored as SQL `NULL`. In `stats`, each token field has a nullable sum and a `field_coverage` count of reporting requests, both for the ledger and for each task. With no reports the sum is `null`; a reported zero stays `0`; a sum with fewer reports than `requests` is partial. `with_usage` means at least one token field was available, not necessarily every field. Coverage also counts `without_usage`, `failed`, `auxiliary`, `stream_handoffs`, and requests by attribution; failure and auxiliary counts can overlap. Provider account identity, plan, remaining quota and actual cost stay `null`. These events do not establish account coverage, task success, savings, or a billing denominator.
- `bind_task(db_path, hermes_task_id, task_id)` is an explicit binding for trusted callers; it applies retroactively and prospectively within that ledger. Use a non-sensitive task ID, excluding reserved `hermes:`, `turn:`, and `session:` prefixes. Hermes can generate a task ID itself and does not expose its provenance on these hooks: unbound IDs are therefore inferred, with fallbacks to turn then session; calls with none are unallocated (`task_id: null`).
- Normal callbacks project only bounded request metadata, never bodies or credentials. The nonblocking queue drops incoming rows when full. The worker owns SQLite, disk admission, retention and bounded busy/locked retries. Health distinguishes drops, retries, duplicates, exhausted retries and permanent failures. Clean unload allows up to three seconds to drain; exact crash-loss counts are unknown. See [ledger pilot](ledger-pilot.md) for the replay window, budget and what counters mean. The opt-in [loopback fixture](context-attribution.md) additionally projects one text slot in memory and never saves the text.
- This is not a transport tap. It cannot see a start with no terminal event, physical retries hidden inside a transport/SDK, or surfaces that bypass these hooks (e.g. the separate Codex app-server loop). Unsupported and untested routes or Hermes versions may report less than expected. No account reconciliation or cross-profile read is attempted.

## Versioning policy

Downstream tools depend on two things: the SQLite ledger and the JSON that commands print. Each has its own version.

**Ledger schema (`PRAGMA user_version`).** `tokenscope.core.LEDGER_SCHEMA_VERSION` is the schema version the code writes; the ledger stores it in `user_version`. Every change to the ledger schema (a table, column, index or meaning) adds one numbered, ordered, idempotent step to `core.UPGRADE_STEPS` *and* bumps the constant, with a test that freezes the previous schema in `tests/test_upgrade.py`. Never edit a released step or its DDL: add a new step instead. The steps so far: 1 baseline tables, 2 receipt-time retention, 3 cache fingerprints and request timing, 4 the cache-write TTL split columns (`requests.cache_write_5m_tokens`, `cache_write_1h_tokens`; NULL = unknown, never 0; when both are known they add up to `cache_write_tokens`, which stays the total) and the `ledger_meta` key/value table (the last write / maintenance error text). A ledger at schema 4 is refused by an older tokenscope (no write, one warning), as above. The `requests_started` index (0.9; date-window and latest-call reads) is deliberately not a step: it changes no row or column, so it carries no version (0.8.x still opens the ledger), and a writer open builds it only when the disk budget admits it, retrying on later opens. Opening a ledger for writing applies the missing steps and stamps the version in one write transaction, so a crash or a second process never half-applies or repeats a step. A ledger from before versioning (`user_version` 0) is upgraded from what its tables actually contain; nothing is re-run or dropped. Changes stay additive, so older readers keep working on a newer ledger. `tokenscope doctor` prints `schema_version` and `schema_supported`.

**Rollout to schema 4.** The first open for writing by the new CLI or plugin upgrades a shared ledger to schema 4. Older observers then refuse it (`LedgerTooNew`) and stop recording, so upgrade the plugin and the CLI together. There is no downgrade. From the same release `model` can come from `response_model` when the hook payload has none.

**Older code on a newer ledger.** If `user_version` is above what the running code supports, tokenscope does not write: it records nothing, never modifies the ledger, logs one warning per process (that a newer tokenscope wrote it, and to upgrade) and never raises into the Hermes hook or the SDK `track()`. The CLI write commands exit with their usual "could not write ledger" status. Reports (`stats`, `status`, `task`, ...) still read it, and `doctor` exits nonzero.

**JSON output tags (`tokenscope.X.vN`).** Bump `N` when a field is removed, renamed, retyped or changes meaning. Adding an optional field is not a bump: consumers must ignore fields they do not know. A bump ships with a CHANGELOG entry under Changed.

## Verification and evidence

```bash
python -m pytest -q tests/test_core.py tests/test_core_observer.py
TOKENSCOPE_HERMES_SOURCE=/path/to/installed/hermes-agent \
TOKENSCOPE_HERMES_PYTHON=/path/to/its/installed/python \
  python -m pytest -q tests/test_core_hermes_integration.py
```

The full Windows suite uses `UV_OFFLINE=1 uv run --no-project --with pytest --with fastapi --with httpx --with playwright python -m pytest -q -p no:cacheprovider -rs tests`, the installed Hermes paths above, and `PLAYWRIGHT_BROWSERS_PATH` pointing to the scratch `pw-shim` (Chromium 1248 aliased as 1255).

The integration tests skip unless both paths are supplied. They stage the same directory plugin in a fresh `HERMES_HOME`, with no inherited provider environment. The child disables launcher/update bootstrap (not the agent or hooks), uses standard-library TCP dialing, and guards Python subprocess, external network, and outside-scratch ledger/credential access. No plugin was enabled on a production profile.

- **Installed hook dispatch + synthetic payloads:** real loader/dispatcher, replayed success and failure events, plus a failed and a successful turnless auxiliary call. Ledger: 4 requests, 30 input, 9 output, 13 cached input; 2 failures and 2 auxiliary calls. Synthetic prompt/error text was absent from the ledger.
- **Installed `AIAgent` + deterministic loopback fixture:** two real HTTP `POST /v1/chat/completions` requests against `127.0.0.1` replay one user slot. Both outputs match the fixture and the ledger captures both attempts. Synthetic usage per request: 21 input, 8 output, 7 cached input, 3 reasoning. This checks one non-streaming Chat Completions path, not measured provider usage.
- **Not exercised:** paid APIs, subscription accounting, live Anthropic/Codex traffic, gateway deployment, or production overhead. These results do not establish a production rollout gate.
