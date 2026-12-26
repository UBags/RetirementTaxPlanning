# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""stress.py -- the plan from here, if things go worse than expected."""
from __future__ import annotations

import copy
from dataclasses import dataclass, replace
from typing import Callable, List, Optional

from swp_planner.book.ledger import LedgerError
from swp_planner.book.replan import Replan, Start, least_cut
from swp_planner.core.engine import Holdings


@dataclass
class Trouble:
    equity: float = 40.0                # percent it falls at once, and gold too
    debt: float = 5.0
    lower: float = 1.0                  # points a year less from every fund
    dearer: float = 1.0                 # percent a year more income needed


@dataclass
class Case:
    name: str
    plan: Replan
    cut: Optional[int]                  # percent off the income that lasts


def fallen(held: Holdings, kinds: dict, t: Trouble) -> Holdings:
    """What is held after prices fell. A lot's units are at a NAV of 1."""
    def lots(name, old):
        f = 1 - (t.debt if kinds.get(name) == "debt" else t.equity) / 100
        return [replace(x, units=x.units * f, purchase_nav=x.purchase_nav / f)
                for x in old]
    return replace(held, lots={
        purse: {n: {a: lots(n, x) for a, x in accounts.items()}
                for n, accounts in funds.items()}
        for purse, funds in held.lots.items()})


def stress(start: Start, t: Trouble,
           tick: Callable[[], None] = lambda: None) -> List[Case]:
    """With the money that is certain. Each of the three, and all at once."""
    if start.holdings is None:
        raise LedgerError("Nothing is held yet.")
    if not (0 <= t.equity < 100 and 0 <= t.debt < 100):
        raise LedgerError("A fall is from 0 to 99 percent.")
    state = start.state
    kinds = {f.name: f.fund_type for f in [
        *start.holdings.funds, *(f for c in state.allocation_chunks
                                 for f in c.funds)]}
    low = fallen(start.holdings, kinds, t)
    more = copy.copy(state)
    more.annual_requirements = {
        y: state.get_requirement(y)
        * (1 + t.dearer / 100) ** max(0, y - start.year)
        for y in state.fy_range()}
    out = []
    for name, part in (
            ("As planned", start),
            (f"Now: equity −{t.equity:g}%, debt −{t.debt:g}%",
             replace(start, holdings=low)),
            (f"Returns {t.lower:g} points a year lower",
             replace(start, lower=t.lower)),
            (f"Income need rises {t.dearer:g}% a year more",
             replace(start, state=more)),
            ("All three", replace(start, holdings=low, state=more,
                                  lower=t.lower))):
        plan, cut = least_cut(part, tick, expected=False)
        out.append(Case(name, plan, cut))
    return out
