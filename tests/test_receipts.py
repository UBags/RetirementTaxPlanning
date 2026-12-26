# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Income that nobody planned for."""
import datetime as dt
from dataclasses import replace
from decimal import Decimal as D

import pytest

from swp_planner.book import receipts, taxes
from swp_planner.book.ledger import LedgerError
from swp_planner.book.receipts import Receipt, by_plan_year, months_to_live_on
from swp_planner.book.replan import project, to_redeem
from swp_planner.book.store import new_test_book
from swp_planner.core.models import OtherIncome, Taxpayer, YearIncome
from tests import test_book_store, test_replan
from tests.test_replan import option
from tests.test_taxes import state  # noqa: F401  a fixture

conn = test_book_store.conn                             # skips without a database
window = test_book_store.window
book = test_replan.book
no_database = test_replan.no_database


def d(text):
    return dt.date.fromisoformat(text)


def fee(on="2030-05-10", amount=300000, **more):
    return Receipt(d(on), "personal", receipts.PROFESSION, D(amount), **more)


def test_what_is_taxed_and_what_is_lived_on():
    r = fee(expenses=D(40000), invest=D(100000), tds=D(30000))
    assert r.taxed == 260000 and r.living == 160000
    assert replace(r, presumed=True).taxed == 150000
    assert replace(r, kind=receipts.UNTAXED).taxed == 0


@pytest.mark.parametrize("wrong", [
    dict(amount=D(0)), dict(expenses=D(-1)), dict(months=0),
    dict(tds=D(200000), invest=D(100001)),
    dict(presumed=True, purse="huf"),
    dict(presumed=True, kind=receipts.OTHER)])
def test_what_cannot_be_right(wrong):
    receipts.check(fee())
    with pytest.raises(LedgerError):
        receipts.check(replace(fee(), **wrong))


def test_tax_when_it_came_and_cash_while_it_lasts(state):  # noqa: F811
    r = fee("2028-02-10", months=6)
    assert by_plan_year(state, [r]) == {
        ("personal", 2): YearIncome(pytest.approx(1), 0, 3),        # Feb, March
        ("personal", 3): YearIncome(pytest.approx(2), 0, 0)}
    gift = replace(r, kind=receipts.UNTAXED, purse="huf", months=1)
    assert by_plan_year(state, [gift]) == {("huf", 2): YearIncome(0, 3, 0)}
    # From before the plan: taxed in its first year, and spent by then
    assert by_plan_year(state, [fee("2026-11-10", months=3)]) == {
        ("personal", 1): YearIncome(pytest.approx(1), 0, 3)}
    assert not by_plan_year(state, [fee("2025-11-10")])


def test_over_how_long_it_takes_the_place_of_redeeming(state):  # noqa: F811
    state.annual_requirements = dict.fromkeys(range(1, 31), 24.0)
    assert months_to_live_on(state, 3.0, d("2027-06-01")) == 2      # 1.5
    state.personal_income = OtherIncome(pension=12.0)
    assert months_to_live_on(state, 3.0, d("2027-06-01")) == 3
    state.personal_income = OtherIncome(pension=30.0)
    assert months_to_live_on(state, 3.0, d("2027-06-01")) == 12


def test_it_adds_to_the_plan_and_to_what_was_entered(state):  # noqa: F811
    state.personal_income = OtherIncome(pension=12.0)
    state.unplanned_income = by_plan_year(state, [fee("2027-06-01")])
    assert state.other_income("personal", 2).taxable == 15
    assert state.planned_income("personal", 2).pension == 12
    state.actual_income = {("personal", 2): OtherIncome(pension=6.0)}
    assert state.other_income("personal", 2).taxable == 9
    now = taxes.years(state, "personal", [], lambda *_: "debt", 2027)[2027]
    assert now.assessable == pytest.approx(5.25 + 3)
    # The plan's first year, which it has only a part of
    state.actual_income = {}
    state.unplanned_income = by_plan_year(state, [fee("2027-01-10")])
    now = taxes.years(state, "personal", [], lambda *_: "debt", 2026)[2026]
    assert now.assessable == pytest.approx(11.25 + 3)
    assert "unplanned_income" not in state.to_dict()


def test_advance_tax_with_fees(state):  # noqa: F811
    state.taxpayer = Taxpayer(dt.date(1960, 1, 1))

    def ask(on="2027-05-01", **more):
        return taxes.advance_tax(state, "personal", 2027, 3.0, 0, 0, d(on),
                                 **more)
    assert "60 or over" in ask().exempt
    assert (ask(business=True).due, ask(business=True).share) == (
        d("2027-06-15"), .15)
    once = ask(business=True, presumed=True)
    assert (once.due, once.share, once.amount) == (d("2028-03-15"), 1, 3)
    late = ask("2028-03-20", business=True, presumed=True)
    assert late.due == d("2028-03-31")
    state.taxpayer.business = True          # of another kind, so instalments
    assert ask(business=True, presumed=True).share == .15


