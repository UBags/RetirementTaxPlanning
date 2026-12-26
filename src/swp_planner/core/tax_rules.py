# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""tax_rules.py -- the tax of a year, for the plan and for what was done.

One calculation, used by the engine for the years ahead and by book/taxes.py
for real trades, so that the two cannot give different figures for the same
year.

* debt funds: at the slab. Units bought before April 2023 and held for more
  than 24 months at the long-term rate.
* equity funds: 20% within 12 months, then the long-term rate past the yearly
  exemption.
* others (gold, international): at the slab within 24 months, 12 if listed,
  then the long-term rate.

A resident individual pays no slab tax up to the rebate limit (s.87A), and
just above it no more than what is over it. The limit looks at the whole
income, gains included; the rebate is for slab tax only. What other income
leaves of the nil slab covers the other gains of residents and of the HUF,
once.

A short-term loss can be set off against any gain, a long-term one only
against long-term gains, both in the eight tax years that follow. Where the law
leaves the order open, the order with the least tax is taken.

Not included: surcharge (income above Rs 50 lakh), and the price of January
2018 that counts as cost for equity bought before.
"""
from __future__ import annotations

import datetime as dt
import itertools
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, NamedTuple, Tuple

from swp_planner.config.configuration import config
from swp_planner.core.models import AppState, TaxChunk
from swp_planner.core.pro_rated_utils import months_in_fy

CESS = config.cess_rate
#: Within 12 months, on equity funds
SHORT_EQUITY_RATE = 0.20
#: Debt funds bought from this day on are always taxed at the slab
DEBT_RULE = dt.date(2023, 4, 1)
YEARS_CARRIED = 8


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
#: (tax year, short-term, long-term), positive figures
Owed = List[Tuple[int, float, float]]


@dataclass
class Year:
    """A purse's tax year."""
    year: int
    gains: Gains
    #: Losses of earlier years, positive figures
    short_in: float = 0.0
    long_in: float = 0.0
    #: The same, by the year they were made in, with those of later years
    owed: Owed = field(default_factory=list)
    taxable: Gains = Gains()            # after losses, before the exemption
    assessable: float = 0.0             # other income
    tax: float = 0.0
    #: Of this and earlier years
    losses: Owed = field(default_factory=list)


def tax_year(on: dt.date) -> int:
    """The calendar year in which the tax year of this date begins."""
    return on.year - (on.month < 4)


def plan_year(state: AppState, year: int) -> int:
    """The plan year (1 is the first) of the tax year that begins in `year`."""
    return year - tax_year(state.investment_date) + 1


def entity_of(purse: str) -> str:
    return "huf" if purse == "huf" else "individual"


# ── which kind of gain ───────────────────────────────────────────────────────

def months_to_long(kind: str, fund: str) -> int:
    """Held for more months than this, a gain is long-term. `kind`: equity,
    other, or debt bought before April 2023."""
    name = fund.upper()
    listed = "ETF" in name and "FUND OF FUND" not in name and "FOF" not in name
    return 12 if kind == "equity" or listed else 24


def head(kind: str, bought_from_2023: bool, is_long: bool) -> str:
    """Which of Gains a sale belongs to."""
    if kind == "equity":
        return "long_equity" if is_long else "short_equity"
    if kind == "debt" and bought_from_2023:
        return "slab"
    return "long_other" if is_long else "slab"


# ── tax ──────────────────────────────────────────────────────────────────────

def nil_slab_upper(chunk: TaxChunk) -> float:
    if chunk is None:
        return 0.0
    for slab in chunk.slabs:
        if slab.rate == 0.0:
            return slab.upper
    return 0.0


def _by_slab(income: float, chunk: TaxChunk) -> float:
    return sum(max(0.0, min(income, s.upper) - s.lower) * s.rate
               for s in chunk.slabs) if chunk is not None else 0.0


