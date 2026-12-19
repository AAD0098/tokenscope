# Everyday use

How TokenScope is meant to be used day to day **after** the subscription pilot ([subscription-pilot.md](subscription-pilot.md)) has passed. As of this writing the pilot is designed but not run, so treat this as the intended procedure, not a verified one. Every command below comes from [core.md](core.md) and [subscription-pilot.md](subscription-pilot.md#rollback).

## Scope

Observe only. Install into a **named** profile first. Installing into the default profile has not been done and needs the owner's explicit go-ahead after the pilot passes. Do not skip that step.

## Install into a named profile

```bash
hermes -p <profile> plugins install bdaly3412/tokenscope --enable
```

Restart that profile's Hermes process. The ledger is `$HERMES_HOME/tokenscope/ledger.sqlite3`; profiles never share a ledger.

## Daily commands

Run from the checkout (or use `tokenscope` after `pip install .` in a separate environment). `--db` goes before the command.

```bash
DB="$HERMES_HOME/tokenscope/ledger.sqlite3"
python -m tokenscope.cli --db "$DB" stats     # totals with per-field coverage
python -m tokenscope.cli --db "$DB" status    # counters: dropped, retried, duplicates, pruned...
python -m tokenscope.cli --db "$DB" doctor    # WAL mode and integrity; nonzero exit if missing
hermes -p <profile> dashboard                 # TokenScope tab, see dashboard.md for install
python -m tokenscope.cli pilot-check --state-db <state.db> --ledger "$DB" --day YYYY-MM-DD
```

Reading `stats`: a `null` sum means nobody reported the field, `0` is a reported zero, and a sum with fewer reporting requests than `requests` is a lower bound. An empty or missing ledger is not evidence of zero usage. `pilot-check` exits 0 on pass, 1 on fail, 2 on no evidence or input error.

## Retention and limits

Set in the environment that starts the profile's Hermes processes, then restart them. An invalid value disables that observer and logs the setting name.

| Variable | Default | Range |
| --- | --- | --- |
| `TOKENSCOPE_MAX_BYTES` | 67,108,864 (64 MiB) | 262,144 to 1,099,511,627,776 |
| `TOKENSCOPE_RETENTION_SECONDS` | 604,800 (7 days) | 1 to 315,360,000 |
| `TOKENSCOPE_STUDY` | off | `1` turns **study mode** on: no time-based pruning, so a study keeps all its rows. `TOKENSCOPE_MAX_BYTES` still caps the ledger; at the cap new rows are refused and counted as dropped. `doctor` warns while it is on, **from the environment of the shell that runs `doctor`**: it cannot see the environment of the Hermes process that writes the ledger, so check it there too. **Turning study mode off resumes pruning**: receipts already past `retain_until` are deleted, a batch per housekeeping pass, so within a few passes the rows older than the retention window disappear. Export first. Default behaviour is unchanged |
| `TOKENSCOPE_QUEUE_CAPACITY` | 512 | 1 to 8,192 |
| `TOKENSCOPE_WRITE_RETRIES` | 3 | 0 to 5 |

Leave `TOKENSCOPE_CONTEXT_FIXTURE_PORT` unset. Use the same disk limit in every process sharing a ledger. Details and caveats: [ledger-pilot.md](ledger-pilot.md).

## Rollback

Same steps as the offline gate (`tests/offline_install_gate.py rollback`):

```bash
P="$LOCALAPPDATA/hermes/profiles/<profile>"
DB="$P/tokenscope/ledger.sqlite3"
python -m tokenscope.cli --db "$DB" stats > rollback-before.json
# stop every Hermes process for this profile
hermes -p <profile> plugins disable tokenscope
grep -A3 '^plugins:' "$P/config.yaml"      # tokenscope should be under disabled, not enabled
rm -rf "$P/plugins/tokenscope"
hermes -p <profile> plugins list
python -m tokenscope.cli --db "$DB" doctor
```

Remove the dashboard drop-in from the same profile if you installed it, and unset any `TOKENSCOPE_*` overrides. The ledger stays until you delete `$P/tokenscope/` yourself (stop all readers and writers first, and delete SQLite sidecars with it). File deletion is not secure erasure.

## Not covered

Account quota or spend, billing accuracy, failed-attempt completeness, gateway use and the default profile.
