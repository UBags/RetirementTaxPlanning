# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Planning again from what is held."""
import copy
import datetime as dt
from dataclasses import replace
from decimal import Decimal as D
from functools import lru_cache

import pytest

from swp_planner.book import ledger
from swp_planner.book.emergency import ways
from swp_planner.book.ledger import BUY, SELL, Entry, LedgerError
from swp_planner.book.navs import Navs
from swp_planner.book.replan import (
    chance_met,
    least_cut,
    outlook,
    plan_again,
    project,
    start_from,
)
from swp_planner.book.store import Plan, orders_of
from swp_planner.core.models import (
    AllocationChunk,
    AppState,
    FundEntry,
    WindfallEntry,
    default_state,
)
from swp_planner.core.net_income_plan import project_plan

CODES = {"Calm": 1, "Steady": 2, "Shares": 3, "Other": 4}


def fund(name, kind, share, ret):
    f = FundEntry(name, kind, share)
    f.avg_cagr_3, f.nav = ret, 20.0
    return f


def option():
    s = default_state()
    s.investment_date = dt.date(2027, 1, 1)
    s.schedule_only = True
    first = [fund("Calm", "debt", 50, 6.5), fund("Steady", "debt", 40, 7.0),
             fund("Shares", "equity", 10, 9.0)]
    s.allocation_chunks = [AllocationChunk(1, 10, first), AllocationChunk(
        11, 30, [fund("Calm", "debt", 80, 6.5), fund("Steady", "debt", 20, 7.0)])]
    s.funds = copy.deepcopy(first)
    s.windfalls = [WindfallEntry(2027, 300.0, "personal", 1),
                   WindfallEntry(2028, 200.0, "personal", 6),
                   WindfallEntry(2028, 100.0, "huf", 8)]
    s.annual_requirements = dict.fromkeys(range(1, 31), 24.0)
    s.huf_withdrawal_chunks = []
    return s


class Book:
    """A test book that is kept in memory."""
    conn, is_test = None, True

    def __init__(self, state, rows, huf):
        self.state, self.done, self.today = state.to_dict(), [], None
        self.todo = orders_of(rows, huf, CODES)
        self.navs = Navs(None, [state])

    def plans(self):
        return [Plan(1, dt.date(2027, 1, 1), 1, "", None)]

    def plan_state(self, _):
        return self.state

    def tax_years(self):
        return {}

    def market(self):
        return []

    def receipts(self):
        return []

    def entries(self):
        return self.done

    def price(self, name, day):
        return self.navs.on(CODES[name], name, day)[1]

    def carry_out(self, upto, last=lambda o: True):
        """The orders of each month on its 28th; in the last, those `last`
        picks. The plan takes its opening money to be there on the first day,
        and to grow in that month."""
        self.today = upto
        for o in self.todo:
            opening = o.due == dt.date(2027, 1, 1) and o.kind == BUY
            day = o.due if opening else o.due.replace(day=28)
            if day > upto or (day.month == upto.month and day.year == upto.year
                              and not last(o)):
                continue
            nav = self.price(o.fund, day)
            units, stamp = ledger.purchase(o.amount, nav)
            if o.kind == SELL:
                stamp = D(0)
                h = ledger.position(self.done).holdings[
                    o.purse, o.account, o.code]
                units = min(h.units, (o.amount / nav).quantize(ledger.UNIT))
            self.add(o.kind, day, o.fund, units, o.purse, o.account, stamp=stamp,
                     reinvested=o.action == "reinvest")
        return self

    def add(self, kind, day, name, units, purse="personal", account="B1-FA",
            **more):
        self.done.append(Entry(kind, day, purse, account, CODES[name], name,
                               D(units), self.price(name, day),
                               id=len(self.done) + 1, **more))


@lru_cache(maxsize=2)
def planned(harvest=True):
    """Step 1: the whole schedule known. Once for each setting."""
    s = option()
    rows, yearly, huf, _, solution = project_plan(s)
    assert not solution.shortfalls
    last = yearly[-1]
    return rows, huf, sum(getattr(last, f"corpus_{k}_{p}") for k in
                          ("debt", "equity", "other") for p in ("personal", "huf"))


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    from swp_planner.config.configuration import config
    monkeypatch.setitem(config._data, "yearly_harvest", True)
    monkeypatch.setattr(Navs, "published", lambda *a: None)


