# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""replan.py -- plan again from what is held.

The option's requirements, schedule, other income and allocations are used as
they stand. What happened before today comes from the ledger: the lots with
their dates and prices, this tax year's gains, and the money taken out in it.
Money that the schedule has before this month counts only if it was invested.

Only money that is certain is planned with. What is merely expected (a
confidence below 100% in the schedule) changes the outlook, and nothing else.
"""
from __future__ import annotations

import copy
import datetime as dt
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Callable, Dict, FrozenSet, List, Optional, Tuple

from swp_planner.book import ledger, receipts, taxes
from swp_planner.book.ledger import BUY, SELL, LedgerError
from swp_planner.book.navs import Navs
from swp_planner.book.store import Book, Order, expected_of, orders_of
from swp_planner.core.engine import Holdings, Lot, account_name
from swp_planner.core.models import AppState, FundEntry
from swp_planner.core.net_income_plan import financial_year_of_month, project_plan
from swp_planner.core.pro_rated_utils import plan_months

LAKH = 100000
PURSES = ("personal", "huf")
#: With more uncertain rows than this the chance is not worked out: each may
#: double the number of plans to try
MOST_UNCERTAIN = 5


@dataclass
class Replan:
    orders: List[Order]
    held: float                         # Rs lakh, today
    left: float                         # Rs lakh, at the end of the plan
    #: year the tax year begins -> Rs lakh short of the requirement
    short: Dict[int, float]
    tax_now: float                      # this tax year, both purses
    #: Rs lakh the schedule has before this month and nobody invested
    not_invested: float = 0.0
    #: held, but in no period's mix any more
    leaving: List[str] = field(default_factory=list)
    #: "2027-01" -> corpus at the end of the month, Rs lakh
    expected: Dict[str, float] = field(default_factory=dict)
    #: See PlanSolution.relaxed
    relaxed: list = field(default_factory=list)


@dataclass
class Start:
    """Where planning goes on from."""
    state: AppState                     # with every row of the schedule
    codes: Dict[str, int]
    #: None: nothing is held yet, so the plan starts at its beginning
    holdings: Optional[Holdings] = None
    #: the engine's name of an account -> the real one, where they differ
    real: Dict[str, str] = field(default_factory=dict)
    not_invested: float = 0.0
    transitions: object = None
    lower: float = 0.0                  # points a year less than expected

    @property
    def month(self) -> int:
        return self.holdings.month if self.holdings else 0

    @property
    def year(self) -> int:
        """The plan year it is in."""
        return financial_year_of_month(self.state, self.month)

    @property
    def uncertain(self) -> list:
        """Rows still to come that are not certain."""
        return [w for w in self.state.windfalls if not w.certain
                and self.state.inflow_month(w) >= self.month]


def _month_of(state: AppState, day: dt.date) -> int:
    m = state.month_index(day.year, day.month)
    if not 0 <= m < plan_months(state.investment_date, state.horizon):
        raise LedgerError(f"{day:%d %b %Y} is outside the plan, which starts on "
                          f"{state.investment_date:%d %b %Y} and has "
                          f"{state.horizon} years.")
    return m


def _outsiders(names: Dict[str, str], known: List[AppState],
               metrics: Optional[Path]) -> List[FundEntry]:
    """Funds that are held but in no mix. names: fund -> AMFI fund type."""
    out, seen = [], {}
    for s in known:
        for c in s.allocation_chunks:
            for f in c.funds:
                seen.setdefault(f.name, f)
    for n in names:
        if n in seen:
            out.append(copy.deepcopy(seen[n]))
            continue
        from swp_planner.core.models import tax_category
        if not names[n]:
            raise LedgerError(f"{n} is held, but is neither in a plan nor in "
                              "the fund metrics file, so it cannot be planned "
                              "for. Fetch the fund metrics again.")
        s = AppState()
        s.allocation_chunks = []
        s.funds = [FundEntry(n, tax_category(names[n]), 1.0,
                             amfi_fund_type=names[n])]
        s.import_fund_metrics(str(metrics))
        out += s.funds
    return out


def holdings_of(book: Book, state: AppState, navs: Navs,
                codes: Dict[str, int], types: Dict[str, str],
                known: List[AppState] = (), metrics: Path = None,
                metrics_month: int = 0
                ) -> Tuple[Holdings, Dict[str, str]]:
    """What the engine goes on from, and {the engine's name of an account:
    the real one}. `state` gets today's NAVs. `types`: fund -> AMFI type."""
    today = book.today
    month = _month_of(state, today)
    entries = ledger.in_force(book.entries())
    pos = ledger.position(entries)

    # A fund is known by its code, as names change
    now_called = {code: name for name, code in codes.items()}
    mix = {f.name: f for c in state.allocation_chunks for f in c.funds}

    def name_of(code: int, then: str) -> str:
        return then if then in mix else now_called.get(code, then)

    held = {k: name_of(k[2], h.fund) for k, h in pos.holdings.items()}
    traded = {name_of(e.code, e.fund) for e in entries}
    others = _outsiders({n: types.get(n, "") for n in sorted(traded - set(mix))
                         if n in held.values() or n in types},
                        list(known), metrics)
    kind = {f.name: f.fund_type for f in [*others, *mix.values()]}

    price: Dict[str, Decimal] = {}
    for f in [*others, *(f for c in state.allocation_chunks for f in c.funds)]:
        if f.name not in price:
            got = navs.on(codes.get(f.name), f.name, today)
            price[f.name] = got[1] if got else None
        if price[f.name]:
            f.nav = float(price[f.name])
    lost = sorted({n for n in held.values() if not price.get(n)})
    if lost:
        raise LedgerError("The NAV of these funds is not known, so what is held "
                          "cannot be valued:\n\n" + "\n".join(lost))

    # Accounts by the engine's numbers: its own names first, then any others
    real: Dict[str, str] = {}
    number: Dict[Tuple[str, str], str] = {}
    for purse in PURSES:
        engine_names = {account_name(purse, f"F{i}"): f"F{i}"
                        for i in range(1, 10)}
        mine = sorted({k[1] for k in held if k[0] == purse})
        for a in mine:
            if a in engine_names:
                number[purse, a] = engine_names[a]
        free = (f"F{i}" for i in range(1, 100)
                if f"F{i}" not in {v for (p, _), v in number.items()
                                   if p == purse})
        for a in mine:
            if (purse, a) not in number:
                number[purse, a] = next(free)
                real[account_name(purse, number[purse, a])] = a

    lots: Dict[str, Dict[str, Dict[str, List[Lot]]]] = {p: {} for p in PURSES}
    for (purse, account, code), h in pos.holdings.items():
        name = held[purse, account, code]
        nav = price[name]
        lots[purse].setdefault(name, {})[number[purse, account]] = [
            Lot(float(x.units * nav) / LAKH, float(x.nav / nav),
                state.month_index(x.on.year, x.on.month)) for x in h.lots]

    year = ledger.tax_year(today)
    gains = {}
    for p in PURSES:
        now = taxes.years(state, p, pos.sales, lambda code, then: kind.get(
            name_of(code, then), "debt"), year)[year]
        # The engine takes debt gains for short-term and the others for long
        gains[p] = dict(d=now.gains.slab - now.short_in,
                        e=now.gains.short_equity + now.gains.long_equity
                        - now.long_in,
                        o=now.gains.long_other)
    drawn, drawn_now, bought_now = ({p: 0.0 for p in PURSES} for _ in range(3))
    for e in entries:
        if e.emergency or e.kind == ledger.CHANGE:
            continue                    # its gain counts, but not as income
        now = (e.on.year, e.on.month) == (today.year, today.month)
        if e.kind == BUY and not e.reinvested:
            bought_now[e.purse] += float(e.value + e.stamp) / LAKH * now
            continue
        out = float(e.cash) / LAKH * (1 if e.kind == SELL else -1)
        if ledger.tax_year(e.on) == year:
            drawn[e.purse] += out
        drawn_now[e.purse] += out * now
    drawn_now = {p: max(0.0, v) for p, v in drawn_now.items()}
    return Holdings(month, lots, [f for f in others if f.name in held.values()],
                    gains, drawn, drawn_now, bought_now, metrics_month), real


