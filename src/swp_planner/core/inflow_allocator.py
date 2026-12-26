# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""inflow_allocator.py -- which funds to buy when new money arrives.

Allocate Capital chooses a period's mix for a portfolio that does not exist
yet. New money joins one that does, so what is already held is an input here:
it counts towards every limit and is never sold to make room.

With H the value held in each fund, N the new money and T = sum(H) + N, buy
x >= 0 so that the fund furthest below its target share is as little below as
possible, subject to:

  * all of N is invested, and only in funds of the target mix;
  * H + x keeps within the limits given to Allocate Capital for each fund, each
    sub-category and each fund house, and above its floor for equity. Whatever
    is past its limit already gets nothing more;
  * the whole portfolio is no worse in return, volatility and drawdown than
    the limits, or than the target mix where that is itself past them;
  * no purchase is too small to be accepted, and no fund is taken up for less
    than the smallest share allowed.

The limits on sub-categories and fund houses are for both purses together: what
goes wrong at a fund house goes wrong in both. What the other purse holds is
given as `elsewhere`. Where that leaves no way to place the money, they are
applied to this purse alone.

Return and risk give way, at a price, when the holdings leave no other way.
The rest always has a solution: buying only funds that are short of their
target cannot pass a limit which the target keeps.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp

#: Rs lakh. Rs 5,000: the usual least amount for a first purchase.
MIN_BUY = 0.05
#: Percentage points. Return and risk this close to a limit are left alone:
#: holdings drift, and a chase after 0.01 would distort the mix.
MARGIN = 0.05


@dataclass(frozen=True)
class Limits:
    """In percent, as in Allocate Capital."""
    per_fund: float = 100.0
    per_type: float = 100.0
    per_amc: float = 100.0
    min_per_fund: float = 0.0
    min_return: float = 0.0
    max_std: float = 100.0
    max_dd: float = 100.0
    min_equity: float = 0.0

    @classmethod
    def of(cls, params: Optional[dict], year: int) -> "Limits":
        for c in (params or {}).get("chunks", []):
            if c["year_from"] <= year <= c["year_to"]:
                got = {new: c.get(old) for new, old in (
                    ("per_fund", "max_per_fund"), ("per_type", "max_per_type"),
                    ("per_amc", "max_per_amc"), ("min_per_fund", "min_per_fund"),
                    ("min_return", "min_return"), ("max_std", "max_std_dev"),
                    ("max_dd", "max_dd"), ("min_equity", "min_equity_frac"))}
                return cls(**{k: float(v) for k, v in got.items()
                              if v is not None})
        return cls()


def allocate_inflow(held: Dict[str, float], amount: float,
                    target: Dict[str, float], funds: dict,
                    limits: Limits = Limits(),
                    elsewhere: Optional[Dict[str, float]] = None,
                    notes: Optional[list] = None) -> Dict[str, float]:
    """{fund: amount to buy}, adding up to `amount`. Limits that had to give
    way are put into `notes`, in words.

    held: value of each fund in this purse; target: shares adding up to 1;
    elsewhere: value of each fund in the other purse;
    funds: name -> FundEntry, for every name in any of them.
    """
    if amount <= 0:
        return {}
    names = sorted(n for n in set(held) | set(target)
                   if held.get(n, 0.0) > 0 or target.get(n, 0.0) > 0)
    n = len(names)
    H = np.array([max(0.0, held.get(k, 0.0)) for k in names])
    t = np.array([target.get(k, 0.0) for k in names])
    T = H.sum() + amount
    least = min(MIN_BUY, amount)
    other = {k: v for k, v in (elsewhere or {}).items() if v > 0}
    notes = notes if notes is not None else []
    for there in ((other, {}) if other else ({},)):
        for min_share in (limits.min_per_fund / 100, 0.0):
            for smallest in (least, 0.0):
                x = _solve(names, H, t, T, amount, funds, limits, smallest,
                           min_share, there)
                if x is not None:
                    if other and not there:
                        notes.append("the fund house and sub-category limits "
                                     "hold for this purse alone, not for both "
                                     "together")
                    if min_share < limits.min_per_fund / 100:
                        notes.append("a new fund starts below the smallest "
                                     f"share of {limits.min_per_fund:g}%")
                    if smallest < least:
                        notes.append("a purchase is under the usual least "
                                     "amount of ₹5,000")
                    x[x < 1e-9] = 0.0
                    x *= amount / x.sum()
                    return {k: float(v) for k, v in zip(names, x) if v > 0}
    # Not reached with a target that adds up to 1; the money still goes in.
    notes.append("no way was found within the limits, so it is spread by the "
                 "mix alone")
    return {k: amount * v / t.sum() for k, v in zip(names, t) if v > 0}


