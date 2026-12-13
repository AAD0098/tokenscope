import json
import sqlite3
import subprocess
import sys
import time

import pytest

from tokenscope import cachesim as cs
from tokenscope import sources
from tokenscope.cli import main
from test_v2 import call

NOW = time.time()
H = 3600.0
SENTINEL = 'zq-sentinel-7731'
ANSWER_A = 'the invoice total is computed by summing every line item and then applying the regional tax rate'
ANSWER_B = 'completely unrelated words about weather gardens and holiday plans for the whole family this summer'


class Home:
    """Synthetic home: state.db messages + ledger rows. Each turn spends 1000 input + 100 output tokens (units 1500 at x1)."""

    def __init__(self, tmp_path, active=True, summary=True):
        self.home = tmp_path / 'hermes'
        self.home.mkdir(parents=True)
        self.db = sqlite3.connect(self.home / 'state.db')
        cols = 'session_id TEXT, role TEXT, content TEXT, tool_calls TEXT, timestamp REAL, id INTEGER PRIMARY KEY AUTOINCREMENT'
        self.db.executescript(f'CREATE TABLE sessions (id TEXT PRIMARY KEY, model TEXT, cwd TEXT, git_repo_root TEXT, parent_session_id TEXT);'
                              f'CREATE TABLE messages ({cols}{", active INTEGER DEFAULT 1" if active else ""}'
                              f'{", _compressed_summary INTEGER DEFAULT 0" if summary else ""})')
        self.n, self.active, self.summary = 0, active, summary

    def turn(self, sid, ago_h, user, answer=ANSWER_A, model='big', tools=False, usage=True, ledger=True):
        t = NOW - ago_h * H
        self.db.execute('INSERT INTO messages (session_id, role, content, tool_calls, timestamp) VALUES (?,?,?,?,?)', (sid, 'user', user, None, t))
        if tools:
            self.db.execute('INSERT INTO messages (session_id, role, content, tool_calls, timestamp) VALUES (?,?,?,?,?)',
                            (sid, 'assistant', '', '[{"id": "c1"}]', t + 1))
        self.db.execute('INSERT INTO messages (session_id, role, content, tool_calls, timestamp) VALUES (?,?,?,?,?)', (sid, 'assistant', answer, None, t + 2))
        if ledger:
            self.n += 1
            extra = {} if usage else {'usage': None}
            call(self.home / 'tokenscope' / 'ledger.sqlite3', f'c{self.n}', sid, t + 0.5, t + 1.5, 1000, out=100, model=model, **extra)
        self.db.commit()
        return self

    def raw(self, sid, ago_h, role, content, active=1, summary=0):
        extra = (', active' if self.active else '') + (', _compressed_summary' if self.summary else '')
        vals = ((active,) if self.active else ()) + ((summary,) if self.summary else ())
        self.db.execute(f'INSERT INTO messages (session_id, role, content, timestamp{extra}) VALUES (?,?,?,?{",?" * len(vals)})',
                        (sid, role, content, NOW - ago_h * H, *vals))
        return self

    def parent(self, sid, parent):
        self.db.execute('INSERT INTO sessions (id, parent_session_id) VALUES (?, ?)', (sid, parent))
        return self

    def run(self, **kw):
        self.db.close()
        since = NOW - 30 * 86400
        turns = cs.load_turns(self.home, None, since)
        rows = sources.load_requests(self.home)
        args = dict(thresholds=[1.0, 0.9, 0.7], mult={'big': 1.0, 'small': 0.5})
        args.update(kw)
        return cs.simulate(turns, rows, {}, args.pop('mult'), args.pop('thresholds'), **args)


def block(d, th):
    return next(b for b in d['thresholds'] if b['threshold'] == th)


def test_exact_hit_and_normalisation(tmp_path):
    h = Home(tmp_path).turn('a', 10, 'How is the invoice total computed?').turn('b', 5, '  how is  the INVOICE total computed？')
    d = h.run()
    b = block(d, 1.0)
    assert d['turns_eligible'] == 2 and b['exact_hits'] == 1 and b['hits'] == 1 and b['divergent_hits'] == 0
    assert b['optimistic_saving_units'] == b['net_saving_units'] == 1500 and b['optimistic_pct_of_eligible_units'] == 50.0


