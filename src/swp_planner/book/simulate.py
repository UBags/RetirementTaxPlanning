# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""simulate.py -- live through years in a test book, month by month.

Each month everything due is done on the 28th. Each April, and when new money
comes, the plan is made again from what is held; if wanted, the income is cut
by as much as the yearly check suggests.
"""
from __future__ import annotations

import copy
import datetime as dt
import random
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Dict, List, Tuple

from swp_planner.book import ledger
from swp_planner.book.ledger import BUY, SELL, Entry, LedgerError
from swp_planner.book.navs import Navs
from swp_planner.book.replan import least_cut, project, start_from
from swp_planner.book.store import Book, Order
from swp_planner.core.models import AppState

LAKH = 100000
NEVER, YEARLY, MONTHLY = "never", "yearly", "monthly"


@dataclass
class Rules:
    until: dt.date
    plan_again: str = YEARLY
    lower: bool = True                  # cut the income as suggested
    #: Money that is not certain: "no", "yes", or "chance", drawn with `seed`
    uncertain: str = "no"
    seed: int = 1


@dataclass
class YearSeen:
    year: int                           # in which the tax year began
    held: float = 0.0                   # Rs lakh, at its end
    planned: float = 0.0                # by the plan of the time before the run
    drawn: float = 0.0                  # out of the funds, net of tax or not
    income: float = 0.0                 # what the plan aims at, a full year
    cut: float = 0.0                    # percent, at its start
    short_from: int = 0                 # the plan's first year short, or 0


def navs_of(book: Book) -> Navs:
    """Prices as the book's plans expect them, and its market has them."""
    if not book.is_test:
        return Navs(book.conn)
    return Navs(book.conn, [AppState.from_dict(book.plan_state(p.id))
                            for p in book.plans()[::-1]], book.market())


def as_planned(book: Book, navs: Navs, orders: List[Order]
               ) -> Tuple[List[Entry], set]:
    """(entries that carry out orders on the book's date, funds without a NAV)"""
    today, new, unknown = book.today, [], set()
    held = {k: h.units for k, h in
            ledger.position(book.entries()).holdings.items()}
    for o in orders:
        got = navs.on(o.code, o.fund, today)
        if got is None:
            unknown.add(o.fund)
            continue
        common = dict(on=today, purse=o.purse, account=o.account,
                      code=o.code, fund=o.fund, nav=got[1], order_id=o.id,
                      note="as planned")
        if o.kind == BUY:
            units, stamp = ledger.purchase(o.left, got[1])
            new.append(Entry(BUY, units=units, stamp=stamp,
                             reinvested=o.action == "reinvest", **common))
            continue
        units = (o.left / got[1]).quantize(ledger.UNIT)
        # "All of it" is planned in rupees and can come out a little over
        has = held.get((o.purse, o.account, o.code), Decimal(0))
        if has < units <= has * Decimal("1.02"):
            units = has
        held[o.purse, o.account, o.code] = has - units
        if units > 0:
            new.append(Entry(SELL, units=units,
                             emergency=o.action == "emergency", **common))
    return new, unknown


def _value(book: Book, navs: Navs) -> float:
    return sum(float(h.units * navs.on(k[2], h.fund, book.today)[1])
               for k, h in ledger.position(book.entries()).holdings.items()
               ) / LAKH


def run(book: Book, state: AppState, option: int, codes: Dict[str, int],
        types: Dict[str, str], rules: Rules,
        tick: Callable[[str], None] = lambda text: None) -> List[YearSeen]:
    """Goes on from the book's date. `state` is not changed; what became of it
    is in the plans that are kept. `tick` gets the month before each."""
    if not book.is_test:
        raise LedgerError("Only a test book can be run ahead.")
    plans = book.plans()
    if not plans:
        raise LedgerError("Follow a plan first.")
    state = copy.deepcopy(state)
    before = {**book.expected(plans[-1].id), **book.expected(plans[0].id)}
    luck = random.Random(rules.seed)
    comes = [rules.uncertain == "yes" or (rules.uncertain == "chance" and
                                          luck.random() * 100 < w.confidence)
             for w in state.windfalls]
    seen: Dict[int, YearSeen] = {}
    day = book.today.replace(day=28)
    if day <= book.today:
        day = (day + dt.timedelta(5)).replace(day=28)
    cut, short_from = 0.0, 0
    while day <= rules.until:
        tick(f"{day:%B %Y}")
        book.move_to(day)
        for w, yes in zip(state.windfalls, comes):
            # Nobody knows before its month
            if not w.certain and (w.year, w.month) == (day.year, day.month):
                w.confidence, w.amount = 100.0, w.amount if yes else 0.0
        started = bool(ledger.in_force(book.entries()))
        new_money = any((w.year, w.month) == (day.year, day.month)
                        and w.certain and w.amount for w in state.windfalls)
        if day.month == 4:
            cut = 0.0

        def again():
            nonlocal cut, short_from
            start = start_from(book, state, codes, types)
            new = project(start)
            if new.short and rules.lower and day.month == 4:
                new, cut = least_cut(start, lambda: tick(f"{day:%B %Y}"))
                new = project(start, cut=cut)
                state.annual_requirements = {
                    y: state.get_requirement(y)
                    * (1 - cut / 100 * (y >= start.year))
                    for y in state.fy_range()}
            if rules.lower and day.month == 4:
                book.decide(cut, cut)
            short_from = min(new.short, default=0)
            book.adopt(state.to_dict(), new.orders, option, "Run ahead",
                       from_holdings=True, expected=new.expected)
        if started and rules.plan_again != NEVER and (
                rules.plan_again == MONTHLY or day.month == 4 or new_money):
            again()
        for attempt in (0, 1):
            navs = navs_of(book)
            todo = [o for o in book.orders(day) if not o.done]
            new, unknown = as_planned(book, navs, todo)
            if unknown:
                raise LedgerError("The NAV of these funds is not known:\n\n"
                                  + "\n".join(sorted(unknown)))
            try:
                book.record(*new)
                break
            except LedgerError as exc:
                # Prices are not as planned, so the units do not suffice
                if attempt or rules.plan_again == NEVER:
                    raise LedgerError(
                        f"Stopped in {day:%B %Y}: the plan no longer fits what "
                        f"is held.\n\n{exc}") from None
                again()
        year = ledger.tax_year(day)
        y = seen.setdefault(year, YearSeen(year))
        y.cut, y.short_from = cut, short_from
        y.drawn += sum(float(e.cash) * (1 if e.kind == SELL else -1)
                       for e in new if e.kind == SELL or e.reinvested) / LAKH
        if day.month == 3 or (day + dt.timedelta(5)).replace(
                day=28) > rules.until:
            y.held = _value(book, navs)
            y.planned = before.get(f"{day:%Y-%m}", 0.0)
            y.income = state.get_requirement(
                year - ledger.tax_year(state.investment_date) + 1)
        day = (day + dt.timedelta(5)).replace(day=28)
    return list(seen.values())
