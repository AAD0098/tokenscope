# Contributing

Thanks for helping. Issues and pull requests are welcome.

## Ground rules

These keep TokenScope safe to install. Pull requests that break them will be asked to change:

1. **Standard library only** at runtime. Test-only dependencies (`pytest`, `fastapi`, `httpx`) are fine.
2. **Observe only.** Never modify a Hermes request, response, route or config, and make no model or network calls.
3. **Unknown is not zero.** A missing usage field stays `NULL` and is shown as unknown.
4. **No money claims.** Numbers are a proxy, not billing; do not add dollar or savings figures.
5. **Hooks must not block.** Anything on the request path returns immediately; slow work goes to a background thread.
6. User-facing text addresses "you" or "the user", never a specific person.

## Setup

```bash
git clone https://github.com/bdaly3412/tokenscope && cd tokenscope
python -m pip install --require-hashes -r tests/requirements.txt
python -m pytest -q
python -m pip install --require-hashes -r .github/requirements/lint.txt && ruff check .
```

To check against a real Hermes install (Hermes v1.0+), set `TOKENSCOPE_HERMES_SOURCE` to the Hermes source folder and `TOKENSCOPE_HERMES_PYTHON` to its Python before running pytest; otherwise those tests skip. Also run:

```bash
hermes plugins validate .
```

## Layout

| Path | What |
| --- | --- |
| `__init__.py`, `plugin.yaml` | Hermes plugin entry: registers hooks, the context alert and `hermes tokenscope` |
| `tokenscope/` | Core ledger, observer, reports and the CLI (`python -m tokenscope`) |
| `dashboard/` | Dashboard tab: `manifest.json`, read-only API `plugin_api.py`, prebuilt `dist/` (no build step) |
| `desktop/plugin.js` | Desktop-app tab (plain ESM, no build step) |
| `plugins/` | Claude Code and Codex plugin packages (`claude-code/`, `codex/`) and the one source of their skills (`shared-skills/`, copied by `scripts/sync_plugin_skills.py`); marketplaces at `.claude-plugin/` and `.agents/plugins/`. Bump their versions with the others when releasing |
| `tests/` | `test_release_ready.py` guards the install layout |
| `docs/` | Design notes and evidence; see `docs/README.md` |

## Pull requests

Keep them small and focused, add a test for any behaviour change, and add a line to `CHANGELOG.md` under an `Unreleased` heading.

`main` is protected: changes land through a pull request, and the `ci-ok` check must pass. It passes only when lint (ruff, actionlint, zizmor, version agreement) and the test matrix (Linux, macOS and Windows on Python 3.11, 3.13 and 3.14) all pass. Workflow actions are pinned to commit SHAs, and every `pip install` in the workflows uses `--require-hashes` with a lock file compiled from a `.in` file with `uv pip compile --universal --generate-hashes` (the command is in each lock file's header). Dependabot proposes updates to both weekly. Changes to `.github/` go in their own pull request.

## Releasing

1. On a branch, set the new version in `pyproject.toml`, `plugin.yaml`, `dashboard/manifest.json`, `plugins/claude-code/.claude-plugin/plugin.json`, `plugins/codex/plugin.json` and `.claude-plugin/marketplace.json`, and rename `## [Unreleased]` in `CHANGELOG.md` to `## [X.Y.Z] - YYYY-MM-DD` (add a fresh empty `## [Unreleased]` above it and update the links at the bottom). `python scripts/release_check.py vX.Y.Z` must print the version.
2. Merge the pull request once `ci-ok` passes.
3. Tag the merge commit on `main` and push the tag: `git tag -a vX.Y.Z -m "TokenScope X.Y.Z" <sha> && git push origin vX.Y.Z`.
4. The `release` workflow checks that the tag is on `main` and matches the versions and changelog, runs the tests on Linux and Windows, builds the sdist, wheel and plugin zip with a SHA256SUMS file using a hash-pinned toolchain, signs a build-provenance attestation in a separate job that runs no build code (signing and publishing use the `release` environment, which only admits runs from `main` or a `v*` tag), then publishes the GitHub release with the changelog section as its notes. Only repository admins can create `v*` tags, and tags cannot be moved or deleted.
5. To publish or repair the release for an existing tag, run the workflow by hand from `main`: `gh workflow run release.yml -f tag=vX.Y.Z`. A re-run updates the notes, finishes a half-published draft, and adds missing assets; it never replaces a published asset, and it stops if `SHA256SUMS` is published but another asset is missing (delete that release, then re-run). Only the highest stable tag is marked Latest, so backfilling an older release is safe in any order.

Check a downloaded asset with `gh attestation verify <file> --repo bdaly3412/tokenscope`.

