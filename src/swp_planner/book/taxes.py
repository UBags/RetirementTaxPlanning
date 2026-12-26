# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""taxes.py -- the tax of a year, from what was sold and received in it.

The engine works with three kinds of gain. Here each sale is taxed by when its
units were bought and sold, as in a tax return:

* debt funds: at the slab. Units bought before April 2023 and held for more
  than 24 months at the long-term rate.
* equity funds: 20% within 12 months, then the long-term rate past the yearly
  exemption.
* others (gold, international): at the slab within 24 months, 12 if listed,
  then the long-term rate.

A short-term loss can be set off against any gain, a long-term one only
against long-term gains, both in the eight tax years that follow. Where the law
leaves the order open, the order with the least tax is taken.

Not included: surcharge (income above Rs 50 lakh), and the price of January
2018 that counts as cost for equity bought before.
"""
from __future__ import annotations

import datetime as dt
import itertools
from dataclasses import dataclass, field, replace
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from swp_planner.book import ledger
from swp_planner.core.engine import (
    CESS,
    _nil_slab_upper,
    compute_slab_tax,
)
from swp_planner.core.models import AppState, OtherIncome

LAKH = 100000
#: Within 12 months, on equity funds
SHORT_EQUITY_RATE = 0.20
DEBT_RULE = dt.date(2023, 4, 1)
YEARS_CARRIED = 8
#: Rs lakh: below this much tax for the year there is no advance tax
ADVANCE_FROM = 0.10
#: By this day, so much of the year's tax in all
INSTALMENTS = ((6, 15, 0.15), (9, 15, 0.45), (12, 15, 0.75), (3, 15, 1.0))


@dataclass(frozen=True)
class Gains:
    """Rs lakh; a loss is negative."""
    slab: float = 0.0                   # short-term, at the slab
    short_equity: float = 0.0
    long_equity: float = 0.0
    long_other: float = 0.0

    @property
    def total(self) -> float:
        return (self.slab + self.short_equity + self.long_equity
                + self.long_other)


SHORT, LONG = ("slab", "short_equity"), ("long_equity", "long_other")


@dataclass
class Year:
    """A purse's tax year."""
    year: int
    gains: Gains
    #: Losses of earlier years, positive figures
    short_in: float = 0.0
    long_in: float = 0.0
    taxable: Gains = Gains()            # after losses, before the exemption
    assessable: float = 0.0             # other income
    tax: float = 0.0
    #: Of this and earlier years: (year, short, long)
    losses: List[Tuple[int, float, float]] = field(default_factory=list)


def plan_year(state: AppState, year: int) -> int:
    """The plan year (1 is the first) of the tax year that begins in `year`."""
    return year - ledger.tax_year(state.investment_date) + 1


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
    if kind == "equity":
        return ("long_equity" if sold > months_later(bought, 12)
                else "short_equity")
    if kind == "debt" and bought >= DEBT_RULE:
        return "slab"
    name = fund.upper()
    listed = "ETF" in name and "FUND OF FUND" not in name and "FOF" not in name
    return ("long_other" if sold > months_later(bought, 12 if listed else 24)
            else "slab")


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
    entity = "huf" if purse == "huf" else "individual"
    fy = min(max(1, plan_year(state, year)), state.horizon)
    slab, equity, other = (
        state.get_debt_tax_chunk(fy, entity),
        state.get_equity_tax_chunk(fy, entity),
        state.get_other_tax_chunk(fy, entity))
    income = assessable + g.slab
    # What the nil slab has left covers other gains, for residents
    spare = max(0.0, _nil_slab_upper(slab) - income) if slab and (
        entity == "huf" or state.taxpayer.resident) else 0.0
    special = 0.0
    for gain, free, rate in (
            (g.short_equity, 0.0, SHORT_EQUITY_RATE),
            (g.long_other, 0.0, other.tax_rate if other else 0.0),
            (g.long_equity, equity.exempt_limit if equity else 0.0,
             equity.tax_rate if equity else 0.0)):
        gain = max(0.0, gain - free)
        used = min(gain, spare)
        spare -= used
        special += (gain - used) * rate
    # Without the rebate, which "huf" does not have
    ordinary = compute_slab_tax(income, slab, "huf") / (1 + CESS) if slab else 0
    if entity == "individual" and slab and state.taxpayer.resident:
        # The rebate looks at the whole income, and is for slab tax only
        ordinary = min(ordinary, max(0.0, assessable + g.total
                                     - slab.exempt_limit))
    return (ordinary + special) * (1 + CESS)


