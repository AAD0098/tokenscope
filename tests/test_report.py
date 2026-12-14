"""tokenscope report: self-contained HTML, escaping, unknown days, privacy defaults, file/stdout handling."""
import io
import os
import re
import sqlite3
import sys

import pytest

from test_breakdown import T0, home_with
from test_budgets import call as bcall
from test_v2 import call
from tokenscope import report
from tokenscope.cli import main

NASTY = '<script>alert(1)</script>'
QUOTE = '" onload=x'


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr('time.time', lambda: T0)
    return home_with(tmp_path)


def page(home, **kw):
    return report.build(home, None, kw.pop('days', 14), T0, **kw)


def test_self_contained_and_accessible(home):
    out = page(home)
    for bad in ('http://', 'https://', '<script', '<link', ' src=', 'url(http', '@import', '<img', '<iframe'):
        assert bad not in out
    assert "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'" in out
    assert 'Weighted units are a proxy, not billing.' in out and 'Generated' in out and '2026-12-10 12:00 UTC' in out
    assert out.count('<caption>') == 5 and 'tokenscope optimise --explain R' in out and '<th scope="col"' in out and '<svg' in out and '<title id="ct">' in out
    assert 'prefers-color-scheme:dark' in out and 'font-variant-numeric:tabular-nums' in out and 'overflow-x:auto' in out
    assert 'gradient' not in out.replace('url(#hatch)', '') and 'animation' not in out


def test_uncovered_days_are_unknown_not_zero(home):
    out = page(home)
    # ledger starts 3 days before T0: 14-day window has 10 uncovered days, each an 'unknown' table row
    assert out.count('<td class="mute" colspan="5">not covered by the ledger \u2014 unknown</td>') == 10  # one muted cell per row
    assert 'Ledger coverage starts' in out and 'class="mark"' in out  # a covered day has calls with unknown usage
    assert 'unknown' in out


def svg_chart(out):
    return re.search(r'<svg class="chart"[^>]*role="img".*?</svg>', out, re.S).group(0)


def test_kpis_are_scoped_to_covered_calls(home):
    out = page(home)
    assert re.search(r'recorded calls since ledger start \(\d{4}-\d\d-\d\d \d\d:\d\d UTC\)', out)
    assert 'calls in window' not in out and 'weighted units, known usage (same period)' in out
    assert re.search(r'of the [\d,]+ recorded calls have unknown usage, left out', out)
    assert '<dd>10 of 14</dd>' in out and 'days not covered by the ledger (unknown, not zero)' in out


def test_uncovered_days_are_a_background_band_not_value_bars(home):
    svg = svg_chart(page(home))
    bars = re.findall(r'<rect class="(?:bar|part)" [^>]*height="([\d.]+)"', svg)
    assert 0 < len(bars) <= 4  # only covered days are drawn as bars (14 days, 10 uncovered)
    assert 'class="unk"' not in svg and 'stroke-dasharray="3 2"' not in svg
    assert svg.count('<rect class="gap"') >= 1 and 'not covered</text>' in svg
    band = re.search(r'<rect class="gap" x="([\d.]+)" y="\d+" width="([\d.]+)"', svg)
    assert float(band.group(1)) == 0.0  # the band starts at the plot's left edge and spans the uncovered days
    assert all(float(h) >= 2 for h in bars)
    assert 'class="pill"' in svg and 'class="edge"' in svg  # label on a background pill; line where the ledger starts


def test_partial_days_in_chart_table_and_legend(home):
    out = page(home)
    assert out.count('<td>partial: from ') == 1 and out.count('<td>partial: to 12:00 UTC</td>') == 1  # same day rule as trend_report
    assert out.count('<td>covered</td>') == 2
    svg = svg_chart(out)
    assert svg.count('>partial</text>') == 2 and svg.count('<rect class="part"') == 2 and 'not a full day' in svg
    assert 'partial day (' in out.split('<ul class="legend">')[1].split('</ul>')[0]


