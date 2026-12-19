"""The simpler standalone dashboard: honest 'not assessed' states, the context warning, plain findings, the agent picker."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from test_anomalies import NOW as A_NOW, home_of
from test_v2 import NOW, call, make_home
from tokenscope import dashboard_data as dd

WEB = Path(__file__).resolve().parents[1] / 'tokenscope' / 'web'


# ---- unusual activity: zero is only shown when something was scored ----

def test_short_history_is_insufficient_not_zero(tmp_path):
    d = dd.anomalies_report(home_of(tmp_path, oldest=5), days=14, now=A_NOW)
    assert d['summary']['metrics_scored'] == 0 and d['summary']['days_flagged'] == 0
    assert d['assessment']['days'] == 'insufficient_history'  # "0 unusual days" would be false comfort


def test_long_quiet_history_is_assessed_zero(tmp_path):
    d = dd.anomalies_report(home_of(tmp_path, oldest=30), days=14, now=A_NOW)
    assert d['summary']['metrics_scored'] > 0 and d['summary']['days_flagged'] == 0
    assert d['assessment']['days'] == 'assessed'


@pytest.mark.parametrize('s, want', [
    (dict(metrics_scored=0, sessions_considered=0, sessions_unscored=0), dict(days='insufficient_history', sessions='nothing_to_assess')),
    (dict(metrics_scored=0, sessions_considered=4, sessions_unscored=4), dict(days='insufficient_history', sessions='insufficient_history')),
    (dict(metrics_scored=9, sessions_considered=4, sessions_unscored=1), dict(days='assessed', sessions='assessed')),
])
def test_assessment_states(s, want):
    assert dd.assessment(s) == want


def _node_eval(fn_name, src_names, expr):
    node = shutil.which('node')
    if not node:
        pytest.skip('node not installed')
    js = (WEB / 'app.js').read_text(encoding='utf-8')
    parts = []
    for name in src_names:  # pull top-level function declarations out of the module, no DOM needed
        m = re.search(rf'^function {name}\(.*?^}}\n', js, re.S | re.M)
        assert m, name
        parts.append(m.group(0))
    prog = '\n'.join(parts) + f'\nprocess.stdout.write(JSON.stringify({expr}));'
    # node writes UTF-8; decode it as such (Windows runners default to a legacy code page)
    run = subprocess.run([node, '-e', prog], capture_output=True, encoding='utf-8', check=True, timeout=30)
    return json.loads(run.stdout)


def test_page_line_never_says_zero_when_nothing_was_scored():
    unscored = dict(summary=dict(days_flagged=0, sessions_flagged=0), assessment=dict(days='insufficient_history', sessions='insufficient_history'))
    lead, assessed, _ = _node_eval('anomalyLine', ['anomalyLine'], f'anomalyLine({json.dumps(unscored)})')
    assert lead == 'Not enough history yet to assess unusual activity' and not assessed and '0' not in lead
    partly = dict(summary=dict(days_flagged=0, sessions_flagged=0), assessment=dict(days='insufficient_history', sessions='assessed'))
    lead, assessed, sub = _node_eval('anomalyLine', ['anomalyLine'], f'anomalyLine({json.dumps(partly)})')
    assert lead == '0 unusual sessions' and assessed and 'days' in sub and 'unusual day' not in lead
    scored = dict(summary=dict(days_flagged=2, sessions_flagged=1), assessment=dict(days='assessed', sessions='assessed'))
    assert _node_eval('anomalyLine', ['anomalyLine'], f'anomalyLine({json.dumps(scored)})')[0] == '2 unusual days \u00b7 1 unusual session'


# ---- context status: a warning only for a live chat past a threshold, always with its measurement time ----

def test_context_attention_and_measured_time(tmp_path):
    home = make_home(tmp_path)
    call(home / 'tokenscope' / 'ledger.sqlite3', 9, 'hub', NOW - 5, NOW - 4, 125_000)  # hub chat over the soon threshold
    c = dd.context(home, now=NOW)
    assert c['attention']['status'] == 'handoff soon' and c['attention']['context_tokens'] == 125_000
    assert all(re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ', x['measured_at']) for x in c['chats'])


def test_idle_chat_is_never_a_warning(tmp_path):
    chats = [dict(status='idle', context_tokens=155_000), dict(status='ok', context_tokens=10)]
    assert dd.attention(chats) is None
    hot = [dict(status='handoff soon', context_tokens=140_000), dict(status='handoff now', context_tokens=151_000), dict(status='idle', context_tokens=159_000)]
    assert dd.attention(hot)['status'] == 'handoff now'


def test_no_chats_means_no_attention(tmp_path):
    c = dd.context(tmp_path / 'empty', now=NOW)
    assert c['chats'] == [] and c['attention'] is None and c['status'] == 'unknown'


# ---- findings: plain card on top, the engine's evidence kept for the disclosure ----

def _finding(**kw):
    f = dict(rule='R04', status='candidate', title='Large cache writes follow idle gaps', scope=dict(association='idle'),
             impact=dict(metric='cache_write_tokens', value=1_600_000, qualifier='observed', share_of_window_input=0.002),
             evidence_level='observed')
    f.update(kw)
    return f


def test_plain_finding_keeps_numbers_and_evidence_level():
    p = dd.plain(_finding(), 7)
    assert p['headline'] == 'Cache may be rebuilding after idle periods'
    assert p['observation'] == '1.6M cache-write tokens followed idle gaps in the last 7 days (0.2% of input tokens).'
    assert p['measured'] and p['evidence'] == 'Observed in your data'
    inferred = dd.plain(_finding(scope=dict(association='context_rewrite'), evidence_level='inferred',
                                 impact=dict(metric='cache_write_tokens', value=17e6, qualifier='upper_bound', share_of_window_input=0.02)), 1)
    assert inferred['observation'].startswith('up to 17M ') and 'last 1 day ' in inferred['observation']
    assert 'shorter prompt (possibly' in inferred['observation']  # the observed change; the cause stays hedged
    assert not inferred['measured'] and 'not verified' in inferred['evidence']


def test_plain_finding_falls_back_and_never_claims_money():
    p = dd.plain(_finding(rule='R99', scope={}, title='Engine title', impact=dict(metric='odd_metric', value=3, qualifier='estimate')), 7)
    assert p['headline'] == 'Engine title' and p['observation'] == 'odd metric: about 3 in the last 7 days.'
    assert dd.plain(_finding(impact=dict(metric='x', value=None, qualifier='observed')), 7)['observation'] is None
    text = json.dumps([dd.PLAIN, dd.OBSERVED, dd.METRIC_WORDS, dd.ORDER_NOTE]).lower()
    assert '$' not in text and 'saving' not in text and 'save ' not in text and 'cost' not in text


def test_optimise_route_adds_plain_and_detail(tmp_path):
    r = dd.optimise(make_home(tmp_path), now=NOW)
    assert r['order'] == dd.ORDER_NOTE
    for f in r['findings']:
        assert {'plain', 'reason', 'tradeoffs', 'cause', 'alternatives', 'title', 'impact', 'action'} <= set(f)


def test_models_explains_weighted_units(tmp_path):
    m = dd.models(make_home(tmp_path), now=NOW)
    assert m['weights'] == dd.DEFAULT_WEIGHTS  # the page builds its formula from this, so it cannot drift from the code
    assert m['model_multipliers'] is False


# ---- the page: a compact picker and disclosures instead of walls ----

def test_page_has_accessible_picker_and_disclosures():
    html = (WEB / 'index.html').read_text(encoding='utf-8')
    js = (WEB / 'app.js').read_text(encoding='utf-8')
    found = re.search(r'<button[^>]*id="agent-btn"[^>]*>', html)
    assert found
    btn = found.group(0)
    assert 'aria-expanded="false"' in btn and 'aria-controls="agent-panel"' in btn
    assert '<label class="pl" for="agent-q">' in html and 'id="sources"' not in html
    assert html.index('id="sec-attention"') < html.index('id="h-over"') < html.index('id="h-where"') < html.index('id="h-adv"')
    for text in ('All agents', 'Show all (', 'Why am I seeing this?', 'View all models', 'View session details', 'Show exact values',
                 'Per-agent context and thresholds', 'How is this calculated?', 'not a bill'):
        assert text in js, text
    assert "type: 'radio'" in js  # single choice, like the single `source` the server accepts
    assert "e.key === 'Escape'" in js and "e.key === 'ArrowDown'" in js
    assert "addEventListener('change'" not in js  # arrowing through the radios must not apply (and refresh) each one


def test_page_line_without_assessment_field_derives_it_like_the_server():
    old = dict(summary=dict(days_flagged=0, sessions_flagged=0, metrics_scored=0, sessions_considered=3, sessions_unscored=3))
    lead, assessed, _ = _node_eval('anomalyLine', ['anomalyLine'], f'anomalyLine({json.dumps(old)})')
    assert not assessed and '0' not in lead
