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
    if not DSN:
        pytest.skip("set RTP_TEST_DSN to a PostgreSQL database")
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
    rows = [NS(calendar_year=2027, calendar_month=m, trades=t, corpus_debt_end=8.0,
               corpus_equity_end=1.0, corpus_other_end=1.0) for m, t in (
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
    monkeypatch.setattr(replan, "project", lambda *a, **k: new)
    for reply in (answer.No, answer.Yes):
        monkeypatch.setattr(gui.QMessageBox, "question",
                            lambda *a, r=reply: asked.append(a[2]) or r)
        d._adopt()
        assert len(d.book.plans()) == (1 if reply == answer.No else 2)
    for words in ("₹9,90,000 held today", "fully met until March 2040",
                  "₹3,00,000 in 2040-41", "₹50,00,000 that the Investment Schedule",
                  "Old Fund"):
        assert words in asked[0]
    assert "leaves ₹25,00,000" in d.l_plan.text()
    assert "Next: Feb 2027" in d.l_do.text()

    def fails(*a):
        raise LedgerError("no NAV")
    monkeypatch.setattr(replan, "project", fails)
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


def test_what_a_plan_expected_and_what_was_decided(book):
    n = book.adopt({}, [order()], 1, expected={"2027-01": 10.5})
    assert book.expected(n) == {"2027-01": 10.5}
    assert book.expected(book.adopt({}, [], 1)) == {}
    book.decide(7, 5)
    book.decide(0, 0)
    assert book.decisions() == [(DAY, 0, 0), (DAY, 7, 5)]
    with pytest.raises(Exception, match="keeps every row"), book.conn, \
            book.conn.cursor() as cur:
        cur.execute("UPDATE book.decision SET chosen = 0")


def test_an_emergency_sale(book):
    """Known by the order or as said, and beside the plan that is followed."""
    book.adopt({}, [order()], 1)
    book.record(buy(order_id=book.orders()[0].id))
    book.add_orders([order("emergency", 1, 500)])
    o = book.orders()[-1]
    assert (o.action, o.kind, len(book.plans())) == ("emergency", SELL, 1)
    sale = dict(purse="personal", account="A1", code=7, fund="Fund",
                units=D(10), nav=D(10))
    book.record(Entry(SELL, DAY, order_id=o.id, **sale),
                Entry(SELL, DAY, emergency=True, **sale),
                Entry(SELL, DAY, **sale))
    assert [e.emergency for e in book.entries()] == [False, True, True, False]
    assert book.orders()[-1].left == 400


def test_following_a_plan_when_money_is_not_certain(window, monkeypatch):
    """The results of the option have that money in, so they are not used."""
    from swp_planner.book import replan
    from swp_planner.core.models import WindfallEntry
    d = window
    d._new_test()
    d.state.windfalls = [WindfallEntry(2030, 50.0, "huf", 1, confidence=40)]
    new = replan.Replan([order()], 0, 25.0, {}, 0, 0, [], {"2027-01": 3.0})
    monkeypatch.setattr(replan, "project", lambda *a, **k: new)
    d._adopt()
    assert d.book.expected(d.book.plans()[0].id) == {"2027-01": 3.0}
    assert column(d.t_do, 5) == ["₹1,000"]


def test_the_yearly_check(window, monkeypatch):
    from swp_planner.book import replan
    from swp_planner.gui import book_dialog as gui
    d = window
    changed = []
    d.on_change = lambda: changed.append(1)
    d._new_test()
    d._adopt()
    d._do_all()
    assert "yearly check" not in d.l_do.text()
    d.book.move_to(dt.date(2027, 5, 4))
    d._refresh()
    assert "yearly check is due" in d.l_do.text()
    d.state.annual_requirements = dict.fromkeys(range(1, 31), 10.0)
    now = replan.Replan([], 9.0, 0.0, {2040: 3.0}, 0, 0)
    monkeypatch.setattr(replan, "project", lambda *a, **k: now)
    monkeypatch.setattr(replan, "least_cut", lambda *a: (now, 8))
    asked = []
    monkeypatch.setattr(gui.QInputDialog, "getDouble", lambda *a: (
        asked.append(a), (0.0, False))[1])
    d._check()                                          # cancelled
    assert not d.book.decisions() and "8% less, ₹9,20,000" in asked[0][2]
    monkeypatch.setattr(gui.QInputDialog, "getDouble", lambda *a: (5.0, True))
    d._check()
    assert d.book.decisions()[0][1:] == (8, 5) and changed
    year = d._start().year
    assert d.state.get_requirement(year) == 9.5
    assert d.state.get_requirement(year - 1) == (10.0 if year > 1 else 0)
    assert "yearly check is due" not in d.l_do.text()


def test_an_emergency_from_the_window(window, qtbot):
    from swp_planner.gui.book_dialog import EmergencyDialog
    d = window
    d._new_test()
    d._adopt()
    d._do_all()
    e = EmergencyDialog(d._start(), d.book.today, d._work, d)
    qtbot.addWidget(e)
    e.w_amount.setText("2,00,000")
    e._show()
    assert e.w_way.count() == 2 and e.b_add.isEnabled()
    assert column(e.table, 2) == ["₹2,00,000"]
    assert "under a year" in e.l_effect.text()
    d.book.add_orders(e.way.orders)
    d._refresh()
    assert column(d.t_do, 3) == ["Sell (emergency)"]
    d._do_all()
    assert d.book.entries()[-1].emergency
    assert "Plan again" in d.l_do.text()


def test_a_tax_year_from_figures_to_closing(window, qtbot, monkeypatch):
    from swp_planner.gui.tax_year_dialog import TaxYearDialog
    d = window
    d._new_test()
    d._adopt()
    d._do_all()
    d.book.move_to(dt.date(2027, 2, 20))
    d._do_all()
    d._refresh()
    assert "Before the March sales" in d.l_do.text()
    t = TaxYearDialog(d)
    qtbot.addWidget(t)
    assert t.year == 2026 and not t.b_close.isEnabled()
    t.boxes["personal", "salary"].setText("20,75,000")
    t.boxes["personal", "tds"].setText("1,00,000")
    t._show()
    assert "Other income, after deductions: ₹20,00,000" in (
        t.l_tax["personal"].text())
    assert "by 15 Mar 2027" in t.l_tax["personal"].text()
    t.boxes["huf", "rental"].setText("x")
    t._keep(False)
    assert "is not an amount" in d.said[-1] and not d.book.tax_years()
    t.boxes["huf", "rental"].setText("0")
    assert t._keep(False)
    assert d.book.tax_years()[2026].income["personal"].salary == 20.75
    d._refresh()
    assert "Before the March" not in d.l_do.text()
    assert "Advance tax, Personal" in d.l_do.text()
    with pytest.raises(LedgerError, match="ends on 31 Mar 2027"):
        kept = d.book.tax_years()[2026]
        kept.closed = True
        d.book.keep_tax_year(2026, kept)
    d.book.move_to(dt.date(2027, 4, 5))
    d._refresh()
    assert "2026-27 is over" in d.l_do.text()
    t = TaxYearDialog(d)
    qtbot.addWidget(t)
    assert t.year == 2026
    t._shut()
    assert t.closed and d.book.tax_years()[2026].result["personal"]["tax"] > 1
    d._refresh()
    assert "is over" not in d.l_do.text()
    for change in (lambda: d.book.record(buy(on=dt.date(2027, 3, 1))),
                   lambda: d.book.reverse(d.book.entries()[0].id)):
        with pytest.raises(LedgerError, match="which is closed"):
            change()
    t._shut()                                           # open it again
    assert d.book.record(buy(on=dt.date(2027, 3, 1)))


def test_taxpayer_details(qtbot):
    from swp_planner.core.models import Loss, default_state
    from swp_planner.gui.tax_year_dialog import TaxpayerDialog
    s = default_state()
    t = TaxpayerDialog(s)
    qtbot.addWidget(t)
    t._save()
    assert s.taxpayer.born is None and s.taxpayer.resident
    t.w_known.setChecked(True)
    t._add(None)
    t.table.item(0, 1).setText("2024")
    t.table.item(0, 2).setText("1,50,000")
    t._save()
    assert s.taxpayer.born == dt.date(1965, 1, 1)
    assert s.taxpayer.losses == [Loss("personal", 2024, 1.5, 0.0)]