def test_near_hit_needs_threshold(tmp_path):
    q1 = 'explain how the invoice tax rate is applied to each line item in the billing module'
    q2 = 'explain how the invoice tax rate is applied to every line item in the billing module'  # 6 of 14 shingles shared => ~0.43
    q3 = 'explain how the invoice tax rate is applied to each line item in the billing code'  # high overlap
    d = Home(tmp_path).turn('a', 10, q1).turn('b', 8, q3).turn('c', 6, q2).run(thresholds=[1.0, 0.8, 0.3])
    assert block(d, 1.0)['hits'] == 0
    assert block(d, 0.8)['near_hits'] == 1 and block(d, 0.3)['near_hits'] == 2 and block(d, 0.3)['exact_hits'] == 0


def test_followup_tool_mutable_exclusions_and_lift_flags(tmp_path):
    h = Home(tmp_path)
    h.turn('a', 20, 'what does the parser do').turn('a', 19, 'what does the parser do')  # second is a follow-up in session a
    h.turn('b', 18, 'summarise the billing module', tools=True)
    h.turn('c', 17, 'summarise the billing module', tools=True)  # first turn of c, tools
    h.turn('d', 16, 'what is the latest build status')
    h.turn('e', 15, 'what is the latest build status')
    d = h.run()
    assert d['exclusions'] == dict(followup=1, tool_dependent=2, mutable=2, empty_text=0, unknown_cost=0)
    assert d['turns'] == 6 and d['turns_eligible'] == 1
    assert d['redundant_but_excluded']['followup']['turns'] == 1 and d['redundant_but_excluded']['tool_dependent']['turns'] == 1
    assert d['redundant_but_excluded']['mutable']['turns'] == 1 and d['redundant_but_excluded']['mutable']['units'] == 1500
    h2 = Home(tmp_path / 'x')
    h2.turn('a', 20, 'what does the parser do').turn('a', 19, 'what does the parser do')
    d2 = h2.run(followups=True)
    assert d2['exclusions']['followup'] == 0 and block(d2, 1.0)['exact_hits'] == 1


def test_tool_turns_lift_and_mutable_word_boundaries(tmp_path):
    h = Home(tmp_path).turn('a', 20, 'summarise the billing module', tools=True).turn('b', 19, 'summarise the billing module', tools=True)
    h.turn('c', 18, 'explain knowledge of unknown nowhere').turn('d', 17, 'explain knowledge of unknown nowhere')  # contains 'now' inside words only
    d = h.run(tool_turns=True)
    assert d['exclusions']['tool_dependent'] == 0 and d['exclusions']['mutable'] == 0 and block(d, 1.0)['exact_hits'] == 2


def test_ttl_and_model_keying(tmp_path):
    h = Home(tmp_path).turn('a', 300, 'same question').turn('b', 10, 'same question')  # 290 h apart > 168 h
    assert block(h.run(), 1.0)['hits'] == 0
    h = Home(tmp_path / 'y')
    h.turn('a', 300, 'same question').turn('b', 10, 'same question')
    assert block(h.run(ttl_hours=400), 1.0)['hits'] == 1
    h = Home(tmp_path / 'z')
    h.turn('a', 10, 'same question', model='big').turn('b', 9, 'same question', model='small')
    assert block(h.run(), 1.0)['hits'] == 0


def test_divergent_answer_reduces_net_saving(tmp_path):
    h = Home(tmp_path).turn('a', 10, 'same question', answer=ANSWER_A).turn('b', 9, 'same question', answer=ANSWER_B)
    b = block(h.run(), 1.0)
    assert b['hits'] == 1 and b['divergent_hits'] == 1 and b['optimistic_saving_units'] == 1500 and b['net_saving_units'] == -1500