@pytest.fixture
def book():
    rows, huf, _ = planned()
    return Book(option(), rows, huf)


def again(book, state=None):
    return plan_again(book, state or option(), CODES,
                      {n: "Debt Scheme - Any" for n in CODES})


# In its first month, a March, an April, a month of new money, late on
@pytest.mark.parametrize("day", [(2027, 1), (2027, 3), (2028, 4), (2028, 6),
                                 (2036, 11), (2050, 3)])
@pytest.mark.parametrize("done", [False, True])
def test_a_plan_that_was_followed_does_not_change(book, day, done):
    if day == (2027, 1) and not done:
        pytest.skip("nothing is held yet")
    book.carry_out(dt.date(*day, 28), lambda o: done)
    r = again(book)
    assert not r.short and not r.leaving and r.not_invested < .01
    assert r.left == pytest.approx(planned()[2], rel=.003)
    # Nothing is asked for again, and nothing is forgotten
    now = dt.date(*day, 1)
    total = lambda orders: sum(float(o.amount) for o in orders  # noqa: E731
                               if o.due == now and o.action != "reinvest")
    assert total(r.orders) == pytest.approx(
        0 if done else total(book.todo), rel=.01, abs=3000)
    assert min(o.due for o in r.orders) >= now
    if done:                        # no orders for the odd paise left over
        assert not any(o.due == now and o.action == "buy" for o in r.orders)


@pytest.mark.parametrize("day", [(2028, 6), (2036, 4), (2036, 11)])
def test_without_the_yearly_harvest(monkeypatch, day):
    """What a tax year moves at its start is not moved again within it."""
    from swp_planner.config.configuration import config
    monkeypatch.setitem(config._data, "yearly_harvest", False)
    rows, huf, left = planned(False)
    b = Book(option(), rows, huf).carry_out(dt.date(*day, 28))
    r = again(b)
    assert r.left == pytest.approx(left, rel=.003) and not r.short
    assert sum(o.amount for o in r.orders
               if o.due == dt.date(*day, 1)) < 1000


def test_half_of_a_purchase_leaves_the_other_half(book):
    seen = []
    book.carry_out(dt.date(2028, 6, 28), lambda o: o.kind == SELL
                   or not (seen.append(o) or len(seen) > 1))
    bought = float(seen[0].amount)
    left = sum(float(o.amount) for o in again(book).orders
               if o.due == dt.date(2028, 6, 1) and o.action == "buy")
    assert bought + left == pytest.approx(200e5, rel=1e-4)


def test_what_is_dearer_or_cheaper_than_planned_shows(book, monkeypatch):
    book.carry_out(dt.date(2030, 7, 28))
    usual = again(book).left
    real = Navs.on
    monkeypatch.setattr(Navs, "on", lambda self, code, name, day: (
        day, (real(self, code, name, day)[1] * (D("0.9") if day.year >= 2030
                                                and day.month == 7 else 1))))
    fallen = again(book)
    assert fallen.held == pytest.approx(.9 * sum(
        float(h.units * book.price(h.fund, dt.date(2030, 6, 28)))
        for h in ledger.position(book.done).holdings.values()) / 1e5, rel=.01)
    assert fallen.left < usual - 50


def test_missed_withdrawals_are_made_up_within_the_year(book):
    book.carry_out(dt.date(2029, 8, 28))
    book.done = [e for e in book.done if not (
        e.kind == SELL and dt.date(2029, 6, 1) <= e.on)]    # three months
    month = lambda r, m: sum(float(o.amount) for o in r.orders  # noqa: E731
                             if o.due == dt.date(2029, m, 1) and o.kind == SELL)
    r = again(book)
    assert month(r, 8) == pytest.approx(
        (24 - 2 * 2) / 8 * 1e5, rel=.01)        # April and May were drawn
    assert not r.short