def set_off(g: Gains, short: float, long: float,
            tax: Callable[[Gains], float]) -> Tuple[Gains, float, float]:
    """(what is left to tax, short-term and long-term losses left over)."""
    short += sum(max(0.0, -getattr(g, k)) for k in SHORT)
    long += sum(max(0.0, -getattr(g, k)) for k in LONG)
    g = Gains(**{k: max(0.0, getattr(g, k)) for k in SHORT + LONG})
    if short + long <= 0:
        return g, 0.0, 0.0
    best = None
    for first in itertools.permutations(LONG):
        for order in itertools.permutations(SHORT + LONG):
            left, s, lo = {k: getattr(g, k) for k in SHORT + LONG}, short, long
            for k in first:
                used = min(lo, left[k])
                left[k] -= used
                lo -= used
            for k in order:
                used = min(s, left[k])
                left[k] -= used
                s -= used
            got = Gains(**left)
            t = tax(got)
            if best is None or t < best[0] - 1e-12:
                best = t, got, s, lo
    return best[1:]


def years(state: AppState, purse: str, sales: Iterable[ledger.Sale],
          kind_of: Callable[[int, str], str], upto: int) -> Dict[int, Year]:
    """Every tax year of a purse up to one, each with the losses of those
    before."""
    gains = gains_of(sales, purse, kind_of)
    owed = sorted((x.year, x.short, x.long) for x in state.taxpayer.losses
                  if x.purse == purse and x.year < upto)
    first = min([upto, *gains, *(y + 1 for y, *_ in owed)])
    entity = "huf" if purse == "huf" else "individual"
    out: Dict[int, Year] = {}
    for y in range(first, upto + 1):
        # Losses entered for a later year wait for it
        mine = [x for x in owed if y - YEARS_CARRIED <= x[0] < y]
        later = [x for x in owed if x[0] >= y]
        fy = plan_year(state, y)
        income = state.other_income(purse, fy).assessable if fy >= 1 else 0.0
        if 1 <= fy and (purse, fy) not in state.actual_income:
            # The plan's first year has the months from its start only
            income = state.planned_income(purse, fy).assessable(1, 12, entity)
            more = state.unplanned_income.get((purse, fy))
            income += more.assessable if more else 0.0
        now = Year(y, gains.get(y, Gains()), sum(x[1] for x in mine),
                   sum(x[2] for x in mine), assessable=income)

        def tax(g, y=y, income=income):
            return tax_of(state, purse, y, income, g)
        now.taxable, short, long = set_off(now.gains, now.short_in,
                                           now.long_in, tax)
        now.tax = tax(now.taxable)
        # The oldest are used first, so the newest are left
        for x in [(y, short, long)] + mine[::-1]:
            old = x[0] < y
            s, lo = ((min(short, x[1]), min(long, x[2])) if old else (
                min(short, sum(max(0.0, -getattr(now.gains, k)) for k in SHORT)),
                min(long, sum(max(0.0, -getattr(now.gains, k)) for k in LONG))))
            short, long = short - s, long - lo
            if s + lo > 1e-9:
                now.losses.insert(0, (x[0], s, lo))
        owed = now.losses + later
        out[y] = now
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
    Rs lakh. Either one, not both to the full: see Engine._harvest_purse."""
    fy = min(max(1, plan_year(state, now.year)), state.horizon)

    def more(kind: str) -> float:
        low, high = 0.0, 100.0
        for _ in range(40):
            mid = (low + high) / 2
            g = replace(now.gains, **{kind: getattr(now.gains, kind) + mid})
            left, *_ = set_off(g, now.short_in, now.long_in, lambda x: tax_of(
                state, purse, now.year, now.assessable, x))
            if tax_of(state, purse, now.year, now.assessable, left
                      ) > now.tax + 1e-7:
                high = mid
            else:
                low = mid
        return low
    return (more("long_equity") if state.get_equity_tax_chunk(
        fy, "huf" if purse == "huf" else "individual") else 0.0, more("slab"))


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
