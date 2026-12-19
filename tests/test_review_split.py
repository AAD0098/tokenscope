"""Review fixes: a cache-write split is stored whole or not at all, and only ever completed as a pair."""
import json
import sqlite3
import time
from contextlib import closing

import pytest

from tokenscope import claudecode, sdk

NOW = time.time()


def event(**kw):
    return {'agent': 'tester', 'event_id': 'e1', 'outcome': 'success', 'started_at': NOW - 60, 'model': 'm',
            'input_tokens': 1000, 'output_tokens': 10, 'cached_input_tokens': 300, 'cache_write_tokens': 200, **kw}


def transcript(tmp_path, cache_creation):
    d = tmp_path / 'projects' / 'p'
    d.mkdir(parents=True, exist_ok=True)
    line = {'type': 'assistant', 'sessionId': 's', 'requestId': 'r-1', 'timestamp': '2026-12-01T10:00:00.000Z',
            'message': {'id': 'm1', 'model': 'claude-sonnet-5-5', 'content': [],
                        'usage': {'input_tokens': 2, 'cache_read_input_tokens': 100, 'cache_creation_input_tokens': 10,
                                  'output_tokens': 5, **({'cache_creation': cache_creation} if cache_creation else {})}}}
    (d / 's.jsonl').write_text(json.dumps(line) + '\n', encoding='utf-8')
    return tmp_path / 'projects'


def split_of(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute('SELECT cache_write_5m_tokens, cache_write_1h_tokens FROM requests').fetchall()


def test_sdk_rejects_a_half_split_and_a_split_without_a_total():
    for bad in ({'cache_write_5m_tokens': 50}, {'cache_write_1h_tokens': 200}):
        with pytest.raises(ValueError, match='together'):
            sdk.validate(event(**bad))
    with pytest.raises(ValueError, match='must equal cache_write_tokens'):
        sdk.validate(event(cache_write_tokens=None, cache_write_5m_tokens=50, cache_write_1h_tokens=150))
    assert sdk.validate(event(cache_write_5m_tokens=50, cache_write_1h_tokens=150))['cache_write_1h_tokens'] == 150
    assert sdk.validate(event())['cache_write_5m_tokens'] is None


def test_claude_code_stores_no_half_split_and_no_split_without_a_total(tmp_path):
    base = {'agent': 'a', 'event_id': 'e', 'model': 'm', 'started_at': 1.0, '_p': [2, 100, 10]}
    assert claudecode._final({**base, '_w': [5, None]})['cache_write_5m_tokens'] is None
    got = claudecode._final({**base, '_w': [None, 10]})
    assert (got['cache_write_5m_tokens'], got['cache_write_1h_tokens']) == (None, None)
    got = claudecode._final({**base, '_p': [2, 100, None], '_w': [5, 5]})
    assert (got['cache_write_5m_tokens'], got['cache_write_1h_tokens']) == (None, None)
    got = claudecode._final({**base, '_w': [4, 6]})
    assert (got['cache_write_5m_tokens'], got['cache_write_1h_tokens']) == (4, 6)
    home = tmp_path / 'h'  # end to end: a transcript with only one half
    assert claudecode.ingest(transcript(tmp_path, {'ephemeral_1h_input_tokens': 10}), home, now=NOW + 9999)['written'] == 1
    assert split_of(sdk.ledger_path(home, 'claude-code')) == [(None, None)]


def test_upgrade_never_completes_one_half_of_a_stored_split(tmp_path):
    home = tmp_path / 'h'
    claudecode.ingest(transcript(tmp_path, None), home, now=NOW + 9999)
    path = sdk.ledger_path(home, 'claude-code')
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('UPDATE requests SET cache_write_5m_tokens = 3')  # a half split already stored
    proj = transcript(tmp_path, {'ephemeral_5m_input_tokens': 0, 'ephemeral_1h_input_tokens': 10})
    assert claudecode.ingest(proj, home, now=NOW + 9999)['upgraded'] == 0
    assert split_of(path) == [(3, None)]  # neither overwritten nor completed
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('UPDATE requests SET cache_write_5m_tokens = NULL')
    assert claudecode.ingest(proj, home, now=NOW + 9999)['upgraded'] == 1
    assert split_of(path) == [(0, 10)]


def test_upgrade_fills_totals_and_split_in_the_same_pass(tmp_path):
    home = tmp_path / 'h'
    claudecode.ingest(transcript(tmp_path, None), home, now=NOW + 9999)
    path = sdk.ledger_path(home, 'claude-code')
    with closing(sqlite3.connect(path)) as db, db:  # an old row: totals unknown, split unknown
        db.execute('UPDATE requests SET input_tokens = NULL, cached_input_tokens = NULL, cache_write_tokens = NULL, '
                   'cache_write_5m_tokens = NULL, cache_write_1h_tokens = NULL')
    proj = transcript(tmp_path, {'ephemeral_5m_input_tokens': 4, 'ephemeral_1h_input_tokens': 6})
    assert claudecode.ingest(proj, home, now=NOW + 9999)['upgraded'] == 1
    assert split_of(path) == [(4, 6)]  # not left for a second re-ingest
