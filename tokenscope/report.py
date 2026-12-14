"""`tokenscope report`: one self-contained HTML file (inline CSS + SVG, no JavaScript, no external requests).

Numbers come from breakdown.py (models / sessions / trend); nothing is re-computed here beyond grouping sessions by
project. Unknown is shown as 'unknown', never as zero. Everything inserted into the page is html-escaped.
Weighted units are a proxy, not billing.
"""

import datetime
import html
import sys
from collections import defaultdict
from pathlib import Path

from . import breakdown as bd, export, sources
from .attrib import NO_PROJECT

UTC = datetime.timezone.utc
CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'"
NOT_COVERED = 'not covered by the ledger (unknown)'
SESSIONS = 10
CSS = """
:root{color-scheme:light dark;--bg:#fff;--fg:#1b1f24;--mute:#59636e;--line:#d0d7de;--bar:#2f6f9f;--warn:#9a5b00;--band:#e6eaee;--hatch:#7d8791}
@media (prefers-color-scheme:dark){:root{--bg:#14181d;--fg:#e6e9ed;--mute:#9aa4af;--line:#38414b;--bar:#6aa6d4;--warn:#e0a458;--band:#252d36;--hatch:#8995a2}}
body{margin:0 auto;padding:24px 16px 40px;max-width:60rem;background:var(--bg);color:var(--fg);
font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;font-variant-numeric:tabular-nums}
h1{font-size:2rem;line-height:1.15;font-weight:700;letter-spacing:-.01em;margin:0 0 .4rem;text-wrap:balance}
h2{font-size:1.2rem;font-weight:600;margin:2.5rem 0 .6rem}
.proxy{margin:0 0 1.25rem;color:var(--mute)}.proxy strong{color:var(--fg)}
.stats{display:flex;flex-wrap:wrap;gap:.75rem 2.5rem;margin:0 0 1.25rem;padding:1rem 0;border-block:1px solid var(--line)}
.stats div{min-width:8rem;display:flex;flex-direction:column}
.stats dt{font-size:.85rem;color:var(--mute);order:2}.stats dd{margin:0;font-size:1.75rem;font-weight:650;line-height:1.15;order:1}
.stats .u dd{color:var(--warn)}
dl{margin:0}.meta{display:grid;grid-template-columns:max-content 1fr;gap:.2rem 1rem;font-size:.9rem}
.meta dt{color:var(--mute)}.meta dd{margin:0}.nw{white-space:nowrap}
summary{cursor:pointer}summary:focus-visible,.scroll:focus-visible{outline:2px solid var(--bar);outline-offset:2px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%}
caption{text-align:left;color:var(--mute);padding-bottom:.4rem}
th,td{padding:.3rem .6rem;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
th[scope=col].n,td.n{text-align:right}
.note,.legend{color:var(--mute);font-size:.9rem}.legend{display:flex;flex-wrap:wrap;gap:.3rem 1.2rem;padding:0;margin:.5rem 0;list-style:none}
.legend li{display:flex;align-items:center;gap:.4rem}.legend svg{flex:none;width:14px;height:14px}
.cw{display:grid;grid-template-columns:auto minmax(0,1fr);align-items:start}.cw>svg{display:block}
.hint{display:none;color:var(--mute);font-size:.875rem;margin:.25rem 0 0}@media (max-width:940px){.hint{display:block}}.cs{direction:rtl}.cs svg{direction:ltr;margin-right:auto}.legend .gap{stroke:var(--hatch)}
svg.chart{display:block;max-width:none}.chart text{fill:var(--mute);font-size:12px}
.gap{fill:var(--band)}.pill{fill:var(--bg);stroke:var(--hatch)}.chart .lbl{fill:var(--fg)}
.bar,.sw{fill:var(--bar)}.part{fill:var(--bar);fill-opacity:.25;stroke:var(--bar);stroke-width:1.5}
.hatch{stroke:var(--hatch);stroke-width:1.5}.mark{fill:var(--warn)}.edge{stroke:var(--fg);stroke-width:1.5}
.chart .q,.legend .q{fill:var(--warn);font-weight:700}.axis{stroke:var(--line)}.grid{stroke:var(--line);stroke-dasharray:2 3}
td.mute{color:var(--mute)}
"""


def e(value):
    return html.escape(str(value), quote=True)


