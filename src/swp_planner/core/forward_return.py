# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""forward_return.py -- what a fund is assumed to earn in each year ahead.

DEBT FUNDS ("cycle"). The 36-month rolling return follows interest rates. Its
latest major low L and the high H after it are half a wave, T months long. From
where the return stands today it goes on as a sine curve: down to L, up to
L + 5/6 (H - L) in T months, down to L again, and so on. Each month of the
plan grows the fund at the curve's value in that month. Where one figure for a
year is wanted, it is the average over its twelve months.

EQUITY AND HYBRID FUNDS. No cycle is assumed, only growth, and cautiously:

  1. Base = the lowest of the fund's return since it began and its average
     5, 7 and 10-year rolling returns. A fund under five years old uses its
     usual figure (FundEntry.expected_return).
  2. No fund is credited with more than CEILING.
  3. If the last three years beat the base, the excess is given back over the
     next five, so that the eight years together earn the base. Three poor
     years are not made up for.
  4. The fund's usual figure instead, where that is lower.
  5. 90% of the result.

All returns are in percent a year.
"""
from __future__ import annotations

import math
from functools import lru_cache
from typing import Optional, Sequence, Tuple

CYCLE, EQUITY, HYBRID = "cycle", "equity", "hybrid"

NEXT_HIGH = 5 / 6            # of the way from the low back to the last high
HALF_CYCLE_MONTHS = (12, 60)     # a half wave outside these is taken as these
HAIRCUT = 0.9
CEILING = {EQUITY: 12.0, HYBRID: 10.0}
RECENT_YEARS, GIVE_BACK_YEARS = 3, 5
YEARS = 60


def last_cycle(values: Sequence[float]) -> Tuple[int, int]:
    """Positions of the latest major low of a series and of the highest value
    from there on: the last half wave that has been completed.

    A low is major when the series fell half its range to reach it, and counts
    once it has won back a quarter. Until then the fall is still under way and
    the low before it is used. Without any such low, the lowest value of all.
    """
    spread = max(values) - min(values)
    high, low, candidate = values[0], None, None
    for i, v in enumerate(values):
        if candidate is not None:
            if v < values[candidate]:
                candidate = i
            elif v - values[candidate] >= spread / 4:
                low, high, candidate = candidate, v, None
        else:
            high = max(high, v)
            if high - v >= spread / 2 > 0 or (low is not None
                                              and v < values[low]):
                candidate = i
    if low is None:
        low = min(range(len(values)), key=values.__getitem__)
    return low, max(range(low, len(values)), key=values.__getitem__)


def half_wave(low: float, high: float, months: int) -> list:
    """The sine curve from the low to the high, one value a month."""
    return [low + (high - low) / 2 * (1 - math.cos(math.pi * i / months))
            for i in range(months + 1)] if months else [low]


def cycle_ahead(low: float, high: float, now: float, half_cycle: float,
                month: float) -> float:
    """The 36-month return `month` months from now."""
    t = min(max(half_cycle, HALF_CYCLE_MONTHS[0]), HALF_CYCLE_MONTHS[1])
    low = min(low, now)              # a fund already below its last low
    half = (high - low) / 2
    if half <= 0:
        return low
    now = min(now, high)
    done = math.acos(max(-1.0, min(1.0, (now - low) / half - 1)))
    to_low = (math.pi - done) / math.pi * t
    if month < to_low:
        return low + half * (1 + math.cos(done + math.pi * month / t))
    return low + half * NEXT_HIGH * (1 - math.cos(math.pi * (month - to_low) / t))


@lru_cache(maxsize=4096)
def yearly_returns(model: Optional[str], low: Optional[float],
                   high: Optional[float], now: Optional[float],
                   half_cycle: Optional[float], long_term: Optional[float],
                   usual: Optional[float]) -> Optional[Tuple[float, ...]]:
    """Return of year 1, 2, ... YEARS; None if this fund has only its usual
    figure to go by."""
    if model == CYCLE:
        if None in (low, high, now, half_cycle) or high <= low:
            return None
        return tuple(
            sum(cycle_ahead(low, high, now, half_cycle, 12 * y + m + .5)
                for m in range(12)) / 12 for y in range(YEARS))
    if model not in CEILING:
        return None
    base = long_term if long_term is not None else usual
    if base is None:
        return None
    base = min(base, CEILING[model])
    soon = base
    if now is not None and now > base > -100:
        both = RECENT_YEARS + GIVE_BACK_YEARS
        soon = max(0.0, 100 * (((1 + base / 100) ** both
                                / (1 + now / 100) ** RECENT_YEARS)
                               ** (1 / GIVE_BACK_YEARS) - 1))
        soon = min(soon, base)

    def careful(r):
        r = r if usual is None else min(r, usual)
        return r - (1 - HAIRCUT) * abs(r)
    return tuple(careful(soon if y < GIVE_BACK_YEARS else base)
                 for y in range(YEARS))


def in_month(model: Optional[str], low: Optional[float], high: Optional[float],
             now: Optional[float], half_cycle: Optional[float],
             returns: Sequence[float], month: int) -> float:
    """The yearly rate at which the fund grows in month 0, 1, ... from now.
    `returns` is what yearly_returns() gives for the same fund."""
    if model == CYCLE:
        return cycle_ahead(low, high, now, half_cycle, month + .5)
    return in_year(returns, month // 12 + 1)


def in_year(returns: Sequence[float], year: int) -> float:
    return returns[min(max(year, 1), len(returns)) - 1]


def over_years(returns: Sequence[float], first: int, last: int) -> float:
    """The constant yearly return that comes to the same after these years."""
    years = range(first, max(first, last) + 1)
    growth = math.fsum(math.log1p(in_year(returns, y) / 100) for y in years)
    return 100 * math.expm1(growth / len(years))
