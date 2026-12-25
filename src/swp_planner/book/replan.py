# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""replan.py -- plan again from what is held.

The option's requirements, schedule, other income and allocations are used as
they stand. What happened before today comes from the ledger: the lots with
their dates and prices, this tax year's gains, and the money taken out in it.
Money that the schedule has before this month counts only if it was invested.
"""
from __future__ import annotations

import copy
import datetime as dt
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from swp_planner.book import ledger
from swp_planner.book.ledger import BUY, SELL, LedgerError
from swp_planner.book.navs import Navs
from swp_planner.book.store import Book, Order, orders_of
from swp_planner.core.engine import Holdings, Lot, account_name
from swp_planner.core.models import AppState, FundEntry
from swp_planner.core.net_income_plan import financial_year_of_month, project_plan
from swp_planner.core.pro_rated_utils import plan_months

LAKH = 100000
PURSES = ("personal", "huf")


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
    gains = {p: dict(d=0.0, e=0.0, o=0.0) for p in PURSES}
    for s in pos.sales:
        if ledger.tax_year(s.sold) == year:
            t = kind.get(name_of(s.key[2], s.fund), "debt")
            gains[s.key[0]][t[0]] += float(s.gain) / LAKH
    drawn, drawn_now, bought_now = ({p: 0.0 for p in PURSES} for _ in range(3))
    for e in entries:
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


def plan_again(book: Book, state: AppState, codes: Dict[str, int],
               types: Dict[str, str], metrics: Path = None,
               metrics_date: dt.date = None) -> Replan:
    """`state`: the option to go on with; it is not changed. `metrics_date`:
    when the fund metrics were worked out. In a test book the plan's own
    figures are used, as its NAVs come from them."""
    if not state.allocation_chunks:
        raise LedgerError("This option has no funds yet: run Allocate Capital "
                          "for it first.")
    state = copy.deepcopy(state)
    known = [AppState.from_dict(book.plan_state(p.id)) for p in book.plans()]
    since = 0
    if not book.is_test and metrics is not None:
        state.import_fund_metrics(str(metrics))
        since = max(0, state.month_index(metrics_date.year, metrics_date.month)
                    if metrics_date else 0)
        since = min(since, _month_of(state, book.today))
    navs = Navs(book.conn, known[::-1] if book.is_test else [])
    holdings, real = holdings_of(book, state, navs, codes, types, known,
                                 metrics, since)
    state.huf_annual_requirements = {}
    personal, yearly, huf, _, solution = project_plan(state, holdings=holdings)

    orders = [replace(o, account=real.get(o.account, o.account))
              for o in orders_of(personal, huf, codes)]
    fy = financial_year_of_month(state, holdings.month)
    first = ledger.tax_year(state.investment_date)
    last, now = yearly[-1], next(y for y in yearly if y.year == fy)
    planned = sum(w.amount for w in state.windfalls
                  if state.inflow_month(w) < holdings.month)
    invested = sum(float(e.value + e.stamp) / LAKH
                   for e in ledger.in_force(book.entries())
                   if e.kind == BUY and not e.reinvested
                   and state.month_index(e.on.year, e.on.month) < holdings.month)
    return Replan(
        orders=orders,
        held=sum(x.units for funds in holdings.lots.values()
                 for accounts in funds.values() for lots in accounts.values()
                 for x in lots),
        left=sum(getattr(last, f"corpus_{k}_{p}")
                 for k in ("debt", "equity", "other") for p in PURSES),
        short={first + y - 1: v for y, v in solution.shortfalls.items()},
        tax_now=now.tax_personal + now.tax_huf,
        not_invested=max(0.0, planned - invested),
        leaving=[f.name for f in holdings.funds])