def _n(v):
    return 'unknown' if v is None else f'{v:,}'


def _pct(v):
    return 'unknown' if v is None else f'{v:.0%}'


def _s(v):
    return 'unknown' if v is None else f'{v:g}s'


def _table(caption, heads, rows, num=()):
    """heads: column titles; rows: lists of cell values (escaped here); num: indexes of right-aligned columns."""
    cls = lambda i: ' class="n"' if i in num else ''
    th = ''.join(f'<th scope="col"{cls(i)}>{e(h)}</th>' for i, h in enumerate(heads))
    # a (text, colspan) cell is one muted cell spanning several columns
    cell = lambda i, c: (f'<td class="mute" colspan="{c[1]}">{e(c[0])}</td>' if isinstance(c, tuple)
                         else f'<td{cls(i)}>{e(c)}</td>')
    body = ''.join('<tr>' + ''.join(cell(i, c) for i, c in enumerate(r)) + '</tr>' for r in rows)
    return (f'<div class="scroll" role="region" aria-label="{e(caption)}" tabindex="0"><table><caption>{e(caption)}</caption>'
            f'<thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>')


def _hatch(pid):
    return (f'<pattern id="{pid}" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
            '<line class="hatch" x1="0" y1="0" x2="0" y2="6"/></pattern>')


def _compact(v):
    for lim, suf in ((10**9, 'B'), (10**6, 'M'), (10**3, 'k')):
        if v >= lim:
            return f'{round(v / lim, 2):g}{suf}'
    return f'{v:g}'


def _nice(v):
    """Round a positive number up to a short step (1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8) x 10^k."""
    mag = 10 ** (len(str(int(v))) - 1) if v >= 1 else 1
    return next(m * mag for m in (1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10) if m * mag >= v)


def _stamp(t):
    return datetime.datetime.fromtimestamp(t, UTC).strftime('%Y-%m-%d %H:%M UTC')


def _hhmm(t):
    return datetime.datetime.fromtimestamp(t, UTC).strftime('%H:%M UTC')


def _partial(start, buckets):
    """(index, covered fraction) of the day holding the ledger start when it is not midnight, else (None, 1).
    Same day rule as breakdown.trend_report: that day is covered; only the hours before `start` are unknown."""
    if start is None:
        return None, 1
    t = datetime.datetime.fromtimestamp(start, UTC)
    frac = (t.hour * 3600 + t.minute * 60 + t.second) / 86400
    for i, b in enumerate(buckets):
        if b['day'] == t.date().isoformat():
            return (i, 1 - frac) if frac and b['covered'] else (None, 1)
    return None, 1


def _partials(buckets, start, now):
    """{index: 'partial: ...'} for covered days that are not covered for all 24h: the ledger-start day (from HH:MM)
    and the day still running at generation time (to HH:MM)."""
    parts = {}
    si, _ = _partial(start, buckets)
    if si is not None:
        parts[si] = [f'from {_hhmm(start)}']
    if now is not None and buckets and buckets[-1]['covered'] and int(now) % 86400:
        if buckets[-1]['day'] == datetime.datetime.fromtimestamp(now, UTC).date().isoformat():
            parts.setdefault(len(buckets) - 1, []).append(f'to {_hhmm(now)}')
    return {i: 'partial: ' + ' '.join(p) for i, p in parts.items()}


