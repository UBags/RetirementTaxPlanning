# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""The record of investments in PostgreSQL, and its window."""
import datetime as dt
import os
from dataclasses import replace
from decimal import Decimal as D

import pytest

from swp_planner.book import ledger, store
from swp_planner.book.ledger import BUY, SELL, Entry, LedgerError

DSN = os.environ.get("RTP_TEST_DSN")
pytestmark = pytest.mark.skipif(
    not DSN, reason="set RTP_TEST_DSN to a PostgreSQL database")
DAY = dt.date(2027, 1, 4)


@pytest.fixture
def conn():
    import psycopg2
    from test_credit_db import _worker_dsn
    dsn = _worker_dsn(DSN)
    c = psycopg2.connect(dsn)
    with c, c.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS book CASCADE")
        cur.execute("DROP SCHEMA IF EXISTS india CASCADE")
    c.close()
    store.connect(dsn).close()
    c = store.connect(dsn)                          # a second time does no harm
    yield c
    c.close()


@pytest.fixture
def book(conn):
    return store.new_test_book(conn, "U", "Try", DAY)


def buy(units=100, on=DAY, **more):
    return Entry(BUY, on, "personal", "A1", 7, "Fund", D(units), D(10), **more)


def test_what_is_recorded_comes_back_the_same(book):
    e = buy("123.4567", stamp=D("0.06"), note="first")
    i, = book.record(e)
    assert book.entries() == [replace(e, id=i)]


def test_a_sale_that_cannot_be_is_not_kept(book):
    book.record(buy())
    sale = replace(buy(60), kind=SELL)
    with pytest.raises(LedgerError, match="held 40.0000 then"):
        book.record(sale, sale)
    assert len(book.entries()) == 1                 # neither of the two
    book.record(sale)


def test_nothing_is_dated_after_today(conn, book):
    with pytest.raises(LedgerError, match="after 04 Jan 2027"):
        book.record(buy(on=DAY + dt.timedelta(1)))
    real = store.books(conn, "U")[0]
    assert not real.is_test and real.today == dt.date.today()
    with pytest.raises(LedgerError):
        real.move_to(DAY)
    with pytest.raises(LedgerError):
        real.delete()


def test_a_test_books_date_moves_but_not_before_its_entries(book):
    book.move_to(dt.date(2030, 6, 1))
    book.record(buy(on=dt.date(2030, 5, 1)))
    book.move_to(dt.date(2030, 5, 1))
    with pytest.raises(LedgerError, match="up to 01 May 2030"):
        book.move_to(dt.date(2030, 4, 30))


def test_reversing(book):
    a, = book.record(buy())
    s, = book.record(replace(buy(60), kind=SELL))
    with pytest.raises(LedgerError, match="Reverse that sale first"):
        book.reverse(a)
    book.reverse(s, "typed wrongly")
    book.reverse(a)
    assert ledger.position(book.entries()).holdings == {}
    assert len(book.entries()) == 4
    with pytest.raises(LedgerError, match="not in force"):
        book.reverse(a)


@pytest.mark.parametrize("sql", [
    "UPDATE book.txn SET units = 1", "DELETE FROM book.txn", "TRUNCATE book.txn",
    "DELETE FROM book.plan", "UPDATE book.plan_order SET amount = 1",
    "DELETE FROM book.portfolio WHERE NOT is_test"])
def test_the_database_itself_refuses_to_change_history(conn, book, sql):
    import psycopg2
    real = store.books(conn, "U")[0]
    for b in (book, real):
        b.adopt({}, [order()], 1)
    book.record(buy())
    with pytest.raises(psycopg2.Error, match="keeps every row|foreign key"), \
            conn, conn.cursor() as cur:
        cur.execute(sql)
    assert len(book.entries()) == 1


def test_deleting_a_test_book_leaves_the_others(conn, book):
    other = store.new_test_book(conn, "U", "Other", DAY)
    for b in (book, other):
        b.adopt({}, [order()], 1)
        b.record(buy(order_id=b.orders()[0].id))
        b.reverse(b.entries()[0].id)
    book.delete()
    assert [b.name for b in store.books(conn, "U")] == ["", "Other"]
    assert len(other.entries()) == 2 and len(other.orders()) == 1
    with pytest.raises(LedgerError, match="There is a test book"):
        store.new_test_book(conn, "U", " Other ", DAY)


def order(action="buy", month=1, amount=1000):
    return store.Order(dt.date(2027, month, 1), "personal", "A1", action, "Fund",
                       D(amount), 7)


def test_orders_and_what_was_done_about_them(book):
    book.adopt({"a": 1}, [order(), order("sell", 2, 300),
                          order("reinvest", 3, 500)], 3)
    plan, = book.plans()
    assert (plan.option, plan.made_on) == (3, DAY)
    assert book.plan_state(plan.id) == {"a": 1}
    due = lambda m: [o.done for o in book.orders(dt.date(2027, m, 9))]  # noqa: E731
    assert due(1) == [False] and due(3) == [False] * 3
    b, s, r = book.orders()
    book.record(buy(50, order_id=b.id))
    assert book.orders()[0].left == 500 and not due(1)[0]
    part, = book.record(buy(49, order_id=b.id))     # 99% of it
    assert due(1) == [True]
    book.reverse(part)
    assert due(1) == [False]
    book.record(buy(50, order_id=r.id))             # the sale is order s
    assert book.orders()[2].done
    with pytest.raises(LedgerError, match="buy everything again"):
        book.adopt({}, [], 1)
    book.adopt({}, [order("sell", 4, 200)], 1, from_holdings=True)
    assert [o.action for o in book.orders()] == ["sell"]    # the old are gone