def test_less_is_redeemed_and_the_tax_is_paid(book):  # noqa: F811
    book.carry_out(d("2030-07-28"))
    usual = project(test_replan.begin(book))
    was = to_redeem(usual.orders, book.today)
    # Not taxed: rupee for rupee
    gift = Receipt(d("2030-07-20"), "personal", receipts.UNTAXED, D(300000),
                   months=2)
    book.receipts = lambda: [gift]
    r = project(test_replan.begin(book))
    assert was - to_redeem(r.orders, book.today) == pytest.approx(3, abs=.03)
    assert r.left > usual.left + 3 and r.tax_now == pytest.approx(
        usual.tax_now, abs=.02)
    # Taxed, at the top slab: what is left after tax
    top = option()
    top.personal_income = replace(top.personal_income, salary=60.0)
    top.annual_requirements = dict.fromkeys(range(1, 31), 66.0)
    book.receipts = lambda: []
    base = project(test_replan.begin(book, top))
    book.receipts = lambda: [replace(gift, kind=receipts.PROFESSION)]
    r = project(test_replan.begin(book, top))
    more = r.tax_now - base.tax_now
    # A little under 31.2%, as less is redeemed and so less is gained
    assert .75 < more < 3 * .312
    assert (to_redeem(base.orders, book.today) - to_redeem(r.orders, book.today)
            ) == pytest.approx(3 - more, abs=.05)


def test_kept_and_taken_back(conn):
    b = new_test_book(conn, "U", "Fees", d("2027-01-05"))
    with pytest.raises(LedgerError, match="has not come yet"):
        b.add_receipt(fee("2027-01-06"))
    b.add_receipt(fee("2027-01-05", tds=D(30000), presumed=True, months=3,
                      note="X Ltd"))
    r, = b.receipts()
    assert (r.amount, r.tds, r.presumed, r.months, r.note) == (
        300000, 30000, True, 3, "X Ltd")
    b.reverse_receipt(r.id)
    assert not b.receipts()
    with pytest.raises(LedgerError, match="not in force"):
        b.reverse_receipt(r.id)
    with pytest.raises(Exception, match="keeps every row"), conn, \
            conn.cursor() as cur:
        cur.execute("UPDATE book.receipt SET amount = 1")


def test_the_window(window, qtbot, monkeypatch):  # noqa: F811
    from swp_planner.gui import receipts_dialog as gui
    from swp_planner.gui.tax_year_dialog import TaxYearDialog
    monkeypatch.setattr(gui.QMessageBox, "information", lambda *a: None)
    main = window
    main._new_test()
    main._adopt()
    main._do_all()
    main.state.annual_requirements = dict.fromkeys(range(1, 31), 24.0)
    main.state.personal_income = OtherIncome(salary=12.0)
    w = gui.ReceiptsDialog(main)
    qtbot.addWidget(w)
    assert not w.b_add.isEnabled()
    w.w_amount.setText("6,00,000")
    w.w_tds.setText("60,000")
    w._show()
    assert w.w_months.value() == 6                      # 1 L a month is redeemed
    assert "Taxed on ₹6,00,000" in w.l_effect.text()
    assert "₹1,00,000 a month less to redeem, for 6 month(s)" in w.l_effect.text()
    w.w_presumed.setChecked(True)
    assert "Taxed on ₹3,00,000" in w.l_effect.text()
    assert "by 15 Mar 2027" in w.l_effect.text()
    w.w_invest.setText("2,00,000")
    w._show()
    assert w.w_months.value() == 4
    assert "Consider investing" not in w.l_effect.text()
    w.w_months.setValue(13)
    assert "Consider investing" in w.l_effect.text()
    w.w_months.setValue(4)
    w._add()
    assert w.changed and w.invested and not w.w_amount.text()
    row = main.state.windfalls[-1]
    assert (row.year, row.month, row.amount) == (2027, 1, 2.0)
    assert test_book_store.column(w.table, 4) == ["₹3,00,000"]
    main._refresh()
    assert "there was unplanned income" in main.l_do.text()
    t = TaxYearDialog(main)
    qtbot.addWidget(t)
    assert "Of it unplanned: ₹3,00,000, with TDS of ₹60,000" in (
        t.l_tax["personal"].text())
    w.w_purse.setCurrentIndex(1)
    assert not w.w_presumed.isEnabled()
    w.table.selectRow(0)
    w.table.setCurrentCell(0, 0)
    w._take_back()
    assert not main.book.receipts()