def chart(buckets, start=None, now=None):
    """Bar chart of known weighted units per day at a fixed 1:1 pixel size (scrolls when narrow; text stays 12px).
    The y-axis is its own fixed column beside the scroll region. Days before ledger coverage are a hatched background
    band, never a bar; partial days (ledger-start day, today) are outlined bars labelled 'partial'."""
    n, top, right, ph, ax = len(buckets), 20, 10, 180, 64
    part = _partials(buckets, start, now)
    bottom = 46 if part else 30
    h = top + ph + bottom
    step = max(36, (900 - ax - right) / n)
    w = round(n * step + right)
    hi = max((b['weighted'] for b in buckets if b['weighted']), default=0)
    ymax = _nice(hi * 1.1) if hi else 1  # strictly above the tallest bar
    pi, cov = _partial(start, buckets)
    bands, run = [], None  # [x0, x1] of each unknown stretch, merged across neighbouring days
    for i, b in enumerate(buckets):
        x0, x1 = i * step, (i + 1) * step
        if not b['covered']:
            run = (run[0], x1) if run else (x0, x1)
            continue
        if i == pi:
            end = x0 + (1 - cov) * step
            run = (run[0], end) if run else (x0, end)
        if run:
            bands.append(run)
            run = None
    if run:
        bands.append(run)
    parts = []
    for x0, x1 in bands:
        lab = ''
        if x1 - x0 >= 110:
            cx, cy = (x0 + x1) / 2, top + ph / 2
            lab = (f'<rect class="pill" x="{cx - 45:.1f}" y="{cy - 12:.1f}" width="90" height="24" rx="6"/>'
                   f'<text class="lbl" x="{cx:.1f}" y="{cy + 4:.1f}" text-anchor="middle">not covered</text>')
        parts.append(f'<g><title>{e(NOT_COVERED)}</title><rect class="gap" x="{x0:.1f}" y="{top}" width="{x1 - x0:.1f}" height="{ph}"/>'
                     f'<rect fill="url(#hatch)" x="{x0:.1f}" y="{top}" width="{x1 - x0:.1f}" height="{ph}"/>{lab}</g>')
        if start is not None and pi is not None and abs(x1 - (pi * step + (1 - cov) * step)) < .01:
            parts.append(f'<line class="edge" x1="{x1:.1f}" y1="{top}" x2="{x1:.1f}" y2="{top + ph}"/>')  # ledger starts here
    grid = ''.join(f'<line class="grid" x1="0" y1="{y:.1f}" x2="{w - right}" y2="{y:.1f}"/>'
                   for y in (top, top + ph / 2))
    yax = ''.join(f'<text x="{ax - 8}" y="{y + 4:.1f}" text-anchor="end">{e(_compact(ymax * f))}</text>'
                  for f, y in ((1, top), (.5, top + ph / 2), (0, top + ph)))
    for i, b in enumerate(buckets):
        if not b['covered']:
            continue
        x, bw, wt = i * step + step * 0.12, step * 0.76, b['weighted']
        if i == pi:  # the bar starts after the unknown pre-start hours
            x = max(x, i * step + (1 - cov) * step + 3)
            bw = (i + 1) * step - step * 0.12 - x
        if wt is None:
            tip = f"{b['day']}: usage unknown ({b['calls']} calls)"
            parts.append(f'<g><title>{e(tip)}</title><rect class="gap" x="{x:.1f}" y="{top}" width="{bw:.1f}" height="{ph}"/>'
                         f'<text class="q" x="{x + bw / 2:.1f}" y="{top + ph / 2 + 5:.1f}" text-anchor="middle">?</text></g>')
            continue
        bh = max(wt / ymax * ph, 2) if wt else 0  # a non-zero day is never thinner than 2px; exact values are in the table
        tip = f"{b['day']}: {wt:,} weighted units, {b['calls']} calls"
        if i in part:
            tip += f", {part[i]} (not a full day)"
        if b['weighted_unknown_rows']:
            tip += f", {b['weighted_unknown_rows']} calls with unknown usage left out"
        cls = 'part' if i in part else 'bar'
        bar = f'<rect class="{cls}" x="{x:.1f}" y="{top + ph - bh:.1f}" width="{bw:.1f}" height="{bh:.1f}"/>' if bh else ''
        mark = f'<circle class="mark" cx="{x + bw / 2:.1f}" cy="{top - 9}" r="4"/>' if b['weighted_unknown_rows'] else ''
        parts.append(f'<g><title>{e(tip)}</title>{bar}{mark}</g>')
    ticks = ''.join(f'<text x="{(i + .5) * step:.1f}" y="{top + ph + 18}" text-anchor="middle">{e(b["day"][5:])}</text>'
                    + (f'<text x="{(i + .5) * step:.1f}" y="{top + ph + 34}" text-anchor="middle">partial</text>' if i in part else '')
                    for i, b in enumerate(buckets))
    label = f"Weighted units per day, {buckets[0]['day']} to {buckets[-1]['day']}"
    axis = (f'<svg class="chart" width="{ax}" height="{h}" viewBox="0 0 {ax} {h}" font-size="12" aria-hidden="true">'
            f'<text transform="translate(12 {top + ph / 2:.1f}) rotate(-90)" text-anchor="middle">weighted units</text>'
            f'{yax}<line class="axis" x1="{ax - .5}" y1="{top}" x2="{ax - .5}" y2="{top + ph}"/></svg>')
    return (f'<div class="cw">{axis}<div class="scroll cs" role="region" aria-label="Weighted units per day chart" tabindex="0">'
            f'<svg class="chart" width="{w}" height="{h}" viewBox="0 0 {w} {h}" font-size="12" role="img" aria-labelledby="ct">'
            f'<title id="ct">{e(label)}</title><defs>{_hatch("hatch")}</defs>{grid}'
            f'<line class="axis" x1="0" y1="{top + ph}" x2="{w - right}" y2="{top + ph}"/>'
            f'{"".join(parts)}{ticks}</svg></div></div>'
            # no JS: on a narrow screen the chart opens on the latest day, so say that earlier days are a scroll away
            f'<p class="hint">The chart opens on the latest day: scroll it sideways for earlier days.</p>')