def kinds_of(book: Book, state: AppState, codes: Dict[str, int],
             types: Dict[str, str]) -> Callable[[int, str], str]:
    """(scheme code, its name then) -> debt, equity or other, for tax."""
    from swp_planner.core.models import tax_category
    kind = {n: tax_category(t) for n, t in types.items() if t}
    for s in [*(AppState.from_dict(book.plan_state(p.id))
                for p in book.plans()), state]:
        kind.update((f.name, f.fund_type)
                    for c in s.allocation_chunks for f in c.funds)
    called = {code: n for n, code in codes.items()}
    return lambda code, then: kind.get(
        then, kind.get(called.get(code, then), "debt"))


def with_actuals(book: Book, state: AppState) -> AppState:
    """The option with what was entered for each tax year in place of its own
    figures for other income."""
    state = copy.copy(state)
    state.actual_income = {
        (p, taxes.plan_year(state, y)): kept.income[p]
        for y, kept in book.tax_years().items()
        for p in PURSES if taxes.plan_year(state, y) >= 1}
    state.unplanned_income = receipts.by_plan_year(state, book.receipts())
    return state


def start_from(book: Book, state: AppState, codes: Dict[str, int],
               types: Dict[str, str], metrics: Path = None,
               metrics_date: dt.date = None) -> Start:
    """`state`: the option to go on with; it is not changed. `metrics_date`:
    when the fund metrics were worked out. In a test book the plan's own
    figures are used, as its NAVs come from them."""
    if not state.allocation_chunks:
        raise LedgerError("This option has no funds yet: run Allocate Capital "
                          "for it first.")
    state = with_actuals(book, copy.deepcopy(state))
    state.huf_annual_requirements = {}
    out = Start(state, codes)
    if state.chunk_boundary_years():
        # Once, and on the whole schedule: how a change of period is spread
        # should not depend on what is being compared
        from swp_planner.core.transition_driver import plan_transitions
        out.transitions = plan_transitions(state).plan
    entries = ledger.in_force(book.entries())
    if not entries:
        return out
    known = [AppState.from_dict(book.plan_state(p.id)) for p in book.plans()]
    since = 0
    if not book.is_test and metrics is not None:
        state.import_fund_metrics(str(metrics))
        since = max(0, state.month_index(metrics_date.year, metrics_date.month)
                    if metrics_date else 0)
        since = min(since, _month_of(state, book.today))
    navs = Navs(book.conn, known[::-1] if book.is_test else [],
                book.market() if book.is_test else ())
    out.holdings, out.real = holdings_of(book, state, navs, codes, types, known,
                                         metrics, since)
    planned = sum(w.amount for w in state.windfalls
                  if w.certain and state.inflow_month(w) < out.month)
    invested = sum(float(e.value + e.stamp) / LAKH for e in entries
                   if e.kind == BUY and not e.reinvested
                   and state.month_index(e.on.year, e.on.month) < out.month)
    out.not_invested = max(0.0, planned - invested)
    return out