def test_net_saving_mixed_agree_and_divergent(tmp_path):
    h = Home(tmp_path).turn('a', 10, 'q one', answer=ANSWER_A).turn('b', 9, 'q one', answer=ANSWER_A)
    h.turn('c', 8, 'q two', answer=ANSWER_A).turn('d', 7, 'q two', answer=ANSWER_B)
    b = block(h.run(), 1.0)
    assert b['hits'] == 2 and b['divergent_hits'] == 1 and b['optimistic_saving_units'] == 3000 and b['net_saving_units'] == 0.0  # +1500 -1500
    h = Home(tmp_path / 'm')
    h.turn('a', 10, 'q one', answer=ANSWER_A).turn('b', 9, 'q one', answer=ANSWER_A).turn('c', 8, 'q one', answer=ANSWER_A)
    h.turn('d', 7, 'q two', answer=ANSWER_A).turn('e', 6, 'q two', answer=ANSWER_B)
    b = block(h.run(), 1.0)
    assert b['hits'] == 3 and b['divergent_hits'] == 1 and b['net_saving_units'] == 1500.0


def test_unknown_usage_counted_not_priced(tmp_path):
    h = Home(tmp_path).turn('a', 10, 'q one', usage=False).turn('b', 9, 'q one').turn('c', 8, 'q one')
    h.turn('d', 7, 'q two', usage=False)
    h.turn('e', 6, 'q one', usage=False)
    d = h.run()
    b = block(d, 1.0)
    assert d['exclusions']['unknown_cost'] == 3 and d['turns_unknown_cost'] == 3 and d['turns_eligible'] == 2
    # the unpriced first turn fills the cache (b and c hit it); the unpriced hit (e) is never counted as a saving
    assert d['all_turn_units'] == 3000 and b['exact_hits'] == 2 and b['unknown_cost_hits_not_counted'] == 1
    assert b['optimistic_saving_units'] == 3000


def test_unknown_cost_repeat_among_excluded_is_counted_not_added(tmp_path):
    h = Home(tmp_path).turn('a', 10, 'same question').turn('a', 9, 'same question', usage=False)
    r = h.run()['redundant_but_excluded']['followup']
    assert r == dict(turns=0, units=0.0, unknown_cost_turns=1)


def test_missing_active_and_summary_columns(tmp_path):
    h = Home(tmp_path, active=False, summary=False).turn('a', 10, 'same question').turn('b', 9, 'same question')
    assert block(h.run(followups=True), 1.0)['exact_hits'] == 1


def test_compressed_summary_row_is_not_a_turn(tmp_path):
    h = Home(tmp_path).turn('a', 10, 'same question')
    h.db.execute("INSERT INTO messages (session_id, role, content, timestamp, _compressed_summary) VALUES ('a','user','summary of earlier work',?,1)", (NOW - 9 * H,))
    h.db.commit()
    assert h.run()['turns'] == 1


def timed_run(n):
    """n distinct turns that all share one common phrase (every one of its shingles is in every cache entry)."""
    rows, turns = [], []
    for i in range(n):
        text = 'please review the following code carefully and then explain it ' + ' '.join(f'u{i}{c}' for c in 'xyzw')
        t = NOW - 3600 * 100 + i
        turns.append(dict(profile='p', session=f's{i}', ts=t, end=None, text=cs.normalize(text), answer=cs.words('answer'), tools=False, first=True))
        rows.append(dict(session_id=f's{i}', started_at=t + 0.5, kind='main', model='big', input_tokens=1000, output_tokens=10,
                         cached_input_tokens=0, cache_write_tokens=0))
    best = 1e9
    for _ in range(2):
        start = time.perf_counter()
        d = cs.simulate(turns, rows, {}, {'big': 1.0}, [0.8])
        best = min(best, time.perf_counter() - start)
    return best, d


def test_common_shingles_do_not_make_it_quadratic():
    small, _ = timed_run(3000)
    big, d = timed_run(6000)
    assert d['turns_eligible'] == 6000 and d['assumptions']['skipped_shingle_lookups']['0.8'] > 0
    visited = d['assumptions']['posting_entries_visited']['0.8']
    assert visited <= 6000 * 12 * cs.MAX_POSTING  # deterministic bound: 12 shingles per text, each list capped
    assert visited < 6000 * 12 * 20  # and in fact only the rare shingles are walked
    assert big / small < 5 and big < 30, (small, big)  # loose: the bound above is the real check


