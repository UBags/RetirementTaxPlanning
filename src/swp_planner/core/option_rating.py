# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""option_rating.py -- what an option earns for the risk it takes.

    Reward for risk = (CAGR - risk-free rate) / Risk

CAGR   What all the money earns a year, counting what is put in, what is
       withdrawn and what is left, each at its date (the internal rate of
       return). The final corpus alone would favour whoever draws less.
Risk   Half of volatility plus half of worst fall: the two the funds are chosen
       on. Each month counts by the money invested in it, as a fall of 3% on
       Rs 100 L is not one of 3% on Rs 1,500 L.

An average hides a rough start, so the riskiest period and the largest fall in
rupees are given too. Volatility and worst fall are those of the funds chosen
for each period: weighted averages of their latest figures, not a forecast.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

KINDS = ("debt", "equity", "other")


@dataclass
class Rating:
    cagr: float             # percent, like the next five
    std: float
    fall: float
    risk: float
    worst_risk: float       # the period with the highest risk
    reward: float           # see above; no unit
    worst_years: str
    biggest_fall: float     # Rs L: worst fall x corpus, in the worst month
    left: float             # Rs L


def _yearly_rate(flows: List[float], left: float) -> Optional[float]:
    """The rate at which `flows` (one a month; put in +, taken out -) grow to
    `left`, percent a year."""
    from scipy.optimize import brentq
    n = len(flows)

    def over(rate):
        return sum(x * (1 + rate) ** ((n - 1 - m) / 12)
                   for m, x in enumerate(flows) if x) - left
    low, high = -0.5, 1.0
    if over(low) * over(high) > 0:
        return None
    return 100 * brentq(over, low, high, xtol=1e-10)


def rate(state, personal: list, huf: list, risk_free: float) -> Optional[Rating]:
    """From an option and its monthly cash flows. None if no money is invested
    or its funds are not chosen. `risk_free` is a fraction."""
    periods = []
    for c in state.allocation_chunks:
        held = [f for f in c.funds if f.allocation > 0]
        total = sum(f.allocation for f in held)
        if not total:
            return None
        periods.append((
            c.year_from, c.year_to,
            sum(f.allocation * abs(f.std_dev or 0) for f in held) / total,
            100 * sum(f.allocation * abs(f.max_dd or 0) for f in held) / total))
    n = max((r.month_idx for r in personal), default=-1) + 1
    flows, money, end, year = [0.0] * n, [0.0] * n, [0.0] * n, [1] * n
    for rows, purse in ((personal, "personal"), (huf or [], "huf")):
        for r in rows:
            m = r.month_idx
            year[m] = r.fy_year
            flows[m] += (getattr(r, f"windfall_{purse}")
                         - sum(getattr(r, f"wd_{k}") for k in KINDS))
            money[m] += sum(getattr(r, f"corpus_{k}_start") for k in KINDS)
            end[m] += sum(getattr(r, f"corpus_{k}_end") for k in KINDS)
    if not periods or not sum(money):
        return None
    cagr = _yearly_rate(flows, end[-1])
    if cagr is None:
        return None
    std = fall = biggest = 0.0
    for y, x in zip(year, money, strict=True):
        s, d = next(((s, d) for a, b, s, d in periods if a <= y <= b),
                    periods[-1][2:])
        std += x * s
        fall += x * d
        biggest = max(biggest, x * d / 100)
    std, fall = std / sum(money), fall / sum(money)
    risk = (std + fall) / 2
    worst = max(periods, key=lambda p: p[2] + p[3])
    return Rating(
        cagr=cagr, std=std, fall=fall, risk=risk,
        worst_risk=(worst[2] + worst[3]) / 2,
        reward=(cagr - 100 * risk_free) / risk if risk > 0 else float("inf"),
        worst_years=f"{worst[0]}–{worst[1]}", biggest_fall=biggest, left=end[-1])
