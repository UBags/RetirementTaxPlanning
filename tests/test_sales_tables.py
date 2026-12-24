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
            gui.build_annual_table(yearly, "combined"), personal, yearly, gui)


def headings(t):
    """Each heading, with the one it shares with its neighbours in front."""
    groups = getattr(t.horizontalHeader(), "groups", [""] * t.columnCount())
    names = [t.horizontalHeaderItem(j).text() for j in range(t.columnCount())]
    return [f"{g}: {n}" if g else n for g, n in zip(groups, names)]


def test_other_columns_only_when_such_funds_are_held(qtbot):
    for kinds, there in (((), False), (("other",), True)):
        monthly, huf, annual, *_ = tables(plan(*kinds))
        for t in (monthly, huf, annual):
            assert any("Other Sold" in h for h in headings(t)) == there
            assert not any("?" in h for h in headings(t))
            assert any("Equity Sold" in h for h in headings(t))
    s = plan("other")                        # gold, but no money in the HUF
    s.windfalls, s.huf_withdrawal_chunks = [], []
    _, huf, annual, *_ = tables(s)
    assert not any("Other" in h for h in headings(huf))
    assert "Personal: Corpus Other" in headings(annual)
    assert "HUF: Corpus Other" not in headings(annual)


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
    tip = annual.item(i, names.index("Personal: Tax on Debt Sold")).toolTip()
    sold = [s for s in yearly[i].sales["personal"] if s.fund_type == "debt"]
    assert all(s.fund_name in tip for s in sold) and "Units sold" in tip
    assert annual.item(i, names.index("Personal: Tax")).text() == (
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
    for which, col in (("personal", "Tax"), ("combined", "Personal: Tax")):
        names, rows = gui._annual_csv(which, yearly)
        assert dict(zip(names, rows[3]))[col] == gui._fmt(yearly[3].tax_personal)


def test_each_purse_has_its_own_annual_table(qtbot):
    _, _, combined, _, yearly, gui = tables(plan())
    mine, huf = (headings(gui.build_annual_table(yearly, w))
                 for w in ("personal", "huf"))
    assert not any("HUF" in h for h in mine + huf)
    assert {"FD Tax Benchmark", "Tax Saved"} <= set(mine) & set(huf)
    assert gui._annual_csv("personal", yearly) != gui._annual_csv("huf", yearly)
    both = combined.horizontalHeader().groups
    order = [g for i, g in enumerate(both) if g and g != both[i - 1]]
    assert order == ["Personal", "HUF", "Total Personal Taxable Income",
                     "Net Cash", "FD Tax Benchmark", "Tax Saved"]
    assert headings(combined)[-17:] == [
        "Other Non-taxable Income", "Other Taxable Income",
        "Total Personal Taxable Income: Equity Income",
        "Total Personal Taxable Income: Debt Income",
        "Total Personal Taxable Income: Total", "Total Tax Paid",
        "Net Cash: Fund Withdrawals", "Net Cash: Other Income",
        "Net Cash: Personal", "Net Cash: HUF", "Net Cash: Total",
        *(f"{group}: {who}" for group in ("FD Tax Benchmark", "Tax Saved")
          for who in ("Personal", "HUF", "Total"))]


def test_income_columns_match_the_sales_and_the_tax(qtbot):
    s = plan("equity", "other")
    _, yearly, *_ = project_plan(s)
    for y in yearly:
        for purse in ("personal", "huf"):
            got = y.income[purse]
            for kind in ("debt", "equity", "other"):
                assert got[kind] == pytest.approx(
                    fsum(x.gain for x in y.sales[purse] if x.fund_type == kind),
                    abs=1e-6)
        if y.year > 1:
            other, months = s.personal_income, 12
            assert y.income["personal"]["taxable"] == pytest.approx(
                other.taxable(y.year, months))
            assert y.income["personal"]["non_taxable"] == pytest.approx(
                other.non_taxable(y.year, months))
            assert y.income["personal"]["assessable"] == pytest.approx(
                other.assessable(y.year, months, "individual"))


def test_a_shared_heading_spans_exactly_its_columns(qtbot):
    t = tables(plan())[2]
    qtbot.addWidget(t)
    t.resize(4000, 400)
    t.show()
    h = t.horizontalHeader()
    for name in ("Personal", "HUF", "Net Cash"):
        mine = [i for i, g in enumerate(h.groups) if g == name]
        band = h.band(mine[1])
        assert band == h.band(mine[0])
        assert band.left() == h.sectionViewportPosition(mine[0])
        assert band.width() == sum(h.sectionSize(i) for i in mine)


def test_nothing_says_money_moves_to_the_huf(qtbot):
    monthly, huf, combined, _, yearly, gui = tables(plan())
    for t in (monthly, huf, combined, gui.build_annual_table(yearly, "huf")):
        assert not any("Transfer" in h for h in headings(t))
        # No year is singled out: the first column has no warning on it
        assert not any("64(2)" in t.item(i, 0).toolTip()
                       for i in range(t.rowCount()))


def test_net_cash_shows_the_parts_it_is_made_of(qtbot):
    pytest.importorskip("PySide6", reason="Qt not available")
    from swp_planner.gui import main as gui
    s = plan("equity")
    personal, yearly, huf, *_ = project_plan(s)
    names, rows = gui._annual_csv("combined", yearly)
    for y, row in zip(yearly, rows):
        got = dict(zip(names, row))
        out = fsum(r.wd_debt + r.wd_equity + r.wd_other
                   for r in personal + huf if r.fy_year == y.year)
        other = fsum(y.income[p][k] for p in ("personal", "huf")
                     for k in ("taxable", "non_taxable"))
        assert got["Net Cash: Fund Withdrawals"] == gui._fmt(out)
        assert got["Net Cash: Other Income"] == gui._fmt(other)
        assert out + other - y.tax_personal - y.tax_huf == (
            pytest.approx(y.net_cash_total))


@pytest.fixture
def march_selling(monkeypatch):
    config.get("cess_rate")
    monkeypatch.setitem(config._data, "yearly_harvest", True)


def test_every_sale_is_paid_out_or_reinvested(result):
    _, personal, yearly, huf = result
    for r in personal + huf:
        out = fsum(s.value for s in r.sales)
        back = fsum(b.value for b in r.buys)
        assert back == pytest.approx(fsum(s.reinvested for s in r.sales), abs=1e-6)
        assert out - back == pytest.approx(
            r.wd_debt + r.wd_equity + r.wd_other, abs=1e-6)
    assert any(y.buys["personal"] for y in yearly)
    for y in yearly:
        for purse, rows in (("personal", personal), ("huf", huf)):
            assert fsum(b.value for b in y.buys[purse]) == pytest.approx(fsum(
                b.value for r in rows if r.fy_year == y.year for b in r.buys))


def test_starting_money_and_windfalls_are_not_reinvestments(march_selling):
    s = plan()
    personal, yearly, huf, *_ = project_plan(s)
    assert not personal[0].buys
    r = next(r for r in huf if r.windfall_huf)
    assert not r.buys


def test_reinvested_and_net_columns(qtbot, march_selling):
    monthly, huf, combined, personal, yearly, gui = tables(plan("equity"))
    i = next(i for i, r in enumerate(personal) if r.buys)
    names = headings(monthly)
    assert "Reinvested" in names and "Reinvested In" not in names
    assert "Reinvested" in headings(huf)
    item = monthly.item(i, names.index("Reinvested"))
    assert item.text().startswith(gui._fmt(gui.reinvested(personal[i].buys)))
    assert all(b.fund_name in item.toolTip() for b in personal[i].buys)
    row = dict(zip(gui.PERSONAL_MONTHLY_COLS, gui._personal_monthly_rows(personal)[i]))
    assert row["Net from Sales"] == row["WD Total"]
    assert personal[i].buys[0].fund_name in row["Reinvested In"]
    for purse in ("personal", "huf"):
        t = gui.build_annual_table(yearly, purse)
        names = headings(t)
        k = next(k for k, y in enumerate(yearly) if y.buys[purse])
        tip = t.item(k, names.index("Reinvested")).toolTip()
        assert all(b.fund_name in tip for b in yearly[k].buys[purse])
        assert "Net from Sales" in names
    assert not any("Reinvested" in h for h in headings(combined))


# ── several accounts for each fund ───────────────────────────────────────────
@pytest.fixture
def accounts(monkeypatch, march_selling):
    monkeypatch.setitem(config._data, "folio_cohort_threshold", 0.10)
    monkeypatch.setitem(config._data, "folio_max_cohorts", 3)
    monkeypatch.setitem(config._data, "folio_names", "B1-FA, B2-FA, B3-FA")


def test_actions_can_be_carried_out(accounts):
    s = plan("equity")
    personal, yearly, huf, *_ = project_plan(s)
    assert personal[0].accounts[:2] == ["B1-FA", "B2-FA"]
    assert huf[0].accounts and all(a.startswith("HUF B") for a in huf[0].accounts)
    assert not any(r.accounts for r in personal[1:] + huf[1:])
    for rows, opened in ((personal, personal[0].accounts),
                         (huf, huf[0].accounts)):
        held = {}
        for r in rows:
            assert fsum(t.value for t in r.trades if t.action == "Sell") == (
                pytest.approx(fsum(x.value for x in r.sales), abs=1e-3))
            assert fsum(t.value for t in r.trades if t.action == "Reinvest") == (
                pytest.approx(fsum(b.value for b in r.buys), abs=1e-3))
            # Units bought first, or a sale would find its account empty
            for t in sorted(r.trades, key=lambda t: t.action != "Buy"):
                key, sign = (t.fund_name, t.account), 1
                if t.action == "Sell":
                    sign = -1
                held[key] = held.get(key, 0.0) + sign * t.units
                assert held[key] > -.01, (r.month_idx, key)
                assert t.account in opened
    assert fsum(t.value for t in personal[0].trades if t.action == "Buy") == (
        pytest.approx(360.0))


def test_an_emptied_account_is_used_again():
    b = FolioSet(threshold=.1, max_cohorts=2)
    b.invest(10.0, 1.0, 0, new_money=True)
    b.invest(5.0, 1.5, 12)                      # the first is 33% gain
    assert b.order == ["F1", "F2"]
    b.redeem(15.0, 1.5, folio="F1")
    b.invest(4.0, 2.0, 24)                      # F2 has gone stale, F1 is empty
    assert b.order == ["F2", "F1"] and b.folios["F1"].total_units == 2.0
    b.invest(4.0, 3.0, 36)                      # none is empty: the newest
    assert b.order == ["F2", "F1"]


def test_actions_column(qtbot, accounts):
    monthly, huf, combined, personal, yearly, gui = tables(plan("equity"))
    j = headings(monthly).index("Actions")
    assert monthly.item(0, j).text().startswith(
        f"Open {len(personal[0].accounts)} accounts,  Buy 6")
    i = next(i for i, r in enumerate(personal) if r.buys)
    tip = monthly.item(i, j).toolTip()
    assert personal[i].trades[0].account in tip
    monthly.cellDoubleClicked.emit(i, j)
    d = monthly.findChild(gui.ActionsDialog)
    assert d.table.rowCount() == len(personal[i].trades)
    d.copy()
    lines = gui.QApplication.clipboard().text().split("\n")
    assert len(lines) == len(personal[i].trades) + 1
    d.close()
    one = next(i for i, r in enumerate(personal) if len(r.trades) == 1)
    t = personal[one].trades[0]
    assert monthly.item(one, j).text() == gui._trade_text(t)
    assert t.fund_name in monthly.item(one, j).text()
    for purse in ("personal", "huf"):
        assert "Actions" in headings(gui.build_annual_table(yearly, purse))
    assert "Actions" in headings(huf)
    assert not any("Actions" in h for h in headings(combined))
