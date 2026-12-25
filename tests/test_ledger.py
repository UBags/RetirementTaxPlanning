# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Holdings, lots and gains worked out from what was done."""
import datetime as dt
import random
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest

from swp_planner.book import ledger as L
from swp_planner.book.ledger import BUY, REVERSAL, SELL, Entry, LedgerError
from swp_planner.book.navs import grown

DAY = dt.date(2027, 1, 4)


def entry(kind, days, units, nav, id=None, account="A1", purse="personal",
          code=1, **more):
    return Entry(kind, DAY + dt.timedelta(days), purse, account, code,
                 f"Fund {code}", D(str(units)), D(str(nav)), id=id, **more)


def test_the_oldest_units_are_sold_first():
    p = L.position([entry(BUY, 0, 100, 10, 1), entry(BUY, 30, 50, 12, 2),
                    entry(SELL, 60, 120, 15, 3, load=D(90))])
    a, b = p.sales
    assert (a.units, a.cost, a.bought) == (100, 1000, DAY)
    assert (b.units, b.cost, b.bought) == (20, 240, DAY + dt.timedelta(30))
    # 90 of exit load, shared by units: 75 and 15
    assert (a.proceeds, b.proceeds) == (1425, 285)
    assert a.gain + b.gain == 1800 - 90 - 1240
    h, = p.holdings.values()
    assert (h.units, h.cost) == (30, 360)


def test_accounts_purses_and_funds_are_separate():
    rows = [entry(BUY, 0, 10, 10, 1), entry(BUY, 1, 10, 20, 2, account="A2"),
            entry(BUY, 2, 10, 30, 3, purse="huf"),
            entry(BUY, 3, 10, 40, 4, code=2)]
    s, = L.position(rows + [entry(SELL, 9, 5, 50, 5, purse="huf")]).sales
    assert s.cost == 150
    with pytest.raises(LedgerError, match="held 10.0000 then"):
        L.position(rows + [entry(SELL, 9, 11, 50, 5, account="A2")])


def test_it_goes_by_date_and_not_by_when_it_was_entered():
    late = [entry(BUY, 30, 10, 20, 1), entry(SELL, 40, 10, 25, 2),
            entry(BUY, 0, 10, 10, 3)]                       # remembered later
    s, = L.position(late).sales
    assert s.cost == 100
    with pytest.raises(LedgerError):                        # sold before bought
        L.position([entry(BUY, 30, 10, 20, 1), entry(SELL, 29, 1, 25, 2)])
    assert L.position(late, DAY + dt.timedelta(35)).sales == []


def test_a_reversal_leaves_no_trace_in_the_figures():
    rows = [entry(BUY, 0, 100, 10, 1), entry(SELL, 5, 40, 11, 2)]
    wrong = entry(SELL, 6, 30, 11, 3)
    back = entry(REVERSAL, 6, 30, 11, 4, reverses=3)
    assert L.position(rows + [wrong, back]) == L.position(rows)


def test_selling_and_buying_back_makes_the_units_new():
    p = L.position([entry(BUY, 0, 100, 10, 1), entry(SELL, 400, 100, 14, 2),
                    entry(BUY, 400, 100, 14, 3)])
    h, = p.holdings.values()
    assert p.sales[0].gain == 400 and h.cost == 1400
    assert h.lots[0].on == DAY + dt.timedelta(400)


def test_a_purchase_pays_its_stamp_duty():
    units, stamp = L.purchase(100000, "25.1234")
    assert stamp == D("5.00") and units == D("3980.1540")
    e = entry(BUY, 0, units, "25.1234", stamp=stamp)
    assert abs(e.cash - 100000) < D("0.01")


def test_units_and_money_are_conserved():
    rng, rows, held = random.Random(3), [], D(0)
    for i in range(400):
        if held and rng.random() < .5:
            u = min(held, D(rng.randrange(1, 900000)) / 10000)
            rows.append(entry(SELL, i, u, 10 + i / 100, i))
            held -= u
        else:
            u = D(rng.randrange(1, 900000)) / 10000
            rows.append(entry(BUY, i, u, 10 + i / 100, i))
            held += u
    p = L.position(rows)
    assert sum(h.units for h in p.holdings.values()) == held
    sold = {}
    for s in p.sales:
        sold[s.sold] = sold.get(s.sold, D(0)) + s.units
        assert s.bought <= s.sold
    assert sold == {e.on: e.units for e in rows if e.kind == SELL}
    paid = sum(e.value for e in rows if e.kind == BUY)
    # Each lot is rounded to a paisa when part of it is sold
    assert abs(sum(s.cost for s in p.sales) + sum(
        h.cost for h in p.holdings.values()) - paid) < D("0.005") * len(p.sales)


def test_tax_years():
    assert L.tax_year(dt.date(2027, 3, 31)) == 2026
    assert L.tax_year(dt.date(2027, 4, 1)) == 2027
    rows = [entry(BUY, 0, 100, 10, 1), entry(SELL, 10, 10, 11, 2),
            entry(SELL, 100, 10, 12, 3)]
    assert L.gains_by_year(L.position(rows).sales) == {
        (2026, "personal"): 10, (2027, "personal"): 20}


def test_navs_to_come_grow_as_the_plan_assumes():
    fund = NS(return_in_month=lambda m: 6.0 if m < 12 else 9.0)
    start = dt.date(2027, 1, 1)
    at = lambda y, m, d: grown(100, fund, start, start, dt.date(y, m, d))  # noqa: E731
    assert at(2027, 1, 1) == 100
    assert at(2028, 1, 1) == pytest.approx(106)
    assert at(2029, 1, 1) == pytest.approx(106 * 1.09)
    assert at(2027, 1, 16) < at(2027, 1, 17) < at(2027, 2, 1)
    # From a NAV published in the middle of a month
    since = dt.date(2027, 5, 16)
    assert grown(100, fund, start, since, dt.date(2028, 1, 1)) == pytest.approx(
        100 * 1.06 ** ((15.5 + .5) / 31 / 12 + 7 / 12), rel=1e-3)


def test_rupees_are_grouped_as_in_india():
    pytest.importorskip("PySide6")
    from swp_planner.gui.book_dialog import rupees
    assert [rupees(x) for x in (0, 999, 1000, 123456, D("1234567.8"), -4e7)] == [
        "₹0", "₹999", "₹1,000", "₹1,23,456", "₹12,34,568", "-₹4,00,00,000"]
    assert rupees(D("-0.05"), True) == "-₹0.05"
    assert rupees(D("100000.5"), True) == "₹1,00,000.50"