def _sw(inner):
    return f'<svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">{inner}</svg>'


def has_unknown_day(buckets):
    return any(b['covered'] and b['weighted'] is None for b in buckets)


def legend(buckets, start=None, now=None):
    """Entries only for what the chart actually shows."""
    items = [(_sw('<rect class="sw" x="2" y="2" width="10" height="12"/>'), 'weighted units (known usage)')]
    if any(not b['covered'] for b in buckets) or _partial(start, buckets)[0] is not None:
        items.append((_sw('<defs>' + _hatch('hatch2') + '</defs><rect class="gap" x="1" y="1" width="12" height="12"/>'
                          '<rect fill="url(#hatch2)" x="1" y="1" width="12" height="12"/>'), NOT_COVERED))
    if _partials(buckets, start, now):
        items.append((_sw('<rect class="part" x="2" y="2" width="10" height="11"/>'), 'partial day (ledger starts or day still running)'))
    if any(b['covered'] and b['weighted_unknown_rows'] and b['weighted'] is not None for b in buckets):
        items.append((_sw('<circle class="mark" cx="7" cy="7" r="4"/>'), 'calls of unknown usage left out of the bar'))
    if has_unknown_day(buckets):
        items.append((_sw('<rect class="gap" x="1" y="1" width="12" height="12"/><text class="q" x="7" y="11" '
                          'text-anchor="middle" font-size="11">?</text>'), 'unknown-usage day (every call lacks usage)'))
    return '<ul class="legend">' + ''.join(f'<li>{i}<span>{e(t)}</span></li>' for i, t in items) + '</ul>'


def _projects(sessions, include_names):
    """[(label, sessions, weighted or None, unknown calls)] grouped from sessions_report rows, by known weighted desc."""
    g = defaultdict(list)
    for s in sessions:
        g[s['project']].append(s)
    ranked = sorted(g.items(), key=lambda kv: (-sum(s['weighted'] or 0 for s in kv[1]), kv[0]))
    out, k = [], 0
    for name, ss in ranked:
        count, unk = len(ss), sum(s['weighted_unknown_rows'] for s in ss)
        ws = [s['weighted'] for s in ss if s['weighted'] is not None]
        if include_names or name in ('unmatched', NO_PROJECT):
            label = name
        else:
            k += 1
            label = f'project {k}'
        out.append((label, count, sum(ws) if ws else None, unk))
    return out


def _recommendations(home, only, days, now, multipliers):
    """The top `tokenscope optimise` findings: titles, evidence level, size and action only (no paths, file names or
    session ids). A failure leaves a note; the rest of the report still renders."""
    from . import optimise as op
    try:
        doc = op.build(home, only, days, now, multipliers=multipliers)
    except Exception as exc:  # noqa: BLE001 - the report must render without recommendations
        return f'<h2>Recommendations</h2><p class="note">Not available ({e(type(exc).__name__)}).</p>'
    fs = doc['findings'][:op.DEFAULT_TOP]
    if not fs:
        return ('<h2>Recommendations</h2><p>' + ('No calls in this window.' if doc['conclusion'] == 'no_data' else
                'No sufficiently supported optimisation recommendation is available.') + '</p>')
    rows = [[f['priority'], op.clean(f['title'], 120), op._TIER_TEXT[f['status']].capitalize(),
             op._LEVEL_TEXT[f['evidence_level']], op._impact_line(f) or 'unknown', f['recommendation']['action'],
             f"tokenscope optimise --explain {f['id']}"] for f in fs]
    return ('<h2>Recommendations</h2><p class="note">From <code>tokenscope optimise</code>. Sizes overlap and are not additive; '
            'nothing is changed automatically. Verify a change before adopting it.</p>'
            + _table(f'Top {len(fs)} of {len(doc["findings"])} findings', ['#', 'Finding', 'Priority', 'Evidence', 'Size', 'Action',
                                                                           'Details'], rows, {0}))


