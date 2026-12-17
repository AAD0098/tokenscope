"""A small bounded, thread-safe TTL cache with per-key single flight. Standard library only.

Used by the dashboard for route payloads and for the shared ledger / state.db scans (``sources``). One primitive
instead of several hand-rolled dicts, because the hand-rolled ones kept every key forever: a lock and a payload per
route x profile x date range, expired or not.

Guarantees:

* at most ``max_entries`` values, and (with ``weigh``) at most ``max_weight`` total weight; least recently used goes
  first, expired entries are swept on every insert; a value heavier than the whole budget is returned, never kept;
* one computation per key at a time: concurrent callers of the same key wait for the running one and share its
  result -- or its ``Exception`` (a failing source is not hammered by every waiter); a failure is never cached;
  a ``BaseException`` (KeyboardInterrupt, SystemExit) is raised only in its own thread and the waiters retry;
* flight records exist only while a computation runs, so lock/flight bookkeeping is bounded by the number of
  concurrent callers, not by the number of keys ever seen; a flight is always released, even if storing fails;
* waiters read the finished flight, not the cache, so an eviction right after a computation cannot make them
  recompute it;
* ``stats()`` reports counters only; it never holds or exposes keys or values.

Stale-while-revalidate (opt-in, ``stale > 0``): an entry older than ``ttl`` is kept ``stale`` seconds longer.
``get_or_refresh`` returns it at once together with its age and starts ONE background recomputation for the key
(``background(fn)`` runs ``fn`` elsewhere, e.g. on a thread); ``get_or_compute`` never returns a stale entry. Past
``ttl + stale`` an entry is gone and both methods compute in the caller, as without ``stale``.

Changing ``ttl`` on a live cache drops what it holds (entries stored under another TTL are not kept). ``ttl <= 0``
disables storage: every call computes, concurrent identical calls still coalesce.
"""
import threading
import time
from collections import OrderedDict

__all__ = ['TTLCache']


class _Flight:
    __slots__ = ('done', 'value', 'error', 'aborted', 'waiters')

    def __init__(self):
        self.done = threading.Event()
        self.value = self.error = None
        self.aborted = False
        self.waiters = 0


