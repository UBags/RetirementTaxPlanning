# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""A test book's market, running it ahead, and the stress test."""
import datetime as dt
import math
from decimal import Decimal as D

import pytest

from swp_planner.book import market, simulate, stress
from swp_planner.book.ledger import LedgerError
from swp_planner.book.market import Event, factor
from swp_planner.book.navs import Navs
from swp_planner.book.replan import project, start_from
from swp_planner.book.simulate import Rules
from swp_planner.book.store import new_test_book, orders_of
from tests import test_book_store, test_replan
from tests.test_replan import CODES, option, planned

conn = test_book_store.conn                             # skips without a database
no_database = test_replan.no_database
TYPES = {n: "Debt Scheme - Any" for n in CODES}


def d(text):
    return dt.date.fromisoformat(text)


# ── what an event does ───────────────────────────────────────────────────────

@pytest.mark.parametrize("day,kind,expected", [
    ("2028-01-01", "equity", 1), ("2028-07-01", "equity", .6),
    ("2028-07-01", "debt", .95), ("2028-04-01", "equity", .6 ** .5),
    ("2029-07-01", "equity", .6 ** .5), ("2031-01-01", "other", 1)])
def test_a_fall_and_its_way_back(day, kind, expected):
    e = Event(market.FALL, "2028-01-01", 40, 5, 6, 24)
    assert factor([e], d(day), "F", kind, 0) == pytest.approx(expected, abs=.004)


def test_a_fall_that_is_never_made_up_and_lower_returns():
    e = Event(market.FALL, "2028-01-01", 40, 5, 6, 0)
    assert factor([e], d("2040-01-01"), "F", "equity", 0) == pytest.approx(.6)
    e = Event(market.LOWER, "2028-01-01", 2, 1, 120)
    assert factor([e], d("2038-01-01"), "F", "equity", 0) == pytest.approx(
        math.exp(-.2), rel=.001)
    assert factor([e], d("2050-01-01"), "F", "debt", 0) == pytest.approx(
        math.exp(-.1), rel=.001)
    assert factor([e, e], d("2050-01-01"), "F", "debt", 0) == pytest.approx(
        math.exp(-.2), rel=.001)


def test_ups_and_downs():
    def path(name, seed=3, std=15.0):
        e = Event(market.RANDOM, "2028-01-01", seed=seed)
        return [math.log(factor([e], d("2028-01-01") + dt.timedelta(30.4375 * m),
                                name, "equity", std)) for m in range(481)]
    a, b = path("A"), path("B")
    assert a == path("A") and a != path("A", 4)
    steps = [y - x for x, y in zip(a, a[1:])]
    std = (sum((s - sum(steps) / 480) ** 2 for s in steps) / 480 * 12) ** .5
    assert std == pytest.approx(.15, rel=.12)
    other = [y - x for x, y in zip(b, b[1:])]
    same = sum((s > 0) == (o > 0) for s, o in zip(steps, other)) / 480
    assert .75 < same < 1                               # much, not all, together
    assert path("A", std=0) == [0] * 481


def test_prices_have_it_and_the_plan_does_not():
    s = option()
    e = Event(market.FALL, "2028-01-01", 50, 0, 1, 0)
    usual, now = Navs(None, [s]), Navs(None, [s], [e])
    for day, share in ((d("2027-12-28"), 1), (d("2028-12-28"), .5)):
        assert float(now.on(3, "Shares", day)[1]) == pytest.approx(
            share * float(usual.on(3, "Shares", day)[1]), rel=1e-4)
        assert now.on(1, "Calm", day) == usual.on(1, "Calm", day)


# ── running ahead ────────────────────────────────────────────────────────────

@pytest.fixture
def book(conn):
    rows, huf, _ = planned()
    s = option()
    b = new_test_book(conn, "U", "Ahead", s.investment_date)
    from swp_planner.book.store import expected_of
    b.adopt(s.to_dict(), orders_of(rows, huf, CODES), 1,
            expected=expected_of(rows, huf))
    return b


def test_as_the_plan_expects_nothing_changes(book):
    seen = simulate.run(book, option(), 1, CODES, TYPES, Rules(d("2030-03-31")))
    assert [y.year for y in seen] == [2026, 2027, 2028, 2029]
    for y in seen:
        # The plan has its first money there a month earlier, on day one
        assert y.held == pytest.approx(y.planned, rel=.01)
        assert not y.cut and not y.short_from
    assert seen[-1].drawn == pytest.approx(24, rel=.05)
    assert book.today == d("2030-03-28") and len(book.plans()) == 6
    assert not [o for o in book.orders(book.today) if not o.done]
    with pytest.raises(LedgerError, match="Only a test book"):
        real = type(book)(book.conn, book.id, "")
        simulate.run(real, option(), 1, CODES, TYPES, Rules(d("2031-03-31")))


