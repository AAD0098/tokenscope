"""tokenscope.ttlcache: bounded TTL/LRU cache with per-key single flight (the dashboard's route and scan caches)."""
import threading
import time

import pytest

from tokenscope.ttlcache import TTLCache


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_hit_within_ttl_and_miss_after():
    clk = Clock()
    c = TTLCache(ttl=30, max_entries=4, clock=clk)
    calls = []
    assert c.get_or_compute('a', lambda: calls.append(1) or 'v1') == 'v1'
    clk.t += 29.9
    assert c.get_or_compute('a', lambda: calls.append(1) or 'v2') == 'v1'
    clk.t += 0.2
    assert c.get_or_compute('a', lambda: calls.append(1) or 'v3') == 'v3'
    assert len(calls) == 2
    s = c.stats()
    assert (s['hits'], s['misses'], s['entries']) == (1, 2, 1)


def test_entry_count_is_bounded_lru():
    c = TTLCache(ttl=60, max_entries=3)
    for k in 'abc':
        c.get_or_compute(k, lambda k=k: k)
    c.get_or_compute('a', lambda: 'recomputed')  # touch a: b is now least recently used
    c.get_or_compute('d', lambda: 'd')
    assert set(c.keys()) == {'a', 'c', 'd'} and c.stats()['evictions'] == 1
    for i in range(1000):  # arbitrary distinct keys (date ranges, profiles) never grow it past the bound
        c.get_or_compute(('k', i), lambda: i)
    assert len(c) == 3 and c.stats()['in_flight'] == 0


def test_expired_entries_are_swept_on_insert():
    clk = Clock()
    c = TTLCache(ttl=10, max_entries=100, clock=clk)
    for i in range(50):
        c.get_or_compute(i, lambda: i)
    clk.t += 11
    c.get_or_compute('new', lambda: 1)
    assert c.keys() == ['new'] and c.stats()['expired'] == 50


def test_weight_budget_evicts_and_oversized_values_are_not_retained():
    c = TTLCache(ttl=60, max_entries=10, max_weight=100, weigh=len)
    c.get_or_compute('a', lambda: 'x' * 60)
    c.get_or_compute('b', lambda: 'x' * 60)  # 120 > 100: a goes
    assert c.keys() == ['b'] and c.stats()['weight'] == 60
    big = c.get_or_compute('c', lambda: 'x' * 500)  # larger than the whole budget: returned, never kept
    assert len(big) == 500 and 'c' not in c.keys() and c.keys() == ['b']


def test_concurrent_identical_requests_compute_once():
    c = TTLCache(ttl=60, max_entries=8)
    n, started, release = [0], threading.Event(), threading.Event()

    def slow():
        n[0] += 1
        started.set()
        release.wait(5)
        return 'value'
    out = []
    ts = [threading.Thread(target=lambda: out.append(c.get_or_compute('k', slow))) for _ in range(16)]
    for t in ts:
        t.start()
    started.wait(5)
    time.sleep(0.05)
    release.set()
    for t in ts:
        t.join(5)
    assert n[0] == 1 and out == ['value'] * 16
    s = c.stats()
    assert s['coalesced'] == 15 and s['in_flight'] == 0 and s['misses'] == 1


