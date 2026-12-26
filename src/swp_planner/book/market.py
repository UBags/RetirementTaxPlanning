# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""market.py -- what a test book's market does, other than as planned.

Each event starts on the day it is added and changes prices from then on.
Several add up. The plan does not know of them: it always expects the returns
it was made with, as it would in life.
"""
from __future__ import annotations

import datetime as dt
import math
import zlib
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterable

FALL, LOWER, RANDOM = "fall", "lower", "random"
#: How far funds of one kind move together, 0 to 1, with random returns
TOGETHER = 0.9


@dataclass(frozen=True)
class Event:
    kind: str
    since: str                          # 2027-03-28
    #: FALL: percent. LOWER: percentage points a year
    equity: float = 0.0                 # and gold, international
    debt: float = 0.0
    months: int = 0                     # how long the fall, or LOWER, lasts;
                                        # LOWER: 0 for always
    back: int = 0                       # months to make up the fall, 0: never
    seed: int = 0

    def __str__(self) -> str:
        day = f"{dt.date.fromisoformat(self.since):%d %b %Y}"
        if self.kind == FALL:
            return (f"From {day}: equity falls {self.equity:g}% and debt "
                    f"{self.debt:g}% over {self.months} months, " + (
                        f"made up in the {self.back} after" if self.back
                        else "never made up"))
        if self.kind == LOWER:
            return (f"From {day}: {self.equity:g} points a year less from "
                    f"equity, {self.debt:g} from debt, " + (
                        f"for {self.months} months" if self.months
                        else "for good"))
        return f"From {day}: ups and downs, no. {self.seed}"


@lru_cache(maxsize=None)
def _draws(seed: int, name: str) -> tuple:
    import numpy as np
    return tuple(np.random.default_rng(
        [seed, zlib.crc32(name.encode())]).standard_normal(600))


def shift(e: Event, day: dt.date, name: str, kind: str, std: float) -> float:
    """What an event has added to the logarithm of a NAV by `day`."""
    since = dt.date.fromisoformat(e.since)
    t = (day - since).days / 365.25 * 12                # months
    if t <= 0:
        return 0.0
    amount = e.debt if kind == "debt" else e.equity
    if e.kind == FALL:
        low = math.log1p(-min(amount, 99.0) / 100)
        if t <= e.months or not e.back:
            return low * min(1.0, t / max(e.months, 1e-9))
        return low * max(0.0, 1 - (t - e.months) / e.back)
    if e.kind == LOWER:
        return -amount / 100 * min(t, e.months or t) / 12
    sigma = std / 100 / math.sqrt(12)
    whole, part = int(t), t - int(t)
    ours, own = _draws(e.seed, kind), _draws(e.seed, name)
    a, b = math.sqrt(TOGETHER), math.sqrt(1 - TOGETHER)
    n = min(whole, 599)
    z = sum(a * ours[i] + b * own[i] for i in range(n)) + part * (
        a * ours[n] + b * own[n])
    return sigma * z - sigma ** 2 / 2 * t


def factor(events: Iterable[Event], day: dt.date, name: str, kind: str,
           std: float) -> float:
    return math.exp(math.fsum(shift(e, day, name, kind, std) for e in events))
