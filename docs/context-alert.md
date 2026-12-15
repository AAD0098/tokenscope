# Context-cost alert + handoff to the working folder

Proxy, not billing. The tokenscope plugin registers `pre_llm_call` for the hub chat (Hermes profile `default`,
no `parent_session_id`, platform not `cron`/`batch`, so **gateway chats count too**, not only local interactive sessions). It reads this session's latest successful main-call prompt size
(`input_tokens`) from its own ledger and, at most once per level per session, returns `{"context": "<note>"}`.
Hermes appends that note to the current user message (not the system prompt, so the cache prefix is stable).

| Trigger | Default | Note |
|---|---|---|
| soon | prompt >= 120K | tell the user, write handoff |
| now | prompt >= 150K | same; plus a `tokenscope.handoff` auto file if `--auto-file on` |
| idle | gap since last call > 1h and prompt >= 60K | cache rebuilt, whole context repaid |

Levels re-arm when the prompt falls below 80% of `soon` (compression happened); dropping below `soon` alone only
re-arms `now` (level back to 1).

Lost-update protection: the read-modify-write of the state is serialised across processes by an advisory lock on
`alert-state.json.lock` (OS-released if the holder crashes, so it cannot go stale), and the write itself is atomic
(unique tmp file, then replace; a failed write removes the tmp). The hook waits at most 0.25 s for the lock; on a
timeout or any lock error it writes anyway, as before, so a chat is never blocked or errored. Only in that fallback can
two chats finishing a call at the same instant still overwrite each other's entry; the worst case is one repeated or one
missed warning for that chat.

Files (own data dir `<profile>/tokenscope/`, never config.yaml):
- `alert-settings.json`, optional: `{"enabled": true, "auto_file": false, "cap": 160000, "soon": 120000, "now": 150000, "idle_s": 3600, "idle_min": 60000}`
- `alert-state.json`: `{sid8: {"level": 0-2, "idle": 0|1}}`, newest 200 chats. No raw ids, no text.

**Gateway chats.** Only `cron` and `batch` are skipped. A chat that reaches the `default` profile through a gateway platform gets the same note, so the
model may be asked to write `<cwd>/.hermes-handoff/LATEST.md` (and suggest a fresh chat) from that conversation, where `<cwd>` is the folder the gateway
chat runs in. TokenScope only adds the note; the file is written by the model through its own tools and approvals. `hermes tokenscope alert off` disables it
for every chat.

Safety net: `python -m tokenscope handoff --cwd <path>` writes `<cwd>/.hermes-handoff/auto-<timestamp>.md`
(date, cwd, branch@7-char sha, and the 10 most recently modified file names in the top 2 levels; zero model calls) and
adds `.hermes-handoff` to the clone's local `.git/info/exclude` only. The helper **never executes git** (no
subprocess in `handoff.py`): it reads `.git/HEAD`, the loose ref or `packed-refs` directly, so repo config (filters,
include.path, submodules, gpg.program, hooks) cannot run code. A symlinked `.git`, or a `gitdir:` file pointing outside
the repo, is treated as unreadable.
Threat notes: every file read (HEAD, refs, packed-refs, gitdir file, info/exclude) opens with `O_NOFOLLOW` where
available (Windows: symlink/junction pre-check, small race remains), requires a regular file (FIFOs/devices are
unreadable, never blocking) and caps size at 4 KiB (packed-refs 1 MiB). Ref names must match
`refs/[A-Za-z0-9._/-]+`, no `..`, and resolve inside the git dir. The output file is written via `mkstemp` +
`os.replace`, refused if `.hermes-handoff` or the target is a symlink/junction, tmp removed on failure. Branch, cwd and
file names written to the model-facing file have control chars replaced with `?` and are capped at 120 chars.
`.git/info/exclude` is appended (one line, only if absent) only when it is a regular non-symlink file. Recent-file scan
skips symlinks/junctions, depth 2, max 2000 entries. Dirty files and commit subjects are omitted by design. Only the newest 20 `auto-*.md` files are kept.

Switch and tune it without editing any file (writes `alert-settings.json` only):

```bash
hermes tokenscope alert status
hermes tokenscope alert off
hermes tokenscope alert on --auto-file on        # also write the git-facts file at 'now' (off by default)
hermes tokenscope alert --cap 200000 --soon 150000 --now 180000   # match your model's context window
```

`--cap` is the size the meter treats as 100%; the dashboard, desktop tab and `context` command all read it.

## Drafted session-handoff skill text (not installed)

Replace the save/resume parts of `session-handoff/SKILL.md` with:

> **Save.** Write the handoff to `<cwd>/.hermes-handoff/LATEST.md` (primary; `<cwd>` = the chat's working folder) and a
> dated copy `<cwd>/.hermes-handoff/YYYYMMDD-HHMM.md`. Contents: goal, state, decisions, next steps, open questions,
> files/branches touched. Optionally copy durable milestones to your own notes.
> If a context-cost note asked for this, also tell the user briefly and suggest a fresh chat in this folder and typing `resume`.
> An `auto-*.md` file beside it holds machine-derived git facts; link to it, do not duplicate.
>
> **Resume.** When the user types `resume`: read `<cwd>/.hermes-handoff/LATEST.md`; if absent, ask where the last
> handoff is. Summarise in 3 lines, then continue with the next step.