class TTLCache:
    def __init__(self, ttl, max_entries, *, max_weight=None, weigh=None, clock=time.monotonic, name='', stale=0):
        if not isinstance(max_entries, int) or max_entries < 1:
            raise ValueError('max_entries must be a positive integer')
        if max_weight is not None and weigh is None:
            raise ValueError('max_weight needs a weigh function')
        if not isinstance(stale, (int, float)) or stale < 0:
            raise ValueError('stale must be a non-negative number of seconds')
        self._ttl, self.max_entries, self.max_weight, self.weigh = ttl, max_entries, max_weight, weigh
        self.stale = stale
        self.name, self._clock = name, clock
        self._data = OrderedDict()  # key -> (stored at, value, weight); most recently used last
        self._flights = {}  # key -> _Flight, only while a computation runs
        self._guard = threading.Lock()
        self._weight = 0
        self._n = dict(hits=0, misses=0, coalesced=0, evictions=0, expired=0, failures=0, not_retained=0,
                       stale_served=0, refreshes=0)
        self._wait_s = 0.0

    @property
    def ttl(self):
        return self._ttl

    @ttl.setter
    def ttl(self, value):
        with self._guard:
            if value != self._ttl:
                self._ttl = value
                self._data.clear()
                self._weight = 0

    def _keep(self):  # how long an entry stays stored: fresh for ttl, then servable as stale for `stale` more
        return self._ttl + self.stale if self._ttl > 0 else self._ttl

    def _drop(self, key, why):
        _, _, w = self._data.pop(key)
        self._weight -= w
        if why:
            self._n[why] += 1

    def get_or_compute(self, key, compute):
        """Cached value for ``key`` if fresh, else ``compute()``'s result, computed once for all concurrent callers."""
        return self._get(key, compute, None)[0]

    def get_or_refresh(self, key, compute, background):
        """``(value, age_s)``. Fresh entry: it, with its age. Stale entry (older than ``ttl``, within ``ttl + stale``):
        it at once, with its age, and ``background(fn)`` is called to recompute the key unless a computation for it
        is already running. Otherwise: computed now as ``get_or_compute`` would, age 0. A ``background`` that raises
        is treated as no refresh (the stale value is still returned; the next call tries again)."""
        return self._get(key, compute, background)

    def _get(self, key, compute, background):
        while True:
            # Decide under the lock: 'stale' (return `value` now; start `flight` in the background if this call
            # created it), 'own' (compute `flight` here) or 'wait' (another caller is computing `flight`).
            with self._guard:
                hit = self._data.get(key)
                age = self._clock() - hit[0] if hit is not None else 0.0
                if hit is not None and age < self._ttl:
                    self._data.move_to_end(key)
                    self._n['hits'] += 1
                    return hit[1], age
                flight = self._flights.get(key)
                if hit is not None and background is not None and age < self._keep():
                    mode, value, start = 'stale', hit[1], flight is None
                    self._data.move_to_end(key)
                    self._n['stale_served'] += 1
                    if start:  # one refresh per key: stale reads during it just get the stale value
                        flight = self._flights[key] = _Flight()
                        self._n['refreshes'] += 1
                else:
                    if hit is not None and age >= self._keep():  # a still-servable stale entry stays for other readers
                        self._drop(key, 'expired')
                    if flight is None:
                        mode, flight = 'own', _Flight()
                        self._flights[key] = flight
                        self._n['misses'] += 1
                    else:
                        mode = 'wait'
                        flight.waiters += 1
                        self._n['coalesced'] += 1
            if mode == 'stale':
                if start:
                    refresh = flight
                    try:
                        background(lambda: self._run(key, refresh, compute, quiet=True))
                    except Exception:  # noqa: BLE001 -- no refresh this time; release the flight so a later call retries
                        self._release(key, refresh, aborted=True)
                return value, age
            if mode == 'own':
                return self._run(key, flight, compute), 0.0
            t0 = time.perf_counter()
            flight.done.wait()
            with self._guard:
                self._wait_s += time.perf_counter() - t0
            if flight.aborted:
                continue  # the owner was interrupted (BaseException) or a refresh never started: try again
            if flight.error is not None:
                raise flight.error
            return flight.value, 0.0

    def _release(self, key, flight, aborted=False):
        with self._guard:
            if self._flights.get(key) is flight:
                del self._flights[key]
        if aborted:
            flight.aborted = True
        flight.done.set()

    def _run(self, key, flight, compute, quiet=False):
        """Compute ``key`` as the owner of ``flight``, store it, release the flight. ``quiet`` (a background
        refresh): an ``Exception`` is counted and swallowed, since no caller is waiting to receive it."""
        try:
            value = compute()
        except Exception as exc:
            flight.error = exc
            with self._guard:
                self._n['failures'] += 1
            if quiet:
                return None
            raise
        except BaseException:
            flight.aborted = True
            raise
        else:
            flight.value = value
            try:
                weight = self.weigh(value) if self.weigh is not None and self._ttl > 0 else 0
                with self._guard:
                    self._store(key, value, weight)
            except Exception:  # noqa: BLE001 -- a value that cannot be weighed or stored is returned, not kept
                with self._guard:
                    self._n['not_retained'] += 1
            return value
        finally:
            self._release(key, flight)

    def _store(self, key, value, weight):  # under the guard
        if self._ttl <= 0:
            return
        if key in self._data:
            self._drop(key, None)  # a replacement, not an eviction
        if self.max_weight is not None and weight > self.max_weight:
            self._n['not_retained'] += 1
            return
        now, keep = self._clock(), self._keep()
        for k in [k for k, (t, _, _) in self._data.items() if now - t >= keep]:
            self._drop(k, 'expired')
        self._data[key] = (now, value, weight)
        self._weight += weight
        while len(self._data) > self.max_entries or (self.max_weight is not None and self._weight > self.max_weight):
            self._drop(next(iter(self._data)), 'evictions')

    # ---- maintenance / diagnostics ------------------------------------------------------------------------------
    def invalidate(self, key):
        """Forget one stored value (a running computation for it finishes and stores normally)."""
        with self._guard:
            if key in self._data:
                self._drop(key, None)

    def clear(self):
        """Drop every stored value (running computations finish and store normally)."""
        with self._guard:
            self._data.clear()
            self._weight = 0

    def keys(self):
        with self._guard:
            return list(self._data)

    def __len__(self):
        with self._guard:
            return len(self._data)

    def stats(self):
        """Counters only (no keys, no values). ``weight`` is in the weigher's unit (documented by the owner).
        ``hit_rate`` = hits / lookups; ``coalesced`` lookups waited for a running computation instead;
        ``stale_served`` lookups got a stale value at once and ``refreshes`` background recomputations started."""
        with self._guard:
            looked = self._n['hits'] + self._n['misses'] + self._n['coalesced'] + self._n['stale_served']
            return dict(name=self.name, entries=len(self._data), max_entries=self.max_entries, weight=self._weight,
                        max_weight=self.max_weight, in_flight=len(self._flights),
                        waiting=sum(f.waiters for f in self._flights.values()), **self._n,
                        hit_rate=round(self._n['hits'] / looked, 4) if looked else None,
                        wait_s=round(self._wait_s, 4), stale_s=self.stale)