def test_money_that_was_not_invested_is_not_counted(book):
    book.carry_out(dt.date(2028, 10, 28))
    book.done = [e for e in book.done if e.purse != "huf"]
    r = again(book)
    assert r.not_invested == pytest.approx(100, abs=.1)
    assert not any(o.action == "buy" for o in r.orders)
    assert r.left < planned()[2] - 100


def test_a_fund_outside_the_mix_is_sold_over_time(book):
    book.carry_out(dt.date(2028, 2, 28))
    s = option()
    s.allocation_chunks[0].funds.append(fund("Other", "debt", 1, 5.0))
    book.state = s.to_dict()                    # an earlier plan knew it
    book.navs = Navs(None, [s])
    book.add(BUY, dt.date(2028, 2, 10), "Other", 50000)
    r = again(book)
    assert r.leaving == ["Other"]
    sold = [o for o in r.orders if o.fund == "Other"]
    assert sold and all(o.kind == SELL for o in sold)
    book.state = option().to_dict()
    with pytest.raises(LedgerError, match="Other"):     # nothing knows it now
        plan_again(book, option(), CODES, {})


def test_an_account_of_another_name_keeps_it(book):
    book.carry_out(dt.date(2027, 9, 28))
    book.done = [replace(e, account="My Broker") for e in book.done]
    r = again(book)
    sells = {o.account for o in r.orders if o.kind == SELL
             and o.purse == "personal" and o.due < dt.date(2028, 6, 1)}
    assert sells == {"My Broker"}
    assert r.left == pytest.approx(planned()[2], rel=.003)


def test_gains_already_made_this_year_use_up_the_tax_free_room(book):
    book.carry_out(dt.date(2032, 2, 28), lambda o: False)
    calm = again(book)
    h = next(h for k, h in ledger.position(book.done).holdings.items()
             if h.fund == "Calm")
    units = h.units * D("0.9")
    book.add(SELL, dt.date(2032, 2, 5), "Calm", units.quantize(ledger.UNIT))
    book.add(BUY, dt.date(2032, 2, 5), "Calm", units.quantize(ledger.UNIT),
             reinvested=True)
    assert again(book).tax_now > calm.tax_now + 1


def test_a_date_outside_the_plan(book):
    book.carry_out(dt.date(2027, 1, 28))
    book.today = dt.date(2026, 5, 1)
    with pytest.raises(LedgerError, match="outside the plan"):
        again(book)


def test_the_option_is_not_changed(book):
    book.carry_out(dt.date(2028, 2, 28))
    s = option()
    before = s.to_dict()
    again(book, s)
    assert s.to_dict() == before
    assert AppState.from_dict(before).to_dict() == before


# ── money that may come ──────────────────────────────────────────────────────

def begin(book, state=None):
    return start_from(book, state or option(), CODES,
                      {n: "Debt Scheme - Any" for n in CODES})


def unsure(*rows):
    """The option, with these rows of the schedule not certain."""
    s = option()
    for i, percent in rows:
        s.windfalls[i].confidence = percent
    return s


def test_money_that_is_not_certain_is_not_planned_with(book):
    book.carry_out(dt.date(2027, 9, 28))
    s = unsure((1, 60.0), (2, 90.0))
    r = again(book, s)
    assert not any(o.action == "buy" for o in r.orders)
    assert r.short                              # 24 L a year out of 300 L
    seen = []
    out = outlook(begin(book, s), lambda: seen.append(1))
    assert out.certain.short == r.short and not out.everything.short
    assert out.everything.left == pytest.approx(planned()[2], rel=.003)
    assert out.chance == pytest.approx(1 - .4 * .1)     # either one is enough
    assert len(seen) == 4
    expected = out.everything.expected
    assert expected[max(expected)] == pytest.approx(out.everything.left, abs=.01)


def test_before_anything_is_held_it_starts_at_the_beginning(book):
    book.done = []
    whole = project(begin(book))
    assert whole.left == pytest.approx(planned()[2], rel=1e-6)
    assert whole.orders == book.todo
    part = project(begin(book, unsure((1, 50.0), (2, 50.0))))
    assert sum(o.amount for o in part.orders if o.action == "buy"
               ) == pytest.approx(300e5, abs=1)