def test_concurrent_different_keys_run_in_parallel():
    c = TTLCache(ttl=60, max_entries=8)
    barrier = threading.Barrier(4, timeout=5)  # deadlocks (BrokenBarrierError) if keys were serialised

    def comp():
        barrier.wait()
        return 1
    errs = []

    def run(k):
        try:
            c.get_or_compute(k, comp)
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    ts = [threading.Thread(target=run, args=(k,)) for k in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(10)
    assert not errs and len(c) == 4


def test_failed_computation_is_shared_not_cached_and_leaves_no_flight():
    c = TTLCache(ttl=60, max_entries=8)
    n, started, release = [0], threading.Event(), threading.Event()

    def boom():
        n[0] += 1
        started.set()
        release.wait(5)
        raise RuntimeError('nope')
    errs = []

    def run():
        try:
            c.get_or_compute('k', boom)
        except RuntimeError as e:
            errs.append(e)
    ts = [threading.Thread(target=run) for _ in range(5)]
    for t in ts:
        t.start()
    started.wait(5)
    time.sleep(0.05)
    release.set()
    for t in ts:
        t.join(5)
    assert n[0] == 1 and len(errs) == 5  # waiters share the failure instead of stampeding a failing source
    assert len(c) == 0 and c.stats()['in_flight'] == 0 and c.stats()['failures'] == 1
    assert c.get_or_compute('k', lambda: 'ok') == 'ok'  # the next request retries


def test_eviction_during_flight_does_not_duplicate_work():
    c = TTLCache(ttl=60, max_entries=1)
    n, started, release = [0], threading.Event(), threading.Event()

    def slow():
        n[0] += 1
        started.set()
        release.wait(5)
        return 'slow'
    out = []
    t1 = threading.Thread(target=lambda: out.append(c.get_or_compute('k', slow)))
    t1.start()
    started.wait(5)
    t2 = threading.Thread(target=lambda: out.append(c.get_or_compute('k', slow)))
    t2.start()
    time.sleep(0.05)
    release.set()
    t1.join(5)
    t2.join(5)
    assert n[0] == 1 and out == ['slow', 'slow']
    # an insert that evicts k right after the flight does not make a waiter recompute (waiters read the flight)
    c.get_or_compute('other', lambda: 1)
    assert c.keys() == ['other']


def test_store_failure_still_releases_the_flight_and_returns_the_value():
    def bad_weigh(v):
        raise ValueError('cannot weigh')
    c = TTLCache(ttl=60, max_entries=8, max_weight=10, weigh=bad_weigh)
    assert c.get_or_compute('k', lambda: 'v') == 'v'
    s = c.stats()
    assert (s['in_flight'], s['entries'], s['not_retained']) == (0, 0, 1)
    assert c.get_or_compute('k', lambda: 'v2') == 'v2'  # not stuck on a dead flight


def test_base_exception_is_not_shared_waiters_retry():
    c = TTLCache(ttl=60, max_entries=8)
    started, release, out = threading.Event(), threading.Event(), []

    def interrupted():
        started.set()
        release.wait(5)
        raise KeyboardInterrupt

    def owner():
        try:
            c.get_or_compute('k', interrupted)
        except KeyboardInterrupt:
            out.append('owner interrupted')

    t = threading.Thread(target=owner)
    t.start()
    started.wait(5)
    w = threading.Thread(target=lambda: out.append(c.get_or_compute('k', lambda: 'retried')))
    w.start()
    time.sleep(0.05)
    release.set()
    t.join(5)
    w.join(5)
    assert sorted(out) == ['owner interrupted', 'retried'] and c.stats()['in_flight'] == 0


def test_changing_ttl_drops_entries_stored_under_the_old_one():
    c = TTLCache(ttl=60, max_entries=8)
    c.get_or_compute('k', lambda: 1)
    c.ttl = 0
    c.ttl = 60
    assert len(c) == 0 and c.get_or_compute('k', lambda: 2) == 2


def test_ttl_zero_disables_caching_but_still_computes():
    c = TTLCache(ttl=0, max_entries=8)
    n = [0]
    for _ in range(3):
        c.get_or_compute('k', lambda: n.__setitem__(0, n[0] + 1))
    assert n[0] == 3 and len(c) == 0


def test_clear_and_stats_hold_no_keys_or_values():
    c = TTLCache(ttl=60, max_entries=8, name='routes')
    c.get_or_compute(('secret-profile', 7), lambda: {'payload': 'x'})
    s = c.stats()
    assert 'secret-profile' not in repr(s) and 'payload' not in repr(s) and s['name'] == 'routes'
    c.clear()
    assert len(c) == 0 and c.stats()['entries'] == 0


def test_invalid_bounds_are_rejected():
    with pytest.raises(ValueError):
        TTLCache(ttl=10, max_entries=0)
    with pytest.raises(ValueError):
        TTLCache(ttl=10, max_entries=4, max_weight=10)  # a weight budget needs a weigher


# ---- stale-while-revalidate ------------------------------------------------------------------------------------------

class Deferred:
    """A `background` that queues work instead of running it, so a test decides when a refresh happens."""
    def __init__(self):
        self.jobs = []

    def __call__(self, fn):
        self.jobs.append(fn)

    def run(self):
        jobs, self.jobs = self.jobs, []
        for fn in jobs:
            fn()


def test_stale_entry_is_served_at_once_and_refreshed_once():
    clk, bg = Clock(), Deferred()
    c = TTLCache(ttl=10, max_entries=4, clock=clk, stale=100)
    n = [0]

    def compute():
        n[0] += 1
        return n[0]
    assert c.get_or_refresh('k', compute, bg) == (1, 0.0)  # cold: computed in the caller
    clk.t += 5
    assert c.get_or_refresh('k', compute, bg) == (1, 5)  # fresh
    clk.t += 10
    assert c.get_or_refresh('k', compute, bg) == (1, 15)  # stale: old value now ...
    assert c.get_or_refresh('k', compute, bg) == (1, 15)  # ... and a second stale read starts no second refresh
    assert n[0] == 1 and len(bg.jobs) == 1
    bg.run()
    assert n[0] == 2
    assert c.get_or_refresh('k', compute, bg) == (2, 0)  # the refreshed value, fresh again
    s = c.stats()
    assert (s['stale_served'], s['refreshes'], s['in_flight']) == (2, 1, 0)


def test_get_or_compute_never_returns_stale_and_waits_for_a_running_refresh():
    clk, bg = Clock(), Deferred()
    c = TTLCache(ttl=10, max_entries=4, clock=clk, stale=100)
    c.get_or_compute('k', lambda: 'old')
    clk.t += 20
    assert c.get_or_refresh('k', lambda: 'new', bg) == ('old', 20)
    got = []
    t = threading.Thread(target=lambda: got.append(c.get_or_compute('k', lambda: 'other')))
    t.start()
    time.sleep(0.05)
    assert not got  # waits on the refresh flight, does not serve stale or compute a second time
    bg.run()
    t.join(2)
    assert got == ['new']


def test_past_ttl_plus_stale_computes_in_the_caller():
    clk, bg = Clock(), Deferred()
    c = TTLCache(ttl=10, max_entries=4, clock=clk, stale=5)
    c.get_or_refresh('k', lambda: 'old', bg)
    clk.t += 16
    assert c.get_or_refresh('k', lambda: 'new', bg) == ('new', 0.0)
    assert not bg.jobs and c.stats()['expired'] == 1


def test_failed_refresh_keeps_stale_value_and_retries_next_time():
    clk, bg = Clock(), Deferred()
    c = TTLCache(ttl=10, max_entries=4, clock=clk, stale=100)
    c.get_or_refresh('k', lambda: 'old', bg)
    clk.t += 20

    def boom():
        raise OSError('db locked')
    assert c.get_or_refresh('k', boom, bg)[0] == 'old'
    bg.run()  # swallowed: no caller is waiting for a background refresh
    assert c.stats()['failures'] == 1 and c.stats()['in_flight'] == 0
    assert c.get_or_refresh('k', lambda: 'new', bg)[0] == 'old'
    bg.run()
    assert c.get_or_refresh('k', lambda: 'x', bg) == ('new', 0)


def test_background_that_cannot_start_releases_the_flight():
    clk = Clock()
    c = TTLCache(ttl=10, max_entries=4, clock=clk, stale=100)
    c.get_or_compute('k', lambda: 'old')
    clk.t += 20

    def refuse(fn):
        raise RuntimeError('pool shut down')
    assert c.get_or_refresh('k', lambda: 'new', refuse)[0] == 'old'
    assert c.stats()['in_flight'] == 0
    assert c.get_or_compute('k', lambda: 'new') == 'new'  # not stuck waiting on an aborted flight


def test_stale_entries_still_count_against_bounds_and_sweep_after_ttl_plus_stale():
    clk = Clock()
    c = TTLCache(ttl=10, max_entries=2, clock=clk, stale=50)
    c.get_or_compute('a', lambda: 1)
    clk.t += 30
    c.get_or_compute('b', lambda: 2)  # 'a' is stale, not swept
    assert len(c) == 2
    clk.t += 30
    c.get_or_compute('c', lambda: 3)  # 'a' is past ttl + stale: swept; 'b' stale but kept
    assert sorted(c.keys()) == ['b', 'c']


def test_stale_must_be_non_negative():
    with pytest.raises(ValueError):
        TTLCache(ttl=1, max_entries=1, stale=-1)