def test_after_a_fall_the_income_is_cut_and_lasts(book):
    s = option()
    s.annual_requirements = dict.fromkeys(range(1, 31), 40.0)
    simulate.run(book, s, 1, CODES, TYPES, Rules(d("2028-12-31")))
    book.add_event(Event(market.FALL, "2028-12-28", 30, 30, 3, 0))
    seen = simulate.run(book, s, 1, CODES, TYPES, Rules(d("2030-03-31")))
    y = seen[-1]
    assert y.cut > 0 and not y.short_from
    assert y.income == pytest.approx(40 * (1 - y.cut / 100))
    assert book.decisions()[0][1] == y.cut
    assert s.get_requirement(5) == 40                   # the option is as it was
    left = simulate.run(book, s, 1, CODES, TYPES,
                        Rules(d("2030-05-31"), lower=False))
    assert left[-1].short_from and not left[-1].cut


@pytest.mark.parametrize("comes", ["yes", "no"])
def test_money_that_is_not_certain(book, comes):
    s = option()
    s.windfalls[1].confidence = 50.0                    # 200 L in June 2028
    start = start_from(book, s, CODES, TYPES)
    book.adopt(s.to_dict(), project(start).orders, 1)
    simulate.run(book, s, 1, CODES, TYPES,
                 Rules(d("2028-07-31"), uncertain=comes))
    bought = sum(e.value + e.stamp for e in book.entries()
                 if e.kind == "buy" and not e.reinvested)
    assert float(bought) / 1e5 == pytest.approx(500 if comes == "yes" else 300,
                                                abs=.01)


def test_without_planning_again_it_stops_when_nothing_is_left(book):
    book.add_event(Event(market.FALL, "2028-12-28", 90, 90, 1, 0))
    with pytest.raises(LedgerError, match="Stopped in"):
        simulate.run(book, option(), 1, CODES, TYPES,
                     Rules(d("2036-03-31"), plan_again="never"))


# ── stress test ──────────────────────────────────────────────────────────────

def test_the_stress_test():
    rows, huf, _ = planned()
    b = test_replan.Book(option(), rows, huf).carry_out(d("2030-07-28"))
    start = test_replan.begin(b)
    now, low, lower, more, all_ = stress.stress(
        start, stress.Trouble(50, 10, 2, 2))
    held = sum(h.units * b.price(h.fund, b.today) * (
        D("0.5") if h.fund == "Shares" else D("0.9"))
        for h in stress_holdings(b)) / 100000
    assert low.plan.held == pytest.approx(float(held), rel=1e-6)
    assert now.cut == 0 and now.plan.left == project(start).left
    assert all_.plan.left < min(low.plan.left, lower.plan.left, more.plan.left)
    assert max(low.plan.left, lower.plan.left, more.plan.left) < now.plan.left
    assert (all_.cut > 0) == bool(all_.plan.short)
    with pytest.raises(LedgerError, match="0 to 99"):
        stress.stress(start, stress.Trouble(100))


def stress_holdings(b):
    from swp_planner.book import ledger
    return ledger.position(b.done).holdings.values()


def test_the_windows(qtbot):
    from swp_planner.gui.simulate_dialogs import (
        MarketDialog,
        RunAheadDialog,
        StressDialog,
    )
    m = MarketDialog([Event(market.RANDOM, "2027-01-01", seed=7)],
                     d("2028-02-03"))
    r = RunAheadDialog(d("2028-02-03"), d("2030-03-31"), True)
    t = StressDialog()
    for w in (m, r, t):
        qtbot.addWidget(w)
    assert m.event_ == Event(market.FALL, "2028-02-03", 40, 5, 6, 24)
    m.w_kind.setCurrentIndex(1)
    assert m.event_ == Event(market.LOWER, "2028-02-03", 2, 1, 120)
    m.w_kind.setCurrentIndex(2)
    assert m.event_ == Event(market.RANDOM, "2028-02-03", seed=1)
    assert r.rules.until == d("2030-03-31") and r.rules.plan_again == "yearly"
    assert t.trouble == stress.Trouble()