@pytest.mark.parametrize("need,chances,expected", [
    (0, [.5, .5], 1), (3, [.5, .5], 0), (1, [.5, .5], .75), (2, [.5, .5], .25),
    (2, [.9, .8, .5], .9 * .8 + .9 * .5 + .8 * .5 - 2 * .9 * .8 * .5)])
def test_the_chance_of_enough(need, chances, expected):
    tried = []
    got = chance_met(chances, lambda r: tried.append(r) or len(r) >= need)
    assert got == pytest.approx(expected)
    assert len(tried) == len(set(tried)) <= 2 ** len(chances)


# ── the yearly check ─────────────────────────────────────────────────────────

def test_the_least_cut_that_lasts(book):
    book.carry_out(dt.date(2030, 7, 28))
    now, cut = least_cut(begin(book))
    assert cut == 0 and not now.short
    s = option()
    s.annual_requirements = dict.fromkeys(range(1, 31), 60.0)
    start = begin(book, s)
    now, cut = least_cut(start)
    assert now.short and 0 < cut < 100
    assert not project(start, cut=cut).short
    assert project(start, cut=cut - 1).short


# ── emergencies ──────────────────────────────────────────────────────────────

def test_ways_to_raise_cash(book):
    book.carry_out(dt.date(2032, 2, 28))
    start = begin(book)
    least, keep = ways(start, "personal", 50.0, book.today)
    before = project(start)
    for w in (least, keep):
        assert sum(o.amount for o in w.orders) == pytest.approx(50e5, abs=5)
        assert {(o.action, o.kind, o.purse) for o in w.orders} == {
            ("emergency", SELL, "personal")}
        assert min(o.amount for o in w.orders) >= 1000
        after = project(start, holdings=w.after)
        assert after.held == pytest.approx(before.held - 50, abs=1e-6)
        assert after.left < before.left - 50
    assert least.gain <= keep.gain + 1e-6 and least.tax <= keep.tax + 1e-6
    # The funds are nearer to their shares than after the other way
    share = {"Calm": .5, "Steady": .4, "Shares": .1}

    def off(w):
        value = {n: sum(x.units for a in accounts.values() for x in a)
                 for n, accounts in w.after.lots["personal"].items()}
        total = sum(value.values())
        return sum(abs(v / total - share[n]) for n, v in value.items())
    assert off(keep) <= off(least) + 1e-9
    # What the start holds is untouched, so both can be shown
    assert project(start).left == before.left
    with pytest.raises(LedgerError, match="less than that"):
        ways(start, "huf", 5000.0, book.today)


def test_a_fund_that_is_sold_out_can_be_bought_again(book):
    """June 2028 brings more money, after all of the first was needed."""
    book.carry_out(dt.date(2028, 4, 28))
    start = begin(book)
    held = sum(x.units for f in start.holdings.lots["personal"].values()
               for lots in f.values() for x in lots)
    for w in ways(start, "personal", held, book.today):
        assert not w.after.lots["personal"]
        assert any(o.action == "buy" for o in project(
            start, holdings=w.after).orders)


def test_new_units_are_pointed_out(book):
    book.carry_out(dt.date(2027, 6, 28))
    for w in ways(begin(book), "personal", 10.0, book.today):
        assert w.young == pytest.approx(10.0)


def test_an_emergency_is_not_part_of_the_years_income(book):
    """The planned withdrawals go on; as an ordinary sale it would have been
    taken as months of income drawn already."""
    book.carry_out(dt.date(2032, 7, 28), lambda o: False)
    usual = again(book)
    units = (D("2000000") / book.price("Calm", dt.date(2032, 7, 5))
             ).quantize(ledger.UNIT)

    def drawn(r):
        return sum(o.amount for o in r.orders if o.kind == SELL
                   and o.due < dt.date(2033, 4, 1)) - sum(
            o.amount for o in r.orders if o.action == "reinvest"
            and o.due < dt.date(2033, 4, 1))
    book.add(SELL, dt.date(2032, 7, 5), "Calm", units, emergency=True)
    r = again(book)
    assert float(drawn(r)) == pytest.approx(float(drawn(usual)), rel=.03)
    book.done[-1] = replace(book.done[-1], emergency=False)
    assert drawn(again(book)) < drawn(usual) * D("0.5")