def compute_slab_tax(income: float, chunk: TaxChunk, entity: str) -> float:
    """With cess, on income that has no part taxed at rates of its own."""
    if income <= 0 or chunk is None:
        return 0.0
    tax = _by_slab(income, chunk)
    if entity == "individual":
        tax = min(tax, max(0.0, income - chunk.exempt_limit))
    return tax * (1 + CESS)


def _rules(state: AppState, purse: str, fy: int):
    fy = min(max(1, fy), state.horizon)
    entity = entity_of(purse)
    return (state.get_debt_tax_chunk(fy, entity),
            state.get_equity_tax_chunk(fy, entity),
            state.get_other_tax_chunk(fy, entity),
            entity == "individual" and state.taxpayer.resident,     # rebate
            entity == "huf" or state.taxpayer.resident)    # nil slab for gains


def tax_parts(state: AppState, purse: str, fy: int, assessable: float,
              g: Gains) -> Dict[str, float]:
    """Rs lakh, with cess, by the kinds of Gains: `slab` is on other income
    too. `g` is what losses have left."""
    slab, equity, other, rebate, shared = _rules(state, purse, fy)
    income = assessable + g.slab
    spare = (max(0.0, nil_slab_upper(slab) - income) if slab and shared
             else 0.0)
    out = {}
    for kind, free, rate in (
            ("short_equity", 0.0, SHORT_EQUITY_RATE),
            ("long_other", 0.0, other.tax_rate if other else 0.0),
            ("long_equity", equity.exempt_limit if equity else 0.0,
             equity.tax_rate if equity else 0.0)):
        gain = max(0.0, getattr(g, kind) - free)
        used = min(gain, spare)
        spare -= used
        out[kind] = (gain - used) * rate * (1 + CESS)
    ordinary = _by_slab(income, slab)
    if rebate and slab:
        ordinary = min(ordinary, max(0.0, assessable + g.total
                                     - slab.exempt_limit))
    out["slab"] = ordinary * (1 + CESS)
    return out


def tax_of(state: AppState, purse: str, fy: int, assessable: float,
           g: Gains = Gains()) -> float:
    return sum(tax_parts(state, purse, fy, assessable, g).values())


def set_off(g: Gains, short: float, long: float,
            tax: Callable[[Gains], float]) -> Tuple[Gains, float, float]:
    """(what is left to tax, short-term and long-term losses left over)."""
    short += sum(max(0.0, -getattr(g, k)) for k in SHORT)
    long += sum(max(0.0, -getattr(g, k)) for k in LONG)
    if short + long <= 0:
        return g, 0.0, 0.0
    g = Gains(**{k: max(0.0, getattr(g, k)) for k in SHORT + LONG})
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


def usable(owed: Iterable, year: int) -> Owed:
    """The losses of earlier years that this one can use, oldest first."""
    return sorted(x for x in owed if year - YEARS_CARRIED <= x[0] < year)


def settle(state: AppState, purse: str, year: int, assessable: float,
           gains: Gains, owed: Iterable = ()) -> Year:
    """The tax of a year, and the losses that go on to the next."""
    mine = usable(owed, year)
    fy = plan_year(state, year)
    now = Year(year, gains, sum(x[1] for x in mine), sum(x[2] for x in mine),
               owed=list(owed), assessable=assessable)

    def tax(g):
        return tax_of(state, purse, fy, assessable, g)
    now.taxable, short, long = set_off(gains, now.short_in, now.long_in, tax)
    now.tax = tax(now.taxable)
    # The oldest are used first, so the newest are left
    for x in [(year, short, long)] + mine[::-1]:
        s, lo = ((min(short, x[1]), min(long, x[2])) if x[0] < year else (
            min(short, sum(max(0.0, -getattr(gains, k)) for k in SHORT)),
            min(long, sum(max(0.0, -getattr(gains, k)) for k in LONG))))
        short, long = short - s, long - lo
        if s + lo > 1e-9:
            now.losses.insert(0, (x[0], s, lo))
    # Losses entered for a later year wait for it
    now.losses += [x for x in owed if x[0] >= year]
    return now


