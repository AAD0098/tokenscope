"""Dated per-model price sheet and opt-in re-pricing of ledger counters, in USD. No network, nothing is looked up.

Opt-in on purpose: the reports' weighted units are a proxy and stay as they are. Here a price exists only where it was
verified; every entry carries the date and the page it was read from. A model, or a price component, without a verified
value is unknown: ``price`` returns None and never 0. Prices are per 1M tokens. Update the sheet by adding a new
dated entry, not by editing an old one: a number is only as good as its ``as_of`` date.
"""

import re
from dataclasses import dataclass

ANTHROPIC = 'https://platform.claude.com/docs/en/about-claude/pricing'


@dataclass(frozen=True)
class Price:
    as_of: str
    source: str
    uncached: float | None  # base input
    cache_write_5m: float | None
    cache_write_1h: float | None
    cache_read: float | None
    output: float | None
    note: str = ''
    above: 'tuple[int, Price] | None' = None  # (prompt tokens, the rates for a prompt strictly above that many)


_HAIKU_LONG = Price('2026-12-18', ANTHROPIC, 0.50, 0.625, 1.00, 0.05, 2.50, 'prompts above 100,000 tokens')
# Mythos 5.2 and Fable 5.2 are one price row on the page (read 2026-12-18). The exact API id strings for both are NOT
# verified: confirm them before relying on a match, an id that is not listed is unknown (None), never priced.
_MYTHOS = Price('2026-12-18', ANTHROPIC, 8.0, 10.0, 16.0, 0.20, 40.0, 'Mythos 5.2 = Fable 5.2; API id strings unverified')

SHEET = {
    'claude-sonnet-5-5': Price('2026-12-18', ANTHROPIC, 2.0, 2.5, 4.0, 0.10, 10.0),
    'claude-opus-5-5': Price('2026-12-18', ANTHROPIC, 4.0, 5.0, 8.0, 0.20, 20.0),
    'claude-haiku-5-5': Price('2026-12-18', ANTHROPIC, 0.10, 0.125, 0.20, 0.01, 0.50, 'prompts up to 100,000 tokens',
                              (100_000, _HAIKU_LONG)),
    'claude-mythos-5-2': _MYTHOS,
    'claude-fable-5-2': _MYTHOS,
}
COUNTERS = ('uncached', 'cache_read', 'cache_write_5m', 'cache_write_1h', 'output')


def lookup(model):
    """The sheet entry for a model id (case, dots/dashes, a provider prefix and a trailing -YYYYMMDD ignored), or None."""
    if type(model) is not str:
        return None
    key = re.sub(r'-\d{8}$', '', model.lower().rsplit('/', 1)[-1].replace('.', '-'))
    return SHEET.get(key)


def price(model, **counters):
    """USD for token counters ``uncached``, ``cache_read``, ``cache_write_5m``, ``cache_write_1h``, ``output``, or None
    when the model is not on the sheet, a counter is unknown (None), or a counter above 0 has no verified price."""
    return (quote(model, **counters) or (None,))[0]


def quote(model, **counters):
    """``(usd, as_of)`` for the counters (see ``price``), or None: the date says how old the rates behind the number
    are. The rates are the model's long-prompt tier when the prompt (uncached + cache read + cache writes) is above
    the tier's threshold."""
    entry = lookup(model)
    if entry is None or set(counters) != set(COUNTERS):
        return None
    prompt = [counters[k] for k in ('uncached', 'cache_read', 'cache_write_5m', 'cache_write_1h')]
    if entry.above and all(type(n) is int for n in prompt) and sum(prompt) > entry.above[0]:
        entry = entry.above[1]
    total = 0.0
    for name in COUNTERS:
        tokens, rate = counters[name], getattr(entry, name)
        if type(tokens) is not int or tokens < 0:
            return None
        if tokens and rate is None:
            return None
        total += tokens * (rate or 0.0) / 1_000_000
    return total, entry.as_of


def reprice_row(row):
    """USD for one ledger row, or None (see ``quote_row``)."""
    return (quote_row(row) or (None,))[0]


def quote_row(row):
    """``(usd, as_of)`` for one ledger row (a dict with the ``requests`` columns), or None when it cannot be priced
    exactly: unknown model, usage not reported, or a cache write whose 5m/1h split is unknown (a split of 0 writes
    needs none). A prompt above a model's long-prompt threshold is priced at that tier's rates."""
    inp, out, read, write = (row.get(k) for k in ('input_tokens', 'output_tokens', 'cached_input_tokens', 'cache_write_tokens'))
    if None in (inp, out, read, write):
        return None
    five, hour = row.get('cache_write_5m_tokens'), row.get('cache_write_1h_tokens')
    if write == 0:
        five = hour = 0
    if five is None or hour is None or inp - read - write < 0:
        return None
    return quote(row.get('model'), uncached=inp - read - write, cache_read=read, cache_write_5m=five,
                 cache_write_1h=hour, output=out)
