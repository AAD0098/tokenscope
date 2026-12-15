# Security policy

## Supported versions

Only the latest release receives fixes.

## Reporting a vulnerability

Please **do not open a public issue**. Use GitHub's private reporting instead: [report a vulnerability](https://github.com/bdaly3412/tokenscope/security/advisories/new) (the repository's **Security** tab, then **Report a vulnerability**). Include the version, your OS and Hermes version, and the steps to reproduce.

You should get a reply within 7 days. Once a fix ships, the report is credited in the changelog unless you ask otherwise.

## Verifying a release

Each [release](https://github.com/bdaly3412/tokenscope/releases) is built by the release workflow from a tag on `main` and carries a `SHA256SUMS` file and a signed build-provenance attestation, also attached as `tokenscope-<version>.sigstore.json`. To check a downloaded file:

```
sha256sum -c --ignore-missing SHA256SUMS
gh attestation verify tokenscope-0.3.0-py3-none-any.whl --repo bdaly3412/tokenscope \
  --signer-workflow bdaly3412/tokenscope/.github/workflows/release.yml
# or with the attached bundle instead of the attestations API:
gh attestation verify tokenscope-0.3.0-py3-none-any.whl --bundle tokenscope-0.3.0.sigstore.json \
  --repo bdaly3412/tokenscope --signer-workflow bdaly3412/tokenscope/.github/workflows/release.yml
```

## Scope

TokenScope's promises, so you know what counts as a vulnerability:

- It makes **no outbound network connections** and sends no data anywhere. The only listener is the opt-in OTLP receiver you start with `tokenscope otlp-receiver`; it refuses any non-loopback address.
- It **never stores** prompt text, response text, tool output text or credentials in its ledger. The opt-in cache-bust feature (`hermes tokenscope cachebust on`) stores keyed HMAC digests of the system prompt, tool schemas and message history, message and tool counts, and the names of tools added or removed between requests (tool names can include user-chosen MCP server names). With the key file, a digest can confirm a guessed input; without it, it cannot. `cachebust off` deletes the key and the digests. A Hermes already running notices within 5 s of its next model call or housekeeping pass (an `os.stat` of the key and settings files), stops its hook for the rest of that process and deletes the digests it wrote since; it never adopts a new key mid-run. Model calls that start inside that window can still be fingerprinted, and if Hermes exits before noticing, those digests (under the deleted key) stay until retention or the next `off`.
- It **never changes** a Hermes response, route or setting, and never writes `config.yaml`. The only change to a request is the optional context note added to your next message when a chat gets large (`hermes tokenscope alert off` disables it). By default the note applies to every main `default`-profile chat except `cron` and `batch`, **including gateway chats**, and can ask the model to write `.hermes-handoff/LATEST.md` there.
- It **never executes** code from the repositories it reads: no `git` subprocess and no shell. The only processes it starts are the commands you pass to `outcome run`, `eval run` and `compress-experiment run`, which run with your environment minus `HERMES_YOLO_MODE` (a suite cannot set it either) and may spend model quota.
- It **never reads credentials**: no `.env`, `auth.json`, keychain or vendor login. Outside its own folders it reads, read-only, Hermes' `state.db` and session files, and Claude Code transcripts (`~/.claude/projects` or `$CLAUDE_CONFIG_DIR/projects`) only when you ask for the `claude-code` source.
- The dashboard routes are read-only and go through Hermes' own dashboard authentication. They report the host's active profile only (its ledger, `state.db` metadata and cached reports); `?all=1` does not widen that. A combined report across profiles is a separate `scope=combined` request that works only for profiles the host lists in `TOKENSCOPE_COMBINED_PROFILES`.
- The dashboard and Desktop exclude shared outcomes and compression experiments from `/optimise` because those stores lack verified profile ownership. The local CLI can still use this evidence.
- It writes files only in these places:
  - `<hermes home>/tokenscope/` and `<profile>/tokenscope/` (ledgers, settings, alert state);
  - `.hermes-handoff/` in the chat's working folder, plus one line adding that folder to the clone's local `.git/info/exclude` (never a tracked file) so handoffs are not committed;
  - `~/Documents/TokenScope-Reports/` only if you run the optional `experiment` command (change it with `--store`).

A breach of any of these is in scope. The design notes and known open items are in [docs/threat-model.md](docs/threat-model.md).

Out of scope: anyone who already has write access to your Hermes home or user account. A local process with your permissions can already read the same Hermes files TokenScope reads.
