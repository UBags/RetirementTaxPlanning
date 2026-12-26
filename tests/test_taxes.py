# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""The tax of a year from its sales, with figures worked out by hand."""
import dataclasses
import datetime as dt
from decimal import Decimal as D

import pytest

from swp_planner.book import taxes
from swp_planner.book.ledger import BUY, SELL, Entry, position
from swp_planner.book.taxes import Gains
from swp_planner.core import tax_rules
from swp_planner.core.engine import Engine
from swp_planner.core.models import (
    AppState,
    Loss,
    OtherIncome,
    Taxpayer,
    default_state,
)

CESS = 1.04


@pytest.fixture
def state():
    s = default_state()
    s.investment_date = dt.date(2027, 1, 1)
    s.schedule_only = True
    s.personal_income = OtherIncome()
    s.huf_income = OtherIncome()
    s.taxpayer = Taxpayer()
    return s


def d(text):
    return dt.date.fromisoformat(text)


@pytest.mark.parametrize("kind,fund,bought,sold,expected", [
    ("debt", "A", "2023-04-01", "2035-01-01", "slab"),
    ("debt", "A", "2023-03-31", "2026-04-01", "long_other"),
    ("debt", "A", "2023-03-31", "2025-03-31", "slab"),      # 24 months, not more
    ("equity", "A", "2027-01-31", "2028-01-31", "short_equity"),
    ("equity", "A", "2027-01-31", "2028-02-01", "long_equity"),
    ("equity", "A", "2028-02-29", "2029-03-01", "long_equity"),
    ("other", "Gold ETF", "2027-01-01", "2028-01-02", "long_other"),
    ("other", "Gold ETF Fund of Fund", "2027-01-01", "2028-01-02", "slab"),
    ("other", "Gold ETF Fund of Fund", "2027-01-01", "2029-01-02", "long_other"),
])
def test_what_a_sale_is_taxed_as(kind, fund, bought, sold, expected):
    assert taxes.head(kind, fund, d(bought), d(sold)) == expected


@pytest.mark.parametrize("purse,income,gains,expected", [
    ("personal", 5, Gains(slab=7), 0),                      # 12 L: the rebate
    # 12.1 L: 61,500 at the slab, but not more than what is over 12 L
    ("personal", 5, Gains(slab=7.1), .1),
    # 16 L: 20,000 + 40,000 + 60,000
    ("personal", 16, Gains(), 1.2),
    # 1.25 L free, and the rest covered by the nil slab
    ("personal", 0, Gains(long_equity=5), 0),
    ("personal", 0, Gains(long_equity=6.25), .125),
    ("personal", 4, Gains(short_equity=1), .2),
    ("personal", 4, Gains(long_other=1), .125),
    # 11 L alone would have the rebate, 11 + 3 L has not: 50,000, and
    # 1.75 L at 12.5%
    ("personal", 11, Gains(long_equity=3), .5 + .21875),
    ("huf", 5, Gains(), .05),                               # no rebate
    ("huf", 1, Gains(long_other=4), .125),
])
def test_the_tax(state, purse, income, gains, expected):
    assert taxes.tax_of(state, purse, 2027, income, gains) == pytest.approx(
        expected * CESS)


def test_a_non_resident_has_no_rebate_and_no_nil_slab_for_other_gains(state):
    state.taxpayer.resident = False
    assert taxes.tax_of(state, "personal", 2027, 8, Gains()) == pytest.approx(
        .2 * CESS)
    assert taxes.tax_of(state, "personal", 2027, 0, Gains(short_equity=1)
                        ) == pytest.approx(.2 * CESS)
    assert state.get_debt_tax_chunk(1, "individual").exempt_limit == 4
    assert state.individual_debt_chunks[0].exempt_limit == 12


def test_losses_go_where_the_law_allows(state):
    def off(g, short=0.0, long=0.0, income=20.0):
        return tax_rules.set_off(g, short, long, lambda x: taxes.tax_of(
            state, "personal", 2027, income, x))
    # A long-term loss stays off short-term gains
    assert off(Gains(slab=5, long_other=-2)) == (Gains(slab=5), 0, 2)
    # Off gold at 12.5% before equity, where some is free
    assert off(Gains(long_equity=3, long_other=2), long=2) == (
        Gains(long_equity=3), 0, 0)
    # A short-term loss where the rate is highest: 25% at this slab
    assert off(Gains(slab=3, short_equity=3, long_other=3), short=3) == (
        Gains(short_equity=3, long_other=3), 0, 0)
    # and at a slab of 0 off equity
    assert off(Gains(slab=3, short_equity=3), short=3, income=5)[0] == Gains(slab=3)
    assert off(Gains(slab=-4, long_other=1)) == (Gains(), 3, 0)


