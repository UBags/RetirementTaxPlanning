# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""option_rating.py -- what an option earns for the risk it takes.

    Reward for risk = (CAGR - risk-free rate) / Risk

CAGR   What all the money earns a year, counting what is put in, what is
       withdrawn and what is left, each at its date (the internal rate of
       return). The final corpus alone would favour whoever draws less.
Risk   Half of volatility plus half of worst fall: the two the funds are chosen
       on. Each month counts by what its money grows to by the end of the plan,
       since Rs 1 lost early also loses the growth of all the years after it.
       The money of the day alone makes early risk look almost free. Squares
       are averaged, as variances add up and a plain average hides a rough
       period behind calm ones.

Spread The standard deviation of the final corpus, if every month's return is
       off by chance and by itself, and withdrawals stay as planned: about two
       chances in three that it ends within this much of the figure planned.

Volatility and worst fall are those of the funds chosen for each period:
weighted averages of their latest figures. That takes all the funds to fall
together, which errs on the safe side, and it is not a forecast.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional

KINDS = ("debt", "equity", "other")
#: Rewards closer than this to the best are level with it. Volatility measured
#: over ten years of months is itself only good to about 6%, and here two such
#: figures are compared.
LEVEL = 0.15


@dataclass
class Rating:
    cagr: float             # percent, like the next five
    std: float
    fall: float
    risk: float
    worst_risk: float       # the period with the highest risk
    reward: float           # see above; no unit
    worst_years: str
    fall_cost: float        # Rs L less at the end, if the worst fall of a
                            # period came once, at the worst moment
    left: float             # Rs L
    spread: float           # Rs L, see above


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
    put_in = [0.0] * n
    for rows, purse in ((personal, "personal"), (huf or [], "huf")):
        for r in rows:
            m = r.month_idx
            year[m] = r.fy_year
            put_in[m] += getattr(r, f"windfall_{purse}")
            flows[m] -= sum(getattr(r, f"wd_{k}") for k in KINDS)
            money[m] += sum(getattr(r, f"corpus_{k}_start") for k in KINDS)
            end[m] += sum(getattr(r, f"corpus_{k}_end") for k in KINDS)
    if not periods or not sum(money):
        return None
    put_in[0] = money[0]                # with what was there at the start
    flows = [a + b for a, b in zip(put_in, flows, strict=True)]
    cagr = _yearly_rate(flows, end[-1])
    if cagr is None:
        return None
    std = fall = cost = spread = total = 0.0
    growth = 1.0                        # from month m to the end
    for m in reversed(range(n)):
        if m + 1 < n and end[m] > 0:
            growth *= max(0.0, money[m + 1] - put_in[m + 1]) / end[m]
        s, d = next(((s, d) for a, b, s, d in periods if a <= year[m] <= b),
                    periods[-1][2:])
        x = money[m] * growth
        total += x
        std += x * s ** 2
        fall += x * d ** 2
        cost = max(cost, x * d / 100)
        spread += (x * s / 100) ** 2 / 12
    if not total:
        return None
    std, fall = math.sqrt(std / total), math.sqrt(fall / total)
    risk = (std + fall) / 2
    worst = max(periods, key=lambda p: p[2] + p[3])
    return Rating(
        cagr=cagr, std=std, fall=fall, risk=risk,
        worst_risk=(worst[2] + worst[3]) / 2,
        reward=(cagr - 100 * risk_free) / risk if risk > 0 else float("inf"),
        worst_years=f"{worst[0]}–{worst[1]}", fall_cost=cost, left=end[-1],
        spread=math.sqrt(spread))


def ranks(rewards: list) -> list:
    """"1", "2", ... for each, None where there is no reward. Those level with
    the best (LEVEL) share the first place, as "1="."""
    known = sorted((x for x in rewards if x is not None), reverse=True)
    if not known:
        return [None] * len(rewards)
    top = [x for x in known if known[0] - x <= LEVEL * abs(known[0])]
    first = "1=" if len(top) > 1 else "1"
    return [None if x is None else first if x in top
            else str(1 + sum(y > x for y in known)) for x in rewards]