def test_y_axis_is_a_fixed_titled_column_with_headroom(home):
    out = page(home)
    axis = out.split('<div class="cw">')[1].split('</svg>')[0]
    assert 'weighted units</text>' in axis and 'rotate(-90)' in axis and re.search(r'>\d+(\.\d+)?[kMB]?</text>', axis)
    assert '<div class="scroll cs"' in out.split('</svg>', 1)[1]  # the scroll region holds the plot, not the labels
    for hi in (95, 100, 49, 1000, 9.5):
        assert report._nice(hi * 1.1) > hi
    assert report._compact(report._nice(1.1 * 2000) / 2) == '1.25k'


def test_unknown_day_note_only_when_such_a_day_exists(home):
    assert 'shown as "?"' not in page(home)
    unk = dict(day='2026-12-01', covered=True, weighted=None, weighted_unknown_rows=2, calls=2)
    assert report.has_unknown_day([unk]) and not report.has_unknown_day([dict(unk, weighted=5)])


def test_legend_icons_are_sized_and_conditional(home):
    out = page(home)
    legend = re.search(r'<ul class="legend">.*?</ul>', out, re.S).group(0)
    svgs = re.findall(r'<svg [^>]*>', legend)
    assert len(svgs) >= 3 and all('width="14"' in s and 'height="14"' in s for s in svgs)
    assert 'weighted units (known usage)' in legend and 'unknown-usage day' not in legend  # no such day here
    assert report.legend([dict(day='2026-12-01', covered=True, weighted=None, weighted_unknown_rows=2, calls=2)]).count('<svg') == 2


def test_chart_text_is_at_least_11px_and_axis_is_compact(home):
    out = page(home)
    svg = svg_chart(out)
    assert re.search(r'>\d+(\.\d+)?[kMB]?</text>', out.split('<div class="cw">')[1].split('</svg>')[0])  # labels sit in the axis column
    sizes = [float(s) for s in re.findall(r'font-size[:=]"?(\d+(?:\.\d+)?)', svg)]
    sizes += [float(s) for s in re.findall(r'\.chart text\{[^}]*font-size:(\d+)px', report.CSS)]
    assert sizes and min(sizes) >= 11
    assert re.search(r'width="(\d+)"', svg) and int(re.search(r'<svg class="chart" width="(\d+)"', svg).group(1)) >= 500
    assert re.search(r'>\d\d-\d\d</text>', svg)


def test_summary_row_and_profiles_disclosure(home):
    out = page(home)
    assert 'class="stats"' in out and 'recorded calls since' in out and '<details><summary>' in out and 'white-space:nowrap' in out


def test_deterministic(home):
    assert page(home) == page(home)
    assert page(home, multipliers={'opus': 2}) != page(home)


def meta_session(home, sid, model, cwd=None):
    with sqlite3.connect(home / 'state.db') as c:
        c.execute('INSERT INTO sessions VALUES (?,?,?,?,?)', (sid, model, cwd, cwd, None))


def test_escaping(tmp_path):
    home = home_with(tmp_path)
    (home / 'profiles' / 'a&b').mkdir()  # the ledger keeps only identifier-shaped model names; state.db names are free text
    ledger = home / 'profiles' / 'a&b' / 'tokenscope' / 'ledger.sqlite3'
    call(ledger, 90, 'nasty-session', T0 - 50, T0 - 49, 100)
    call(ledger, 91, 'q-session', T0 - 40, T0 - 39, 100)
    meta_session(home, 'nasty-session', NASTY, '/x/' + NASTY)
    meta_session(home, 'q-session', QUOTE, '/x/' + QUOTE)
    for kw in ({}, {'include_projects': True, 'include_session_ids': True}):
        out = page(home, **kw)
        assert '<script' not in out and QUOTE not in out and NASTY not in out
        assert '&lt;script&gt;alert(1)&lt;/script&gt;' in out and '&quot; onload=x' in out and 'a&amp;b' in out
    assert '<td>&lt;script&gt;' in page(home)  # model still shown, as text
    assert '&quot; onload=x' not in page(home).split('<h2>Projects</h2>')[1]  # project names stay hidden by default
    assert '&quot; onload=x' in page(home, include_projects=True).split('<h2>Projects</h2>')[1]


