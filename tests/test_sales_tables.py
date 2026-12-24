# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""What is sold, the tax on it, and how the result tables show both."""
import copy
from math import fsum

import pytest

from swp_planner.config.configuration import config
from swp_planner.core.engine import FolioSet
from swp_planner.core.models import (
    AllocationChunk,
    HUFWithdrawalChunk,
    OtherIncome,
    WindfallEntry,
    default_state,
)
from swp_planner.core.net_income_plan import project_plan


def plan(*kinds):
    """Two periods with different weights; the first funds take `kinds`."""
    s = default_state()
    funds = copy.deepcopy([f for f in s.funds if f.allocation > 0][:6])
    for i, f in enumerate(funds):
        f.fund_type = kinds[i] if i < len(kinds) else "debt"
        f.allocation, f.nav = 60.0, 25.0 * (i + 1)
    late = copy.deepcopy(funds)
    for i, f in enumerate(late):
        f.allocation = 90.0 if i % 2 else 30.0
    s.allocation_chunks = [AllocationChunk(1, 15, funds),
                           AllocationChunk(16, 30, late)]
    s.annual_requirements = {1: 35.0, 11: 42.5, 21: 47.5}
    s.personal_income = OtherIncome(rental=16.0, rental_growth=3.0)
    s.windfalls = [WindfallEntry(5, 190.0, "huf")]
    s.huf_withdrawal_chunks = [HUFWithdrawalChunk(1, 30, 12.0)]
    return s


@pytest.fixture(params=[True, False], ids=["march selling", "without"])
def result(request, monkeypatch):
    config.get("cess_rate")
    monkeypatch.setitem(config._data, "yearly_harvest", request.param)
    personal, yearly, huf, *_ = project_plan(plan("equity", "equity", "other"))
    return request.param, personal, yearly, huf


def test_months_add_up_to_years(result):
    _, personal, yearly, huf = result
    for y in yearly:
        for purse, rows in (("personal", personal), ("huf", huf)):
            mine = [r for r in rows if r.fy_year == y.year]
            for kind in ("debt", "equity", "other"):
                assert fsum(r.sales_tax.get(kind, 0.0) for r in mine) == (
                    pytest.approx(y.sales_tax[purse][kind], abs=1e-9))
            assert fsum(s.value for r in mine for s in r.sales) == (
                pytest.approx(fsum(s.value for s in y.sales[purse])))
            assert len({s.fund_name for s in y.sales[purse]}) == len(
                y.sales[purse])


def test_sales_are_the_cash_paid_out_and_what_was_reinvested(result):
    march, personal, yearly, huf = result
    for rows in (personal, huf):
        for r in rows:
            paid = fsum(s.value - s.reinvested for s in r.sales)
            assert paid == pytest.approx(
                r.wd_debt + r.wd_equity + r.wd_other, abs=1e-6)
    moved = fsum(s.reinvested for r in personal for s in r.sales)
    assert moved > 1
    if march:
        for y in yearly:
            for purse, t in y.march_trades.items():
                assert fsum(s.reinvested for s in y.sales[purse]) == (
                    pytest.approx(fsum(d["value"]
                                       for d in t["sells"].values())))


def test_tax_on_sales_leaves_out_tax_on_other_income(result):
    _, _, yearly, _ = result
    taxed = [y for y in yearly if y.tax_personal > 1]
    assert taxed
    for y in yearly:
        for purse, tax in (("personal", y.tax_personal), ("huf", y.tax_huf)):
            assert -1e-9 <= fsum(y.sales_tax[purse].values()) <= tax + 1e-9
    # Rent alone is over the limit by the end
    assert fsum(yearly[-1].sales_tax["personal"].values()) < (
        yearly[-1].tax_personal - .5)


def test_units_are_at_the_funds_own_nav():
    s = plan()
    price = {f.name: f.nav for f in s.allocation_chunks[0].funds}
    personal, *_ = project_plan(s)
    first = personal[0].sales
    assert first
    for x in first:
        nav = x.value * 1e5 / x.units
        assert price[x.fund_name] < nav < price[x.fund_name] * 1.02
    for c in s.allocation_chunks:
        for f in c.funds:
            f.nav = None
    personal, yearly, *_ = project_plan(s)
    assert all(x.units is None for r in personal for x in r.sales)
    assert all(x.units is None for y in yearly for x in y.sales["personal"])