def project(start: Start, coming: FrozenSet[int] = frozenset(),
            cut: float = 0.0, holdings: Holdings = None) -> Replan:
    """The plan from there on. `coming`: which of start.uncertain also arrive,
    by position; `cut`: percent off the income requirement from this tax year
    on; `holdings`: instead of those at the start."""
    state = copy.copy(start.state)
    unsure = start.uncertain
    state.windfalls = [w for w in state.windfalls if w.certain or any(
        w is unsure[i] for i in coming)]
    if cut:
        state.annual_requirements = {
            y: state.get_requirement(y) * (1 - cut / 100 * (y >= start.year))
            for y in state.fy_range()}
    held = holdings or start.holdings
    options = {}
    if held is not None:
        options["holdings"] = held
    if start.transitions is not None:
        options["transition_plan"] = start.transitions
    if start.lower:
        options["returns_lower"] = start.lower
    personal, yearly, huf, _, solution = project_plan(state, **options)
    first = ledger.tax_year(state.investment_date)
    last = yearly[-1]
    now = next(y for y in yearly if y.year == start.year)
    return Replan(
        orders=[replace(o, account=start.real.get(o.account, o.account))
                for o in orders_of(personal, huf, start.codes)],
        held=worth(held) if held else 0.0,
        left=sum(getattr(last, f"corpus_{k}_{p}")
                 for k in ("debt", "equity", "other") for p in PURSES),
        short={first + y - 1: v for y, v in solution.shortfalls.items()},
        tax_now=now.tax_personal + now.tax_huf,
        not_invested=start.not_invested,
        leaving=[f.name for f in held.funds] if held else [],
        expected=expected_of(personal, huf), relaxed=solution.relaxed)