def build(home, only=None, days=14, now=None, multipliers=None, include_session_ids=False, include_projects=False):
    """The report as one HTML string, or None when no ledger exists under `home`."""
    import time

    home, now = Path(home), time.time() if now is None else now
    names = [n for n, d in sources.profile_dirs(home, only) if (d / 'tokenscope' / 'ledger.sqlite3').is_file()]
    if not names:
        return None
    cfg = sources.load_config(home)
    mult = {**(cfg.get('multipliers') if isinstance(cfg.get('multipliers'), dict) else {}), **(multipliers or {})}
    days = max(1, min(int(days), bd.MAX_DAYS))
    rows, meta = sources.load_requests(home, only, now - (days + 1) * 86400), sources.load_sessions(home)
    start = sources.ledger_start(home, only)
    trend = bd.trend_report(rows, meta, days, now, mult, covered_from=start)
    # the KPIs, models and sessions cover the same calendar span as the chart: from UTC midnight of its first day
    first_day = datetime.datetime.fromisoformat(trend['buckets'][0]['day']).replace(tzinfo=UTC).timestamp()
    recent = [r for r in rows if r['started_at'] >= first_day]
    models = bd.models_report(recent, meta, mult)
    sess = bd.sessions_report(recent, meta, mult, 10**9)
    ids = {sources.sid8(r['session_id']): r['session_id'] for r in recent if r['session_id']}
    b = trend['buckets']
    left_out = models['weighted_unknown_rows']
    pi, _ = _partial(start, b)
    gen = datetime.datetime.fromtimestamp(now, UTC).strftime('%Y-%m-%d %H:%M UTC')
    nw = lambda t: f'<span class="nw">{e(t)}</span>'
    unc = sum(not d['covered'] for d in b)
    since = f' since ledger start ({_stamp(start)})' if start is not None and (unc or pi is not None) else ''
    kpis = [(f'recorded calls{since}' if since else 'calls in window', f"{models['calls']:,}", ''),
            ('weighted units, known usage' + (' (same period)' if since else ''), _n(models['weighted']), ''),
            (f"of the {models['calls']:,} recorded calls have unknown usage, left out", f'{left_out:,}', ' class="u"' if left_out else '')]
    if unc:
        kpis.append(('days not covered by the ledger (unknown, not zero)', f'{unc} of {len(b)}', ' class="u"'))
    stats = ''.join(f'<div{c}><dt>{e(k)}</dt><dd>{e(v)}</dd></div>' for k, v, c in kpis)
    partial = _partials(b, start, now)
    info = [('Generated', nw(gen)), ('Window', f"last {days} days (UTC days {nw(b[0]['day'])} to {nw(b[-1]['day'])})"),
            ('Ledger coverage starts', nw('unknown (no rows)' if start is None else _stamp(start))),
            ('Profiles', f'<details><summary>{len(names)} profile{"" if len(names) == 1 else "s"}</summary>'
                         f'{e(", ".join(names))}</details>')]
    meta_dl = ''.join(f'<dt>{e(k)}</dt><dd>{v}</dd>' for k, v in info)
    mrows = [[m['model'], f"{m['calls']:,}", _n(m['weighted']), 'unknown' if m['share_pct'] is None else f"{m['share_pct']}%",
              m['weighted_unknown_rows'], _pct(m['cache_read_share']), _n(m['avg_prompt_tokens']), _s(m['latency_p50_s']),
              _s(m['latency_p95_s'])] for m in models['models']]
    trows = [[d['day'], ('not covered by the ledger \u2014 unknown', 5)] if not d['covered'] else
             [d['day'], f"{d['calls']:,}", _n(d['weighted']), d['weighted_unknown_rows'], _n(d['input_tokens']),
              partial.get(i, 'covered')]
             for i, d in enumerate(b)]
    top = sess['sessions'][:SESSIONS]
    srows = [[ids.get(s['session'], s['session']) if include_session_ids else s['session'], s['profile'], s['model'],
              f"{s['calls']:,}", _n(s['weighted']), s['weighted_unknown_rows'], _n(s['peak_prompt_tokens']),
              s['first_call'], s['last_call']] for s in top]
    prows = [[lab, f'{c:,}', _n(w), u] for lab, c, w, u in _projects(sess['sessions'], include_projects)]
    sections = [
        _recommendations(home, only, days, now, multipliers),
        f'<h2>Weighted units per day</h2>{chart(b, start, now)}{legend(b, start, now)}'
        + ('<p class="note">A covered day whose calls all lack usage is shown as "?".</p>' if has_unknown_day(b) else ''),
        '<h2>Daily trend (UTC)</h2>' + _table('Per UTC day, the same data as the chart', ['Day', 'Calls', 'Weighted units', 'Unknown-usage calls', 'Input tokens', 'Ledger'], trows, {1, 2, 3, 4}),
        '<h2>Models</h2>' + (_table(f'Models, last {days} days', ['Model', 'Calls', 'Weighted units', 'Share', 'Unknown-usage calls',
                                                                  'Cache-read share', 'Avg prompt tokens', 'p50', 'p95'], mrows,
                                    set(range(1, 9))) if mrows else '<p>No calls in this window.</p>'),
        f'<h2>Top sessions</h2><p class="note">Top {len(top)} of {sess["total_sessions"]} sessions by known weighted units. '
        f'{"Full session ids are included." if include_session_ids else "Ids are 8-character hashes."}</p>' +
        (_table('Top sessions', ['Session', 'Profile', 'Model', 'Calls', 'Weighted units', 'Unknown-usage calls', 'Peak prompt tokens',
                                 'First call', 'Last call'], srows, {3, 4, 5, 6}) if srows else '<p>No sessions in this window.</p>'),
        '<h2>Projects</h2><p class="note">' + ('Project names are included.' if include_projects else
                                               'Names are hidden; use --include-projects to show them.') + '</p>' +
        (_table('Projects (sessions grouped by project)', ['Project', 'Sessions', 'Weighted units', 'Unknown-usage calls'], prows,
                {1, 2, 3}) if prows else '<p>No sessions in this window.</p>')]
    return (f'<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
            f'<meta http-equiv="Content-Security-Policy" content="{CSP}">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><title>TokenScope report</title>'
            f'<style>{CSS}</style></head><body><h1>TokenScope report</h1>'
            '<p class="proxy"><strong>Weighted units are a proxy, not billing.</strong></p>'
            f'<dl class="stats">{stats}</dl><dl class="meta">{meta_dl}</dl>{"".join(sections)}'
            '<p class="note">Unknown means the ledger did not record it; it is never counted as zero. Generated offline by '
            'tokenscope from the local ledger.</p></body></html>\n')


def run(args):
    if not args.out and not args.stdout:
        print('tokenscope: report needs --out PATH or --stdout', file=sys.stderr)
        return 2
    home = sources.hermes_home(args.home)
    text = build(home, args.profile, args.days, None, getattr(args, 'multipliers', None), args.include_session_ids,
                 args.include_projects)
    if text is None:
        print(f'tokenscope: no ledger under {home} yet. Install and enable the plugin, restart Hermes, make one call; '
              'or pass --home <hermes home>.', file=sys.stderr)
        return 3
    if args.stdout:
        out = getattr(sys.stdout, 'buffer', None)
        if out is None:
            sys.stdout.write(text)
        else:  # UTF-8 bytes whatever the console codepage
            sys.stdout.flush()
            out.write(text.encode('utf-8'))
            out.flush()
        return 0
    try:
        export.write_atomic(args.out, text, args.force)
    except FileExistsError:
        print(f'tokenscope: {args.out} exists; pass --force to overwrite', file=sys.stderr)
        return 2
    except OSError as exc:
        print(f'tokenscope: could not write {args.out}: {exc}', file=sys.stderr)
        return 2
    print(f'tokenscope: wrote report to {args.out}', file=sys.stderr)
    return 0