def test_what_was_bought_with_sale_money_is_known(book):
    """Said at the time, or by the order: entries older than the column."""
    book.adopt({}, [order("reinvest"), order()], 1)
    a, b = book.orders()
    book.record(buy(order_id=a.id), buy(order_id=b.id), buy(reinvested=True))
    assert [e.reinvested for e in book.entries()] == [True, False, True]


# ── the window ───────────────────────────────────────────────────────────────

@pytest.fixture
def window(qtbot, conn, tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    from swp_planner.core.models import AllocationChunk, FundEntry, default_state
    from swp_planner.gui import book_dialog as gui
    s = default_state()
    s.investment_date = dt.date(2027, 1, 4)
    f = FundEntry("Fund", "debt", 100.0)
    f.nav, f.avg_cagr_3 = 20.0, 12.0
    s.allocation_chunks = [AllocationChunk(1, 30, [f])]
    trade = lambda a, v: NS(action=a, fund_name="Fund", account="A1", value=v)  # noqa: E731
    rows = [NS(calendar_year=2027, calendar_month=m, trades=t) for m, t in (
        (1, [trade("Buy", 10.0)]), (2, [trade("Sell", 1.0)]),
        (3, [trade("Sell", 2.0), trade("Reinvest", 2.0)]))]
    (tmp_path / "m.csv").write_text("Fund Name,AMFI Code\nFund,7\n")
    said = []
    for name in ("warning", "information"):
        monkeypatch.setattr(gui.QMessageBox, name,
                            lambda *a: said.append(a[2]))
    monkeypatch.setattr(gui.QMessageBox, "question",
                        lambda *a: gui.QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(gui.QInputDialog, "getText", lambda *a: ("T", True))
    d = gui.BookDialog(conn, "U", s, 2, (rows, [], []), tmp_path / "m.csv")
    qtbot.addWidget(d)
    d.said = said
    return d


def column(table, c):
    return [table.item(r, c).text() for r in range(table.rowCount())]


def test_a_test_book_from_plan_to_sale(window):
    d = window
    assert d.b_date.isHidden() and d.b_all.isHidden()      # the real book
    d._new_test()
    assert not d.b_date.isHidden() and d.book.today == DAY
    d._adopt()
    assert column(d.t_do, 5) == ["₹10,00,000"] and "Next: Feb 2027" in d.l_do.text()
    d._do_all()
    assert d.t_do.rowCount() == 0 and column(d.t_held, 4) == ["₹9,99,950"]
    assert d.b_plan.text() == "Plan Again from Holdings..."
    d.book.move_to(dt.date(2027, 3, 4))
    d._refresh()
    assert column(d.t_do, 3) == ["Sell", "Sell", "Buy with sale money"]
    assert d.t_do.item(0, 0).foreground().color().name() == "#c0392b"
    d._do_all()
    assert not d.said
    # 1 L sold and 2 L sold and bought back, of 10 L two months old at 12%
    assert column(d.t_txn, 4) == ["Buy", "Sell", "Sell", "Buy"]
    sales = ledger.position(d.book.entries()).sales
    gain = float(sum(s.gain for s in sales))
    assert gain == pytest.approx(3e5 * (1 - 1.12 ** (-2 / 12)), rel=.01)
    assert "Gains from sales in 2026-27, Personal" in d.l_held.text()
    # The real book has none of it
    d.w_book.setCurrentIndex(0)
    assert d.t_txn.rowCount() == 0 and "No plan" in d.l_plan.text()


def test_planning_again_shows_the_outcome_first(window, monkeypatch):
    from swp_planner.book import replan
    from swp_planner.gui import book_dialog as gui
    d = window
    d._new_test()
    d._adopt()
    d._do_all()
    asked, answer = [], gui.QMessageBox.StandardButton
    new = replan.Replan([order("sell", 2, 5000)], 9.9, 25.0, {2040: 3.0}, 0.5,
                        50.0, ["Old Fund"])
    monkeypatch.setattr(replan, "plan_again", lambda *a: new)
    for reply in (answer.No, answer.Yes):
        monkeypatch.setattr(gui.QMessageBox, "question",
                            lambda *a, r=reply: asked.append(a[2]) or r)
        d._adopt()
        assert len(d.book.plans()) == (1 if reply == answer.No else 2)
    for words in ("₹9,90,000 held today", "The first is 2040-41, short by "
                  "₹3,00,000", "₹50,00,000 that the Investment Schedule",
                  "Old Fund"):
        assert words in asked[0]
    assert "leaves ₹25,00,000" in d.l_plan.text()
    assert "Next: Feb 2027" in d.l_do.text()

    def fails(*a):
        raise LedgerError("no NAV")
    monkeypatch.setattr(replan, "plan_again", fails)
    d._adopt()
    assert d.said == ["no NAV"] and len(d.book.plans()) == 2


def test_recording_one_as_on_the_statement(window, qtbot):
    from swp_planner.gui.book_dialog import RecordDialog
    d = window
    d._new_test()
    d._adopt()
    r = RecordDialog(d.book, d.navs, d.codes, d.orders[0], d)
    qtbot.addWidget(r)
    assert r.w_units.text() == "49997.5000" and r.w_stamp.text() == "50.00"
    r.w_units.setText("4999.75")                    # a digit lost
    r._save()
    assert "come to" in d.said[-1] and not d.book.entries()
    r.w_units.setText("49,997.498")
    r._save()
    e, = d.book.entries()
    assert e.units == D("49997.498") and d.book.orders()[0].done