def test_capped_common_preamble_keeps_the_exact_similarity(tmp_path):
    pre = ' '.join(f'p{k}' for k in range(20))
    qs = [[f'q{i}_{k}' for k in range(10)] for i in range(201)]
    turns, rows = [], []
    for i, q in enumerate(qs + [qs[5][:9] + ['changed']]):
        t = NOW - 3600 * 50 + i
        turns.append(dict(profile='p', session=f's{i}', ts=t, end=None, text=pre + ' ' + ' '.join(q), answer=cs.words('a b'), tools=False, first=True))
        rows.append(dict(session_id=f's{i}', started_at=t + 0.5, kind='main', model='big', input_tokens=1000, output_tokens=10,
                         cached_input_tokens=0, cache_write_tokens=0))
    d = cs.simulate(turns, rows, {}, {'big': 1.0}, [0.8])
    b = block(d, 0.8)
    assert b['hits'] == 1 and b['near_hits'] == 1  # 201 live entries put the preamble shingles over the cap; true Jaccard is ~0.93
    assert d['assumptions']['turns_with_skipped_lookups']['0.8'] >= 1


def test_first_turn_is_row_identity_not_timestamp(tmp_path):
    h = Home(tmp_path).raw('a', 10, 'user', 'hidden first row', active=0).turn('a', 10, 'visible row, same timestamp')
    assert h.run()['exclusions']['followup'] == 1


def test_hidden_user_rows_make_the_first_visible_turn_a_followup(tmp_path):
    h = Home(tmp_path)
    h.raw('a', 20, 'user', 'first question', active=0).raw('a', 19, 'assistant', 'old answer', active=0)
    h.raw('a', 18, 'user', 'summary of earlier work', summary=1).turn('a', 17, 'second question')
    h.turn('b', 16, 'first question of another session')
    d = h.run()
    assert d['turns'] == 2 and d['exclusions']['followup'] == 1 and d['turns_eligible'] == 1


def test_session_with_a_parent_is_never_a_first_turn(tmp_path):
    h = Home(tmp_path).turn('kid', 10, 'delegated task').parent('kid', 'root')
    h.db.commit()
    assert h.run()['exclusions']['followup'] == 1


def test_ttl_runs_from_insertion_and_only_misses_are_inserted(tmp_path):
    h = Home(tmp_path)
    for sid, ago in (('a', 200), ('b', 100), ('c', 0)):
        h.turn(sid, ago, 'same question')
    b = block(h.run(ttl_hours=168), 1.0)
    assert b['hits'] == 1  # b hits a (100 h); c is 200 h after a's insertion (b was a hit, never inserted): a miss


def test_chain_of_near_duplicates_does_not_drift(tmp_path):
    base = [f'w{i}' for i in range(40)]
    a1 = ' '.join(base)
    a2 = ' '.join(base[:4] + ['x5'] + base[5:])  # one word changed: 3 of 38 shingles differ from a1
    a3 = ' '.join(base[:4] + ['x5'] + base[5:9] + ['y10'] + base[10:])  # close to a2, further from a1
    assert cs.jaccard(cs.shingles(a2), cs.shingles(a1)) >= 0.8 > cs.jaccard(cs.shingles(a3), cs.shingles(a1))
    assert cs.jaccard(cs.shingles(a3), cs.shingles(a2)) >= 0.8
    h = Home(tmp_path).turn('a', 10, a1).turn('b', 9, a2).turn('c', 8, a3)
    b = block(h.run(thresholds=[0.8]), 0.8)
    assert b['near_hits'] == 1 and b['hits'] == 1  # a3 is compared with the stored a1 only (a2 hit, so it was never inserted)


def test_answer_agree_sweep_and_empty_answer(tmp_path):
    a, b = 'a b c d e', 'a b c x y z'  # word-set Jaccard 3/8
    h = Home(tmp_path).turn('s1', 10, 'same question', answer=a).turn('s2', 9, 'same question', answer=b)
    blk = block(h.run(), 1.0)
    sweep = {x['answer_agree']: x for x in blk['by_answer_agree']}
    assert sorted(sweep) == [0.3, 0.5, 0.7]
    assert [sweep[c]['divergent_hits'] for c in (0.3, 0.5, 0.7)] == [0, 1, 1] and blk['divergent_hits'] == 1
    assert sweep[0.3]['net_saving_units'] == 1500 and sweep[0.5]['net_saving_units'] == -1500
    h = Home(tmp_path / 'e').turn('s1', 10, 'same question', answer='').turn('s2', 9, 'same question', answer='')
    assert block(h.run(answer_agree=0.0), 1.0)['divergent_hits'] == 1  # empty answer text is divergent even at a 0 cut-off