def to_redeem(orders: List[Order], day: dt.date) -> float:
    """Rs lakh still to be taken out for living in the tax year of `day`, by
    these orders: without sales whose money is invested again."""
    first, year = day.replace(day=1), ledger.tax_year(day)
    return sum(float(o.left) * {"sell": 1, "reinvest": -1}.get(o.action, 0)
               for o in orders if o.due >= first
               and ledger.tax_year(o.due) == year) / LAKH


def worth(holdings: Holdings) -> float:
    """Rs lakh today: a lot's units are at a NAV of 1."""
    return sum(x.units for funds in holdings.lots.values()
               for accounts in funds.values() for lots in accounts.values()
               for x in lots)


def plan_again(book: Book, state: AppState, codes: Dict[str, int],
               types: Dict[str, str], metrics: Path = None,
               metrics_date: dt.date = None) -> Replan:
    """The plan from what is held, with the money that is certain."""
    return project(start_from(book, state, codes, types, metrics, metrics_date))


# ── money that may come ──────────────────────────────────────────────────────

@dataclass
class Outlook:
    certain: Replan                     # none of the uncertain money comes
    everything: Replan                  # all of it does
    #: Chance that the income is met in every year, 0 to 1; None: too many
    #: rows to work it out
    chance: Optional[float]


def chance_met(chances: List[float], met: Callable[[FrozenSet[int]], bool]
               ) -> float:
    """How likely it is that what comes is enough, if each row comes, or does
    not, by itself. More money is never worse, so most cases need no plan:
    once some rows are enough, so are they with any others."""
    known: Dict[FrozenSet[int], bool] = {}
    everyone = frozenset(range(len(chances)))

    def enough(rows: FrozenSet[int]) -> bool:
        if rows not in known:
            known[rows] = (any(ok and k <= rows for k, ok in known.items())
                           or not any(not ok and rows <= k
                                      for k, ok in known.items())
                           and met(rows))
        return known[rows]

    def chance(sure: FrozenSet[int], still: FrozenSet[int]) -> float:
        if not enough(sure | still):
            return 0.0
        if not still or enough(sure):
            return 1.0
        i = min(still)
        rest = still - {i}
        return (chances[i] * chance(sure | {i}, rest)
                + (1 - chances[i]) * chance(sure, rest))
    return chance(frozenset(), everyone)


def outlook(start: Start, tick: Callable[[], None] = lambda: None) -> Outlook:
    """`tick` is called before each plan that is worked out."""
    done: Dict[FrozenSet[int], Replan] = {}

    def plan(rows: FrozenSet[int]) -> Replan:
        if rows not in done:
            tick()
            done[rows] = project(start, rows)
        return done[rows]
    unsure = start.uncertain
    every = frozenset(range(len(unsure)))
    return Outlook(plan(frozenset()), plan(every),
                   chance_met([w.confidence / 100 for w in unsure],
                              lambda rows: not plan(rows).short)
                   if len(unsure) <= MOST_UNCERTAIN else None)


# ── the yearly check ─────────────────────────────────────────────────────────

def least_cut(start: Start, tick: Callable[[], None] = lambda: None,
              expected: bool = True) -> Tuple[Replan, int]:
    """(the plan with all expected money, the smallest whole percent off the
    income from this tax year on that lasts to the end of the plan). Without
    `expected`, with the money that is certain only."""
    every = frozenset(range(len(start.uncertain)) if expected else ())
    tick()
    now = project(start, every)
    if not now.short:
        return now, 0
    low, high = 0, 100
    while high - low > 1:
        mid = (low + high) // 2
        tick()
        if project(start, every, cut=mid).short:
            low = mid
        else:
            high = mid
    return now, high
