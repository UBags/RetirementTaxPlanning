# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""The sell-and-rebuy each March (yearly_harvest).

Buying into extra demat accounts was tried first and taken out: over 25 plans,
two to five accounts paid slightly more tax in all than one, because the money goes
into other funds and withdrawals already start from the units with least gain.
"""
import copy
import math

import pytest

from swp_planner.config.configuration import config
from swp_planner.core.engine import (
    Engine,
    FolioSet,
    buy_towards,
    free_gain_capacity,
    harvest,
)
from swp_planner.core.models import (
    AllocationChunk,
    HUFWithdrawalChunk,
    OtherIncome,
    ReturnChunk,
    WindfallEntry,
    default_state,
)
from swp_planner.core.net_income_plan import project_plan


@pytest.fixture
def switch(monkeypatch):
    config.get("cess_rate")                     # make sure it is loaded
    return lambda on: monkeypatch.setitem(config._data, "yearly_harvest", on)


def plan(chunks=1, rate=7.2, equity=()):
    """The handover's plan: 350 L, 190 L to the HUF in FY5, 35 rising to 50."""
    s = default_state()
    s.investment_date = s.investment_date.replace(year=2026, month=4, day=1)
    s.allocation_chunks = []
    edges = [1, 31] if chunks == 1 else [1, 16, 31]
    for i, (a, b) in enumerate(zip(edges, edges[1:])):
        funds = copy.deepcopy(s.funds[4 * i:4 * i + 6])
        for f in funds:
            f.fund_type, f.allocation = "debt", 350.0 / len(funds)
            f.cagr_1 = f.cagr_3 = f.cagr_5 = f.cagr_10 = rate
        if i == 0:
            for k in equity:
                funds[k].fund_type = "equity"
        s.allocation_chunks.append(AllocationChunk(a, b - 1, funds))
    s.return_chunks = [ReturnChunk(1, 30, rate / 100)]
    s.annual_requirements = {1: 35., 6: 37.5, 11: 42.5, 16: 45., 21: 47.5,
                             26: 50.}
    s.personal_income = OtherIncome(taxable_interest=5.95,
                                    tax_free_interest=9.85,
                                    taxable_interest_growth=1.7,
                                    tax_free_interest_growth=1.7)
    s.windfalls = [WindfallEntry(5, 190.0, "huf")]
    s.huf_withdrawal_chunks = [HUFWithdrawalChunk(6, 30, 10.0)]
    return s


def tax(yearly):
    return sum(y.tax_personal + y.tax_huf for y in yearly)


def run(s):
    """The solved plan, and an engine that has run it."""
    _, yearly, _, _, sol = project_plan(s)
    assert not sol.shortfalls
    e = Engine(s, gross_schedule=sol.gross,
               transition_plan=sol.transition_plan)
    e.run()
    return yearly, e


@pytest.mark.parametrize("chunks, rate, equity", [
    (1, 5.5, ()), (1, 7.2, ()), (1, 8.5, ()),
    (2, 5.5, ()), (2, 7.2, ()), (2, 8.5, ()), (2, 7.2, (0, 1)),
])
def test_it_cuts_the_tax_by_a_third_and_pays_the_same_cash(
        switch, chunks, rate, equity):
    s = plan(chunks, rate, equity)
    off, _ = run(s)
    switch(True)
    on, _ = run(s)
    assert tax(off) > 3
    assert tax(on) < .67 * tax(off)
    for a, b in zip(off, on):
        assert b.net_cash_total == pytest.approx(a.net_cash_total, abs=.03)


def test_a_purse_with_no_tax_free_room_is_no_worse_off(switch):
    s = plan(2)
    s.personal_income.taxable_interest = 25.0
    off, _ = run(s)
    switch(True)
    on, _ = run(s)
    assert tax(on) <= tax(off) + .3


def test_off_is_the_default_and_trades_nothing():
    assert "yearly_harvest" not in config._data
    yearly, e = run(plan(2))
    assert e.harvest_ledger == {"personal": {}, "huf": {}}
    assert not any(y.march_trades for y in yearly)


def test_march_sales_stay_in_the_limit_and_are_all_reinvested(switch):
    switch("yes")
    s = plan(2, equity=(0, 1))
    yearly, e = run(s)
    for purse, entity in (("personal", "individual"), ("huf", "huf")):
        income = s.personal_income if purse == "personal" else s.huf_income
        assert len(e.harvest_ledger[purse]) > 20
        for fy, t in e.harvest_ledger[purse].items():
            sold = sum(d["value"] for d in t["sells"].values())
            assert sum(t["buys"].values()) == pytest.approx(sold)
            left = free_gain_capacity(
                s.get_debt_tax_chunk(fy, entity), entity,
                income.assessable(fy, 12, entity), 0.0)
            debt = sum(d["gain"] for d in t["sells"].values()
                       if d["type"] == "debt")
            assert debt <= left + 1e-6
    assert yearly[9].march_trades["personal"]["sells"]


def test_equity_is_gone_when_its_period_ends_even_if_taxed(switch):
    """Keeping to the exemption held a third of the plan in equity for good."""
    switch(True)
    yearly, _ = run(plan(2, equity=(0, 1)))
    held = [y.corpus_equity_personal for y in yearly]
    assert held[0] > 100
    assert all(b < a for a, b in zip(held[:15], held[1:16]))
    assert max(held[15:]) < .01