def trades(*rows):
    """(date, kind, units, nav) of one fund."""
    return position([Entry(kind, d(on), "personal", "A", 1, "F", D(units), D(nav),
                           id=i) for i, (on, kind, units, nav) in enumerate(
                               rows, 1)]).sales


def test_a_loss_is_carried_and_then_used(state):
    sales = trades(("2027-01-05", BUY, "50000", "100"),
                   ("2027-05-05", SELL, "10000", "70"),     # a loss of 3 L
                   ("2028-05-05", SELL, "10000", "110"),    # a gain of 1 L
                   ("2029-05-05", SELL, "10000", "140"))    # 4 L
    got = taxes.years(state, "personal", sales, lambda *_: "debt", 2029)
    assert got[2027].losses == [(2027, 3, 0)]
    assert got[2028].short_in == 3 and got[2028].taxable.slab == 0
    assert got[2028].losses == [(2027, 2, 0)]
    assert got[2029].taxable.slab == pytest.approx(2) and not got[2029].losses


def test_a_loss_lapses_after_eight_years(state):
    state.taxpayer.losses = [Loss("personal", 2020, 1, 0),
                             Loss("personal", 2024, 2, 5), Loss("huf", 2024, 9)]
    got = taxes.years(state, "personal", [], lambda *_: "debt", 2033)
    assert got[2028].short_in == 3 and got[2029].short_in == 2
    assert got[2032].long_in == 5 and got[2033].long_in == 0
    assert got[2028].losses == [(2020, 1, 0), (2024, 2, 5)]


def test_the_room_left(state):
    now = taxes.years(state, "personal", [], lambda *_: "debt", 2027)[2027]
    equity, debt = taxes.room(state, "personal", now)
    assert debt == pytest.approx(12, abs=1e-3)
    assert equity == pytest.approx(5.25, abs=1e-3)      # 1.25 and the nil slab


@pytest.mark.parametrize("purse", ["personal", "huf"])
@pytest.mark.parametrize("resident", [True, False])
@pytest.mark.parametrize("income", [0, 3, 8, 11.5, 12.2, 12.6, 14, 30])
@pytest.mark.parametrize("lost", [0, 0.5])
@pytest.mark.parametrize("gains", [
    Gains(), Gains(slab=2), Gains(slab=2, long_equity=1), Gains(long_equity=4),
    Gains(short_equity=1), Gains(long_other=3), Gains(slab=-3, long_other=1),
    Gains(slab=1, short_equity=1, long_equity=2, long_other=5),
    Gains(slab=1, long_equity=-2)])
def test_the_room_costs_nothing_and_more_does(state, purse, resident, income,
                                              gains, lost):
    state.taxpayer.resident = resident
    owed = [(2026, lost, lost / 2)]

    def tax(g):
        return tax_rules.settle(state, purse, 2027, income, g, owed).tax
    left = tax_rules.room(state, purse, tax_rules.plan_year(state, 2027),
                          income, gains, owed)
    for kind, room in (("long_equity", left.equity), ("slab", left.slab)):
        def more(x, kind=kind):
            return tax(dataclasses.replace(
                gains, **{kind: getattr(gains, kind) + x}))
        assert more(room) == pytest.approx(tax(gains), abs=1e-9)
        # With losses there can be more, by using them on something else
        if not lost and min(gains.slab, gains.long_equity) >= 0:
            assert more(room + .01) > tax(gains) + 1e-6
    assert left.exempt <= left.equity + 1e-9


def test_the_tax_of_the_plan_is_that_of_its_trades(monkeypatch):
    """One calculation: every trade of a plan put through the ledger, day by
    day, gives the tax the plan has, in every year."""
    from test_investment_schedule import scheduled

    from swp_planner.book import ledger
    from swp_planner.book.navs import Navs
    from swp_planner.book.store import orders_of
    from swp_planner.config.configuration import config
    from swp_planner.core.net_income_plan import project_plan
    monkeypatch.setitem(config._data, "yearly_harvest", True)
    monkeypatch.setattr(Navs, "published", lambda *a: None)
    s = scheduled()
    s.annual_requirements = {1: 40.0}
    s.personal_income = dataclasses.replace(s.personal_income, salary=20.0)
    s.taxpayer.losses = [Loss("personal", 2020, 1, 1)]
    p, yearly, h, *_ = project_plan(s)
    kind = {f.name: f.fund_type for y in s.fy_range()
            for f in s.get_funds_for_year(y)}
    codes = {n: i for i, n in enumerate(sorted(kind), 1)}
    navs, done, held = Navs(None, [s]), [], {}
    for o in orders_of(p, h, codes):
        day = max(o.due.replace(day=28), s.investment_date)
        nav = navs.on(o.code, o.fund, day)[1]
        units, stamp = ledger.purchase(o.amount, nav)
        k = o.purse, o.account, o.code
        if o.kind == SELL:
            units, stamp = min(held.get(k, D(0)),
                               (o.amount / nav).quantize(ledger.UNIT)), D(0)
        held[k] = held.get(k, D(0)) + (units if o.kind == BUY else -units)
        if units > 0:
            done.append(Entry(o.kind, day, o.purse, o.account, o.code, o.fund,
                              units, nav, stamp, id=len(done) + 1))
    sales = position(done).sales
    first = ledger.tax_year(s.investment_date)
    for purse in ("personal", "huf"):
        real = taxes.years(s, purse, sales, lambda c, n: kind[n], first + 29)
        assert sum(x.tax for x in real.values()) > (purse == "personal")
        for y in yearly:
            if first + y.year - 1 not in real:
                assert getattr(y, f"tax_{purse}") == 0  # nothing held yet
                continue
            _, before = tax_rules.assessable_income(s, purse, y.year)
            assert getattr(y, f"tax_{purse}") == pytest.approx(
                real[first + y.year - 1].tax
                - tax_rules.tax_of(s, purse, y.year, before), abs=.05), y.year