def test_sqlite_error_reading_state_exits_3(tmp_path):
    h = Home(tmp_path).turn('a', 10, 'same question')
    h.db.execute('DROP TABLE messages')
    h.db.commit()
    h.db.close()
    assert main(['cache-sim', '--home', str(h.home)]) == 3


@pytest.mark.parametrize('bad', [['--ttl-hours', '0'], ['--ttl-hours', '-5'], ['--ttl-hours', 'nan'], ['--ttl-hours', 'inf'],
                                 ['--answer-agree', '1.5'], ['--answer-agree', '-0.1'], ['--answer-agree', 'nan'],
                                 ['--ttl-hours', 'abc'], ['--answer-agree', 'abc']])
def test_bad_ttl_or_answer_agree_exit_3(tmp_path, bad):
    h = Home(tmp_path).turn('a', 10, 'same question')
    h.db.close()
    assert main(['cache-sim', '--home', str(h.home), *bad]) == 3


def test_privacy_no_text_in_output(tmp_path, capsys):
    h = Home(tmp_path).turn('sess-secret-1', 10, f'how do I {SENTINEL}', answer=f'{ANSWER_A} {SENTINEL}').turn('sess-secret-2', 9, f'how do I {SENTINEL}', answer=ANSWER_B)
    h.db.close()
    for extra in ([], ['--json']):
        assert main(['cache-sim', '--home', str(h.home), '--include-followups', *extra]) == 0
        out = capsys.readouterr().out
        assert 'sess-secret' not in out and SENTINEL not in out and 'invoice' not in out
    assert 'SIMULATION: no cache was built or consulted' in out


def test_json_schema_keys_and_text_render(tmp_path, capsys):
    h = Home(tmp_path).turn('a', 10, 'same question').turn('b', 9, 'same question')
    h.db.close()
    assert main(['cache-sim', '--home', str(h.home), '--json']) == 0
    d = json.loads(capsys.readouterr().out)
    assert d['schema'] == 'tokenscope.cachesim.v1' and d['label'] == cs.LABEL
    assert d['turns_eligible'] == 2 and d['thresholds'][0]['exact_hits'] == 1 and d['thresholds'][0]['net_saving_units'] == 1500  # end to end
    assert {'assumptions', 'exclusions', 'redundant_but_excluded', 'thresholds', 'caveats', 'turns', 'all_turn_units'} <= set(d)
    assert [b['threshold'] for b in d['thresholds']] == [1.0, 0.9, 0.8, 0.7]
    assert {'exact_hits', 'near_hits', 'divergent_hits', 'optimistic_saving_units', 'net_saving_units', 'net_pct_of_all_units'} <= set(d['thresholds'][0])
    assert any('proxy' in c for c in d['caveats']) and any('lower bound' in c for c in d['caveats'])
    assert main(['cache-sim', '--home', str(h.home)]) == 0
    assert 'caveats:' in capsys.readouterr().out


@pytest.mark.parametrize('bad', [['--thresholds', '0'], ['--thresholds', '1.5'], ['--thresholds', '0.9,x'], ['--thresholds', 'nan'], ['--thresholds', '']])
def test_bad_thresholds_exit_3(tmp_path, bad):
    h = Home(tmp_path).turn('a', 10, 'same question')
    h.db.close()
    assert main(['cache-sim', '--home', str(h.home), *bad]) == 3


def test_no_ledger_exit_3(tmp_path):
    assert main(['cache-sim', '--home', str(tmp_path)]) == 3


def test_help_renders():
    run = subprocess.run([sys.executable, '-m', 'tokenscope', 'cache-sim', '--help'], capture_output=True, text=True, timeout=10)
    assert run.returncode == 0 and run.stderr == '' and '--thresholds' in run.stdout
