# Set up with your agent

TokenScope records **what goes through Hermes**, whichever provider Hermes routes to: Claude via a subscription or the API, Codex/OpenAI, OpenRouter, local models and so on. It does **not** see sessions you run directly in the Claude Code or Codex apps, because those bypass Hermes. Any coding agent can still install TokenScope for you and read its reports.

<details open>
<summary><b>Hermes Agent</b></summary>

Paste into a Hermes chat:

```text
Install the TokenScope plugin: run `hermes plugins install bdaly3412/tokenscope --enable`,
then tell me to restart Hermes. After the restart, run `hermes tokenscope status` and `hermes tokenscope today`
and summarise what is using the most tokens. When a TokenScope context note appears, tell me and write the
handoff it asks for.
```

Hermes may ask you to approve the install. To make the reports part of its habits, add this to your profile's `SOUL.md` or the project's `AGENTS.md`:

```markdown
## Token usage
Run `hermes tokenscope today --json` when asked about usage or cost. Treat its numbers as a proxy, not billing.
Run `hermes tokenscope tools` before blaming a tool for context bloat.
```
</details>

<details>
<summary><b>Claude Code</b></summary>

In a Claude Code session on the same machine:

```text
Install the TokenScope plugin for my Hermes Agent. Run `hermes plugins install bdaly3412/tokenscope --enable`
in a terminal and show me the output. Do not edit any Hermes config files. Then tell me to restart Hermes.
```

Afterwards, add this to `CLAUDE.md` so Claude Code can check Hermes usage when you ask:

```markdown
## Hermes token usage
`hermes tokenscope today --json` (or `week`, `tools`, `projects`, `context`) prints read-only usage reports for
Hermes Agent. The numbers are a proxy, not billing. Never edit files under the Hermes home to change TokenScope;
use `hermes tokenscope alert ...` for alert settings.
```
</details>

<details>
<summary><b>OpenAI Codex CLI</b></summary>

In Codex (`codex`), with a sandbox mode that allows running commands:

```text
Run `hermes plugins install bdaly3412/tokenscope --enable` and show me the output. Do not modify any other files.
Then remind me to restart Hermes, and after that run `hermes tokenscope status`.
```

Add the same "Hermes token usage" block to your project's `AGENTS.md`, which Codex reads automatically.
</details>

<details>
<summary><b>Cursor, Windsurf, Aider, Gemini CLI and others</b></summary>

Any agent that can run a terminal command can install it:

```bash
hermes plugins install bdaly3412/tokenscope --enable
```

Then add the "Hermes token usage" block above to that agent's rules file (`.cursor/rules`, `.windsurfrules`, `CONVENTIONS.md`, `GEMINI.md` and so on). If the agent cannot run commands, run the install yourself and paste the output of `hermes tokenscope today` into the chat.
</details>