def test_privacy_defaults(home, tmp_path):
    out = page(home)
    assert str(tmp_path) not in out and 'C:\\' not in out and 'C:/' not in out and 'proj</td>' not in out
    assert not any(s in out for s in ('hubsession', 'kidsession', 'othersession', 'state.db', 'ledger.sqlite3'))
    assert 'project 1' in out and report.sources.sid8('hubsession') in out
    full = page(home, include_session_ids=True, include_projects=True)
    assert 'hubsession' in full and 'proj</td>' in full and 'project 1' not in full
    assert str(tmp_path) not in full and 'C:\\' not in full


def test_cli_out_force_and_exit_codes(home, tmp_path, capsys):
    dest = tmp_path / 'r.html'
    assert main(['report', '--home', str(home), '--out', str(dest)]) == 0
    text = dest.read_text(encoding='utf-8')
    assert text.startswith('<!DOCTYPE html>') and 'Weighted units are a proxy' in text
    dest.write_text('keep', encoding='utf-8')
    assert main(['report', '--home', str(home), '--out', str(dest)]) == 2 and dest.read_text() == 'keep'
    assert 'pass --force' in capsys.readouterr().err
    assert main(['report', '--home', str(home), '--out', str(dest), '--force']) == 0 and dest.read_text(encoding='utf-8') == text
    assert main(['report', '--home', str(home)]) == 2  # neither --out nor --stdout
    assert main(['report', '--home', str(tmp_path / 'empty'), '--out', str(tmp_path / 'x.html')]) == 3
    assert not (tmp_path / 'x.html').exists()
    with pytest.raises(SystemExit) as e:
        main(['report', '--home', str(home), '--out', str(dest), '--stdout'])
    assert e.value.code == 2


def test_cli_stdout_is_utf8_bytes_on_cp1252(home, monkeypatch):
    call(home / 'tokenscope' / 'ledger.sqlite3', 95, 'uni', T0 - 30, T0 - 29, 100)
    meta_session(home, 'uni', 'mod\u00e9l\u20ac')
    buf = io.BytesIO()
    monkeypatch.setattr(sys, 'stdout', io.TextIOWrapper(buf, encoding='cp1252', errors='strict'))
    assert main(['report', '--home', str(home), '--stdout']) == 0
    sys.stdout.flush()
    assert 'mod\u00e9l\u20ac' in buf.getvalue().decode('utf-8')
    assert re.search(rb'<meta charset="utf-8">', buf.getvalue())


def test_narrow_screen_scroll_hint_is_css_only(home):
    out = page(home)
    assert 'class="hint"' in out and '@media (max-width:940px){.hint{display:block}}' in out and '<script' not in out


def test_report_kpis_cover_the_same_calendar_span_as_the_chart(home):
    def kpi_calls(out):
        m = re.search(r'<dt>(?:recorded calls[^<]*|calls in window)</dt><dd>([\d,]+)</dd>', out)
        assert m, out[:300]
        return int(m.group(1).replace(',', ''))
    before = kpi_calls(page(home, days=2))
    # 2026-12-08 18:00 UTC: inside a rolling 48h window from T0 (12-10 12:00) but before the chart's first day (12-09)
    bcall(home / 'tokenscope' / 'ledger.sqlite3', 778, T0 - 42 * 3600)
    assert kpi_calls(page(home, days=2)) == before


def test_report_out_failure_exits_2_and_leaves_no_temp_file(home, tmp_path, capsys):
    sub = tmp_path / 'sub'
    sub.mkdir()
    (sub / 'taken').mkdir()  # the final name is a directory: the replace fails after the temp file was written
    listing = sorted(os.listdir(sub))
    assert main(['report', '--home', str(home), '--out', str(sub / 'taken'), '--force']) == 2
    assert 'could not write' in capsys.readouterr().err and sorted(os.listdir(sub)) == listing
    assert main(['report', '--home', str(home), '--out', str(sub / 'missing' / 'r.html')]) == 2
    assert sorted(os.listdir(sub)) == listing