def fund(*lots):
    b = FolioSet()
    for units, nav, month in lots:
        b.invest(units * nav, nav, month)
    return b


def test_harvest_sells_oldest_first_and_leaves_units_under_a_year():
    old, new = fund((10, 1.0, 1), (10, 1.5, 20)), fund((10, 1.0, 20))
    done = {}
    got = harvest({"old": old, "new": new}, {"old": 2.0, "new": 2.0},
                  ["old", "new"], 100.0, 25, lambda n: 12, done)
    assert got == pytest.approx(10.0)
    assert done == {"old": dict(value=pytest.approx(20.0),
                                gain=pytest.approx(10.0))}
    assert [x.purchase_nav for x in old.lots] == [1.5]
    assert new.total_units == 10


def test_harvest_looks_past_an_account_with_new_units():
    """New money in the cheapest account used to stop the whole fund, and a
    year's tax-free room went unused."""
    b, done = FolioSet(threshold=.1, max_cohorts=3), {}
    b.invest(10.0, 1.0, 1)
    b.invest(19.0, 1.9, 20)                         # opens a second account
    assert b.order == ["F1", "F2"]
    assert harvest({"a": b}, {"a": 2.0}, ["a"], 4.0, 25, lambda n: 12, done) == (
        pytest.approx(4.0))
    assert b.folios["F1"].total_units == pytest.approx(6.0)
    assert b.folios["F2"].total_units == pytest.approx(10.0)


def test_harvest_passes_on_what_a_fund_cannot_use():
    a, b = fund((10, 1.9, 1)), fund((10, 1.0, 1))       # gains of 1 and 10
    done = {}
    assert harvest({"a": a, "b": b}, {"a": 2.0, "b": 2.0}, ["a", "b"],
                   8.0, 25, lambda n: 12, done) == pytest.approx(8.0, abs=1e-4)
    assert done["a"]["gain"] == pytest.approx(1.0)


def test_harvest_with_no_limit_sells_the_excess_only():
    a, done = fund((10, 1.0, 1)), {}
    got = harvest({"a": a}, {"a": 2.0}, ["a"], math.inf, 25, lambda n: 12, done,
                  excess={"a": 6.0})
    assert got == pytest.approx(3.0) and a.current_value(2.0) == \
        pytest.approx(14.0)
    assert harvest({}, {}, [], math.inf, 25, lambda n: 12, {}) == 0.0


def test_purchases_go_to_the_funds_below_target():
    assert buy_towards(dict(a=60, b=20), dict(a=.5, b=.3, c=.2), 20) == {
        "b": pytest.approx(20 / 3), "c": pytest.approx(40 / 3)}


def test_withdrawals_take_the_least_gain_first():
    e = Engine(plan())
    got = e._least_gain_withdrawal(
        12.0, {"dear": fund((10, 1.0, 1)), "cheap": fund((5, 1.9, 1)),
               "eq": fund((10, 1.95, 1))},
        dict(dear=2.0, cheap=2.0, eq=2.0),
        dict(dear="debt", cheap="debt", eq="equity"), equity_room=0.0, month=25)
    assert got == dict(cheap=pytest.approx(10.0), dear=pytest.approx(2.0))


def test_equity_under_a_year_old_is_the_last_to_go():
    """Its gain is taxed at the short-term rate, with no exemption."""
    e, navs = Engine(plan()), dict(debt=2.0, eq=2.0)
    kinds = dict(debt="debt", eq="equity")

    def take(amount, month):
        return e._least_gain_withdrawal(
            amount, {"debt": fund((10, 1.0, 1)), "eq": fund((10, 1.99, 20))},
            navs, kinds, equity_room=1.0, month=month)
    assert take(5.0, 31) == dict(debt=pytest.approx(5.0))
    assert take(5.0, 32) == dict(debt=pytest.approx(5.0))  # 12 months, not more
    assert take(5.0, 33) == dict(eq=pytest.approx(5.0))
    assert take(25.0, 31) == dict(debt=pytest.approx(20.0), eq=pytest.approx(5.0))


@pytest.mark.parametrize("on", [False, True])
def test_the_first_allocation_is_held_in_its_own_period(switch, on):
    """Its window opened in the first year, when nothing had gained, so moving
    was free and the plan went to the second allocation on day one."""
    switch(on)
    s = plan(2)
    first = {f.name for f in s.get_funds_for_year(1)}
    later = {f.name for f in s.get_funds_for_year(16)} - first
    held = {}
    e = run(s)[1]
    assert e.transition_plan.windows[0].lo == 1

    class Watch(Engine):
        def _transition_slice(self, fy, m, purse, buckets, navs, *a, **k):
            out = super()._transition_slice(fy, m, purse, buckets, navs,
                                            *a, **k)
            self.note(fy, purse, buckets, navs)
            return out

        def _harvest_purse(self, purse, fy, m, acc, types, buckets, navs):
            super()._harvest_purse(purse, fy, m, acc, types, buckets, navs)
            self.note(fy, purse, buckets, navs)

        def note(self, fy, purse, buckets, navs):
            if purse == "personal":
                v = {n: b.current_value(navs[n]) for n, b in buckets.items()}
                held[fy] = (sum(v.get(n, 0.0) for n in later)
                            / sum(v.values()))

    Watch(s, gross_schedule=e.gross_schedule,
          transition_plan=e.transition_plan).run()
    assert held[1] < .15 and held[5] < .4
    assert max(held.values()) > 2 * held[1]