def test_income_from_before_the_plan_counts_for_the_rate():
    from test_investment_schedule import scheduled
    s = scheduled()                                 # from 23 December 2026
    s.personal_income = dataclasses.replace(
        s.personal_income, salary=0.0, pension=0.0, rental=0.0,
        taxable_interest=24.0)
    whole, before = tax_rules.assessable_income(s, "personal", 1)
    assert (whole, before) == (pytest.approx(24), pytest.approx(16))
    y = Engine(s).run()[1][0]
    assert y.tax_personal == pytest.approx(
        tax_rules.tax_of(s, "personal", 1, 24 + y.income["personal"]["debt"])
        - tax_rules.tax_of(s, "personal", 1, 16), abs=.01)


@pytest.mark.parametrize("today,due,share", [
    ("2027-04-10", "2027-06-15", .15), ("2027-06-16", "2027-09-15", .45),
    ("2027-12-15", "2027-12-15", .75), ("2028-01-02", "2028-03-15", 1),
    ("2028-03-20", "2028-03-31", 1)])
def test_advance_tax(state, today, due, share):
    a = taxes.advance_tax(state, "personal", 2027, 3.0, 1.0, 0.1, d(today))
    assert (a.due, a.share) == (d(due), share)
    assert a.amount == pytest.approx(2 * share - .1)


def test_who_pays_no_advance_tax(state):
    def ask(purse="personal", tax=3.0):
        return taxes.advance_tax(state, purse, 2027, tax, 0, 0, d("2027-05-01"))
    assert "less than" in ask(tax=.09).exempt and not ask().exempt
    state.taxpayer.born = dt.date(1968, 3, 31)              # 60 on its last day
    assert "60 or over" in ask().exempt and not ask("huf").exempt
    state.taxpayer.born = dt.date(1968, 4, 1)
    assert not ask().exempt
    state.taxpayer = Taxpayer(dt.date(1950, 1, 1), business=True)
    assert not ask().exempt
    state.taxpayer = Taxpayer(dt.date(1950, 1, 1), resident=False)
    assert not ask().exempt


# ── in the engine ────────────────────────────────────────────────────────────

def test_losses_brought_in_lower_the_plans_tax():
    from tests.test_independent_audit import plan
    s = plan()
    s.personal_income = dataclasses.replace(s.personal_income, salary=60.0)
    usual = Engine(s).run()[1]
    s.taxpayer.losses = [Loss("personal", 2025, short=1.0)]
    less = Engine(s).run()[1]
    saved = sum(y.tax_personal for y in usual) - sum(y.tax_personal for y in less)
    # At the top slab, but for a little that meets equity gains first
    assert .29 * CESS < saved <= .3 * CESS + 1e-9


def test_the_details_are_kept(state):
    state.taxpayer = Taxpayer(dt.date(1965, 5, 6), False, True,
                              [Loss("huf", 2024, 1, 2)])
    assert AppState.from_dict(state.to_dict()).taxpayer == state.taxpayer
    old = state.to_dict()
    del old["taxpayer"]
    assert AppState.from_dict(old).taxpayer == Taxpayer()


def test_income_as_received_takes_the_place_of_the_plans(state):
    state.personal_income = OtherIncome(salary=12.0)
    assert state.other_income("personal", 1).taxable == 3       # Jan to March
    assert state.planned_income("personal", 1).salary == 12
    state.actual_income = {("personal", 1): OtherIncome(pension=24.0)}
    got = state.other_income("personal", 1)
    assert got.taxable == 6 and got.assessable == 23.25         # the whole year
    assert state.other_income("personal", 2).taxable == 12
    assert "actual_income" not in state.to_dict()