def test_a_basis_reset_in_place_counts_as_a_sale():
    b = FolioSet()
    b.invest(10.0, 1.0, 0)
    assert b.harvest_to_budget(4.0, 2.0, 20, 12) == pytest.approx(4.0)
    assert b.take_sales() == (pytest.approx(8.0), pytest.approx(4.0))
    assert b.take_sales() == (0.0, 0.0)


# ── the window ───────────────────────────────────────────────────────────────
def tables(s):
    pytest.importorskip("PySide6", reason="Qt not available")
    from swp_planner.gui import main as gui
    personal, yearly, huf, *_ = project_plan(s)
    return (gui.build_monthly_table(personal, "personal"),
            gui.build_monthly_table(huf, "huf"),
            gui.build_yearly_table(yearly), personal, yearly, gui)


def headings(t):
    return [t.horizontalHeaderItem(j).text() for j in range(t.columnCount())]


def test_other_columns_only_when_such_funds_are_held(qtbot):
    for kinds, there in (((), False), (("other",), True)):
        monthly, huf, annual, *_ = tables(plan(*kinds))
        for t in (monthly, huf, annual):
            assert any("Other" in h for h in headings(t)) == there
            assert not any("?" in h for h in headings(t))
            assert any(h.startswith("Equity Sold") for h in headings(t))
    s = plan("other")                        # gold, but no money in the HUF
    s.windfalls, s.huf_withdrawal_chunks = [], []
    _, huf, annual, *_ = tables(s)
    assert not any("Other" in h for h in headings(huf))
    assert "Corpus Other (Personal)" in headings(annual)
    assert "Corpus Other (HUF)" not in headings(annual)


def test_pointing_at_a_cell_lists_funds_and_units(qtbot):
    monthly, _, annual, personal, yearly, gui = tables(plan("equity"))
    names = headings(monthly)
    for col in ("Debt Sold", "Tax on Debt Sold"):
        i = next(i for i, r in enumerate(personal) if gui.sold(r.sales, "debt"))
        tip = monthly.item(i, names.index(col)).toolTip()
        s = next(s for s in personal[i].sales if s.fund_type == "debt")
        assert s.fund_name in tip and f"{s.units:,.3f}" in tip
    names = headings(annual)
    i = next(i for i, y in enumerate(yearly) if y.sales_tax["personal"]["debt"])
    tip = annual.item(i, names.index("Tax on Debt Sold (Personal)")).toolTip()
    sold = [s for s in yearly[i].sales["personal"] if s.fund_type == "debt"]
    assert all(s.fund_name in tip for s in sold) and "Units sold" in tip
    assert annual.item(i, names.index("Tax Personal (L)")).text() == (
        f"{yearly[i].tax_personal:,.2f}")


def test_fund_rows_stay_under_their_own_columns(qtbot):
    monthly, _, _, personal, _, gui = tables(plan())
    monthly.toggle_expand(0)
    fd, names = personal[0].fund_withdrawals[0], headings(monthly)
    for col, v in (("Corpus Debt Start", fd.corpus_start),
                   ("WD Debt", fd.withdrawal), ("Gain Debt", fd.gain),
                   ("Corpus Debt End", fd.corpus_end)):
        assert monthly.item(1, names.index(col)).text() == gui._fmt(v)


def test_csv_has_every_column_and_the_same_figures(qtbot):
    _, _, _, personal, yearly, gui = tables(plan("equity"))
    row = dict(zip(gui.PERSONAL_MONTHLY_COLS,
                   gui._personal_monthly_rows(personal)[3]))
    assert row["Corpus Other End"] == "0.00"
    assert row["Debt Sold"] == gui._fmt(gui.sold(personal[3].sales, "debt"))
    row = dict(zip(gui.YEARLY_COLS, gui._yearly_rows(yearly)[3]))
    assert row["Tax Personal (L)"] == gui._fmt(yearly[3].tax_personal)