def assessable_income(state: AppState, purse: str, fy: int
                      ) -> Tuple[float, float]:
    """(other income that the tax of the whole year is on, and what of it came
    before the plan began). They differ in the plan's first year only."""
    if fy < 1:
        return 0.0, 0.0
    income = state.other_income(purse, fy).assessable
    months = months_in_fy(state.investment_date, fy)
    if months >= 12:
        return income, 0.0
    entity = entity_of(purse)
    actual = state.actual_income.get((purse, fy))
    more = state.unplanned_income.get((purse, fy))
    extra = more.assessable if more else 0.0
    if actual is not None:
        return income, max(0.0, income - extra
                           - actual.assessable(1, months, entity))
    whole = state.planned_income(purse, fy).assessable(1, 12, entity) + extra
    return whole, max(0.0, whole - income)


# ── what can still be sold without tax ───────────────────────────────────────

class Room(NamedTuple):
    """Rs lakh of gain that adds no tax this year. Each on its own, not all
    together."""
    equity: float                       # long-term
    exempt: float                       # the same, without the nil slab
    slab: float
    #: Gains of any kind before the rebate, or for the HUF the nil slab, is
    #: used up. Infinite where neither is at stake
    limit: float


def room(state: AppState, purse: str, fy: int, assessable: float,
         gains: Gains, owed: Iterable = ()) -> Room:
    """With losses there can be more, by setting them off differently."""
    slab, equity, _, rebate, shared = _rules(state, purse, fy)
    if slab is None:
        free = equity.exempt_limit if equity else 0.0
        return Room(free, free, 0.0, float("inf"))
    mine = usable(owed, tax_year(state.investment_date) + fy - 1)
    g, short, long = set_off(
        gains, sum(x[1] for x in mine), sum(x[2] for x in mine),
        lambda x: tax_of(state, purse, fy, assessable, x))
    free = equity.exempt_limit if equity else 0.0
    income, nil = assessable + g.slab, nil_slab_upper(slab)
    spare = max(0.0, nil - income)
    special = g.short_equity + g.long_other + max(0.0, g.long_equity - free)
    unused = max(0.0, spare - special) if shared else 0.0
    left, limit = spare, float("inf")
    if rebate:
        below = slab.exempt_limit - assessable - g.total
        left = max(spare, below, 0.0)
        if _by_slab(income, slab) > max(0.0, -below) + 1e-12:
            limit = max(0.0, below)     # slab tax that the rebate takes off
    if shared and special > 0.0 and spare > 0.0:
        left = min(left, unused)        # other gains use the nil slab already
    if gains.slab < 0.0 and any(getattr(gains, k) > getattr(g, k) + 1e-12
                                for k in ("short_equity",) + LONG):
        # A loss at the slab covers other gains, and would no longer
        left = 0.0
    exempt = max(0.0, free - g.long_equity)
    lost = short + long
    return Room((min(exempt + unused, limit) + lost) if equity else 0.0,
                (min(exempt, limit) + lost) if equity else 0.0,
                left + short,
                limit if purse != "huf" else left + short)


def free_gain_capacity(chunk: TaxChunk, entity: str,
                       assessable_other: float,
                       gain_realised: float = 0.0) -> float:
    """Slab-taxed gain still realisable this year at no more tax, where there
    are no other gains: up to the rebate limit for the individual, to the end
    of the nil slab for the HUF, which has no rebate. Room for the transition
    planner, which works on whole windows; see room() for a year with its
    gains."""
    if chunk is None:
        return 0.0
    limit = (chunk.exempt_limit if entity == "individual"
             else nil_slab_upper(chunk))
    return max(0.0, limit - assessable_other - gain_realised)