def _solve(names, H, t, T, amount, funds, limits, smallest, min_share,
           elsewhere):
    # Unknowns: x (n), whether each fund is bought (n), the largest shortfall
    # as a share of its target, and how far return, volatility and drawdown
    # are past their limits.
    n = len(names)
    size, SHORT, RET, STD, DD = 2 * n + 4, 2 * n, 2 * n + 1, 2 * n + 2, 2 * n + 3
    rows, low, high = [], [], []

    def add(on_x=None, others=(), lo=-np.inf, hi=np.inf):
        row = np.zeros(size)
        if on_x is not None:
            row[:n] = on_x
        for i, v in others:
            row[i] += v
        rows.append(row)
        low.append(lo)
        high.append(hi)

    both = T + sum(elsewhere.values())

    def capped(mask, cap, there):
        """This group's value stays within its cap, its target or what it is,
        with what the other purse has `there`."""
        now = (H * mask).sum() + there
        room = max(cap / 100 * both, (t * mask).sum() * both, now)
        add(mask, hi=room - now)

    add(np.ones(n), lo=amount, hi=amount)

    def kind(k):
        return funds[k].amfi_fund_type or funds[k].fund_type

    def house(k):
        return k.split()[0].title()

    for of, cap in ((kind, limits.per_type), (house, limits.per_amc)):
        groups = [of(k) for k in names]
        for g in sorted(set(groups)):
            capped(np.array([x == g for x in groups], float), cap,
                   sum(v for k, v in elsewhere.items() if of(k) == g))
    equity = np.array([funds[k].fund_type == "equity" for k in names], float)
    floor = min(limits.min_equity / 100, (t * equity).sum())
    if floor > 0:
        # As much as this money can do about it
        need = max(0.0, floor * T - (H * equity).sum())
        add(equity, lo=min(need, amount))

    most = np.where(t > 0, np.maximum(
        0.0, np.maximum(limits.per_fund / 100, t) * T - H), 0.0)
    for i in range(n):
        one = np.eye(n)[i]
        add(one, [(n + i, -most[i])], hi=0.0)
        start = smallest
        if H[i] < 1e-9 and t[i] > 0:
            start = max(smallest, min(min_share, t[i]) * T)
        if start > 0:
            add(one, [(n + i, -min(start, most[i]))], lo=0.0)
        if t[i] > 0:
            add(one, [(SHORT, t[i] * T)], lo=t[i] * T - H[i])

    ret = np.array([funds[k].return_over(1, 30, default=0.0) for k in names])
    std = np.array([funds[k].std_dev or 0.0 for k in names])
    dd = np.array([abs(funds[k].max_dd or 0.0) * 100 for k in names])
    goal = min(limits.min_return, t @ ret) - MARGIN
    add(ret / T, [(RET, 1.0)], lo=goal - H @ ret / T)
    for values, cap, slack in ((std, limits.max_std, STD),
                               (dd, limits.max_dd, DD)):
        add(values / T, [(slack, -1.0)],
            hi=max(cap, t @ values) + MARGIN - H @ values / T)

    cost = np.zeros(size)
    cost[SHORT] = 1.0
    cost[[RET, STD, DD]] = 100.0        # a point past a limit is a lot
    # Among equals, the calmer funds
    cost[:n] = 1e-4 * std / (std.max() or 1.0) / amount
    whole = np.zeros(size)
    whole[n:2 * n] = 1
    top = np.full(size, np.inf)
    top[:n], top[n:2 * n] = most, 1
    got = milp(cost, integrality=whole, bounds=Bounds(np.zeros(size), top),
               constraints=LinearConstraint(np.array(rows), low, high),
               options=dict(mip_rel_gap=1e-6, time_limit=10))
    return got.x[:n].copy() if got.x is not None else None
