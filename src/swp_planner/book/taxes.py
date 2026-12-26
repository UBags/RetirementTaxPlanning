# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""taxes.py -- the tax of a year, from what was sold and received in it.

Each sale is taxed by when its units were bought and sold, as in a tax return.
The rules are those of the plan: core/tax_rules.py.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, replace
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from swp_planner.book import ledger
from swp_planner.core import tax_rules
from swp_planner.core.models import AppState, OtherIncome
from swp_planner.core.tax_rules import (
    DEBT_RULE,
    Gains,
    Year,
    assessable_income,
    months_to_long,
    plan_year,
    settle,
)

LAKH = 100000
#: Rs lakh: below this much tax for the year there is no advance tax
ADVANCE_FROM = 0.10
#: By this day, so much of the year's tax in all
INSTALMENTS = ((6, 15, 0.15), (9, 15, 0.45), (12, 15, 0.75), (3, 15, 1.0))


def months_later(day: dt.date, n: int) -> dt.date:
    """The same day n months on, or the last of a shorter month."""
    y, m = divmod(day.year * 12 + day.month - 1 + n, 12)
    for d in range(day.day, 27, -1):
        try:
            return dt.date(y, m + 1, d)
        except ValueError:
            pass
    return dt.date(y, m + 1, day.day)


def head(kind: str, fund: str, bought: dt.date, sold: dt.date) -> str:
    """Which of Gains a sale belongs to. `kind`: debt, equity or other."""
    return tax_rules.head(kind, bought >= DEBT_RULE, sold > months_later(
        bought, months_to_long(kind, fund)))


def gains_of(sales: Iterable[ledger.Sale], purse: str,
             kind_of: Callable[[int, str], str]) -> Dict[int, Gains]:
    """{tax year: gains}. kind_of(scheme code, name) -> debt, equity, other"""
    out: Dict[int, Dict[str, float]] = {}
    for s in sales:
        if s.key[0] == purse:
            h = head(kind_of(s.key[2], s.fund), s.fund, s.bought, s.sold)
            year = out.setdefault(ledger.tax_year(s.sold), {})
            year[h] = year.get(h, 0.0) + float(s.gain) / LAKH
    return {y: Gains(**g) for y, g in out.items()}


def tax_of(state: AppState, purse: str, year: int, assessable: float,
           g: Gains) -> float:
    """Rs lakh, with cess, on gains that are left after losses."""
    return tax_rules.tax_of(state, purse, plan_year(state, year), assessable, g)


def years(state: AppState, purse: str, sales: Iterable[ledger.Sale],
          kind_of: Callable[[int, str], str], upto: int) -> Dict[int, Year]:
    """Every tax year of a purse up to one, each with the losses of those
    before."""
    gains = gains_of(sales, purse, kind_of)
    owed = sorted((x.year, x.short, x.long) for x in state.taxpayer.losses
                  if x.purse == purse and x.year < upto)
    first = min([upto, *gains, *(y + 1 for y, *_ in owed)])
    out: Dict[int, Year] = {}
    for y in range(first, upto + 1):
        # The plan's first year has the months from its start only
        income, _ = assessable_income(state, purse, plan_year(state, y))
        out[y] = settle(state, purse, y, income, gains.get(y, Gains()), owed)
        owed = out[y].losses
    return out


# ── advance tax ──────────────────────────────────────────────────────────────

@dataclass
class Advance:
    exempt: str                         # why there is none, or ""
    due: Optional[dt.date] = None       # the next day to pay by
    share: float = 0.0
    amount: float = 0.0                 # Rs lakh, still to be paid by then


def advance_tax(state: AppState, purse: str, year: int, tax: float,
                tds: float, paid: float, today: dt.date,
                business: bool = False, presumed: bool = False) -> Advance:
    """`tax`: on the whole year's other income and the gains made so far. Tax
    on a gain is due from the first instalment after it, so later gains count
    when they are made. `business`: there was income from one this year,
    `presumed`: all of it taxed on half, for which one instalment is enough."""
    who = state.taxpayer
    business = business or who.business
    presumed = presumed and not who.business
    if purse == "personal" and who.resident and who.senior_in(year) \
            and not business:
        return Advance("none: resident, 60 or over, and no business income. "
                       "Pay what is due before filing the return")
    if tax - tds < ADVANCE_FROM:
        return Advance("none: less than ₹10,000 for the year after TDS")
    for month, day, share in INSTALMENTS:
        due = dt.date(year + (month < 4), month, day)
        if today <= due and (share == 1.0 or not presumed):
            break
    else:
        due, share = dt.date(year + 1, 3, 31), 1.0
        if today > due:
            return Advance("the year is over: pay the rest before filing the "
                           "return", amount=max(0.0, tax - tds - paid))
    return Advance("", due, share, max(0.0, share * (tax - tds) - paid))


def room(state: AppState, purse: str, now: Year) -> Tuple[float, float]:
    """(equity, debt) gains that can still be made this tax year without tax,
    Rs lakh. Either one, not both to the full."""
    left = tax_rules.room(state, purse, plan_year(state, now.year),
                          now.assessable, now.gains, now.owed)
    if now.taxable == now.gains and not now.owed:
        return left.equity, left.slab

    def more(kind: str, low: float) -> float:
        """With losses it also depends on what they are set off against."""
        high = 100.0
        for _ in range(40):
            mid = (low + high) / 2
            g = replace(now.gains, **{kind: getattr(now.gains, kind) + mid})
            if settle(state, purse, now.year, now.assessable, g,
                      now.owed).tax > now.tax + 1e-7:
                high = mid
            else:
                low = mid
        return low
    return (more("long_equity", left.equity) if left.equity else 0.0,
            more("slab", left.slab))


def streams() -> List[Tuple[str, str]]:
    """(field, label) of the kinds of other income."""
    return [("salary", "Salary"), ("pension", "Pension"),
            ("rental", "Rent"), ("taxable_interest", "Interest, taxable"),
            ("other_taxable", "Other, taxable"),
            ("tax_free_interest", "Interest, tax-free"),
            ("other_non_taxable", "Other, not taxable")]


def bare(income: OtherIncome) -> OtherIncome:
    """The amounts alone, without growth rates."""
    return OtherIncome(**{k: getattr(income, k) for k, _ in streams()})
