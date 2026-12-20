"""Weekly digest: write a dated report and diff it against a pinned baseline. Read-only on Hermes data.

  python scripts/tokenscope_digest.py            # report + diff vs baseline.json (if pinned)
  python scripts/tokenscope_digest.py --pin      # also (re)pin this run as the baseline

The summary body is a rolling window using limits.json multipliers; the baseline diff metrics cover the last N *full local days* (today excluded) with default weights and no model multipliers.
"""
import argparse
import datetime
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tokenscope import summary  # noqa: E402
from tokenscope.sources import hermes_home  # noqa: E402


def extra_sections(home, out, profiles, days, now):
    """Experiments + Compression events sections (proxy, not billing). Each fails soft to a one-line note."""
    from tokenscope import compress, experiment, sources

    lines, exps, since = [], [], now - days * 86400
    try:
        exps = [e for e in experiment.load(out / 'experiments.json') if e['stopped_at'] is None]
        since = min([since] + [experiment.lower_bound(e, now) for e in exps])  # covers every running experiment's windows
    except Exception as error:  # fail soft: never lose the main digest
        lines += ['', '## Experiments', '', f'unavailable ({type(error).__name__})']
        exps = None
    try:
        rows = sources.load_requests(home, None, since)  # one load for both sections
    except Exception as error:
        rows = None
        if exps is not None:
            lines += ['', '## Experiments', '', f'unavailable ({type(error).__name__})']
    if exps is not None and rows is not None:
        try:
            lines += ['', '## Experiments (association, not proof; proxy, not billing)', '']
            if not exps:
                lines.append('No running experiments.')
            else:
                cfg, meta = sources.load_config(home), sources.load_sessions(home)
                pct = lambda v: f'{100 * v:+.1f}%'
                tasks, why = experiment.load_outcomes(home)
                for e in exps:
                    st = experiment.status(e, rows, meta, cfg.get('multipliers') or {}, home, now, tasks=tasks, outcomes_reason=why)
                    iv = '' if st['rel'] is None else f" {pct(st['rel'])} (90% interval {pct(st['interval_rel'][0])}..{pct(st['interval_rel'][1])})"
                    c = st['control']
                    ctl = ('no control with data' if not c else f"control profile change ({c['profile']}) " +
                           ('n/a' if c['rel'] is None else f"{pct(c['rel'])} (90% {pct(c['interval_rel'][0])}..{pct(c['interval_rel'][1])})"))
                    lines.append(f"- {st['name']} ({st['lever']}): {st['days_elapsed']}d elapsed, verdict {st['verdict']}{iv}, min data {st['min_data']} "
                                 f"(sessions before/after {st['sessions'][0]}/{st['sessions'][1]}); {ctl}; quality {st['quality']}; association, not proof")
        except Exception as error:
            lines += ['', '## Experiments', '', f'unavailable ({type(error).__name__})']
    try:
        if rows is None:
            raise OSError  # ledger load failed above
        keep = lambda r: (not profiles or r['profile'] in profiles) and r['started_at'] >= now - days * 86400
        s = compress.summarize(compress.events([r for r in rows if keep(r)]))
        f = lambda v: 'n/a' if v is None else f'{v:,}'
        lines += ['', f'## Compression events (last {days}d, measured, proxy not billing)', '',
                  f"count {s['n']}; median cache_write over the next two calls {f(s['median_cache_write_after'])}; "
                  f"median context before {f(s['median_before'])} / after {f(s['median_after'])}; "
                  f"followed by a full rebuild {'n/a' if s['rebuild_share'] is None else format(s['rebuild_share'], '.0%')} (n={s['n_with_after']})"]
    except Exception as error:
        lines += ['', '## Compression events', '', f'unavailable ({type(error).__name__})']
    return lines


def _days(text):
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError('must be an integer >= 1')
    return int(text)


def _write(path, text):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--home', type=Path)
    ap.add_argument('--out', type=Path, default=Path.home() / 'Documents' / 'TokenScope-Reports')
    ap.add_argument('--days', type=_days, default=7)
    ap.add_argument('--profile', action='append')
    ap.add_argument('--pin', action='store_true', help='write this run as baseline.json')
    a = ap.parse_args(argv)
    now, home = time.time(), hermes_home(a.home)
    cur = summary.digest_metrics(home, a.profile, a.days, now)
    text = summary.render(summary.build(home, a.profile, a.days, now), 'digest')
    base_path = a.out / 'baseline.json'
    lines = ['# TokenScope digest ' + datetime.date.today().isoformat(), '',
             f'## Summary (last {a.days}d rolling incl. today, config multipliers; not the baseline window)', '', '```', text, '```', '']
    if base_path.exists():
        header = '## vs pinned baseline (weighted units/day, proxy, not billing; full local days, no multipliers)'
        try:
            diff = json.dumps(summary.diff_metrics(json.loads(base_path.read_text(encoding='utf-8')), cur), indent=1)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, ZeroDivisionError):
            lines += [header, '', 'baseline unreadable (old schema or corrupt); re-pin with --pin']
        else:
            lines += [header, '', '```', diff, '```']
    else:
        lines.append('No baseline pinned yet (run with --pin).')
    lines += extra_sections(home, a.out, a.profile, a.days, now)
    a.out.mkdir(parents=True, exist_ok=True)
    path = a.out / f'TokenScope-digest-{datetime.date.today().isoformat()}.md'
    _write(path, '\n'.join(lines) + '\n')
    if a.pin:
        _write(base_path, json.dumps(cur, indent=1))
    print(path)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
