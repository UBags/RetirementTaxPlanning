# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Splits and mergers, statements, and what has changed about funds. The
statements are made up, in the form that casparser gives them."""
import datetime as dt
from dataclasses import replace
from decimal import Decimal as D

import pytest

from swp_planner.book import fund_check, statement
from swp_planner.book.ledger import (
    BUY,
    CHANGE,
    SELL,
    Entry,
    LedgerError,
    position,
)
from swp_planner.book.store import Order, new_test_book
from tests import test_book_store

conn = test_book_store.conn                             # skips without a database


def d(text):
    return dt.date.fromisoformat(text)


def entry(kind, on, units, nav, code=1, **more):
    return Entry(kind, d(on), "personal", "A", code, f"F{code}", D(units), D(nav),
                 **more)


# ── splits and mergers ───────────────────────────────────────────────────────

def test_a_split_keeps_cost_and_dates():
    old = [entry(BUY, "2027-01-05", "100", "50", id=1),
           entry(BUY, "2027-02-05", "50.5", "60", id=2)]
    split = entry(CHANGE, "2027-03-01", "150.5", "1", id=3, to_code=1,
                  to_fund="F1", to_units=D("1505"))
    h, = position([*old, split]).holdings.values()
    assert [(x.on, x.units) for x in h.lots] == [
        (d("2027-01-05"), D("1000")), (d("2027-02-05"), D("505"))]
    assert h.cost == D("8030.00")
    sale, = position([*old, split, entry(SELL, "2027-04-05", "1000", "6", id=4)]
                     ).sales
    assert sale.gain == 1000 and sale.bought == d("2027-01-05")


def test_a_merger_goes_into_what_is_held_of_the_other_fund():
    rows = [entry(BUY, "2027-01-05", "100", "50", id=1),
            entry(BUY, "2027-01-03", "10", "20", 2, id=2),
            entry(BUY, "2027-02-03", "10", "20", 2, id=3),
            entry(CHANGE, "2027-03-01", "100", "1", id=4, to_code=2,
                  to_fund="F2", to_units=D("240"))]
    (key, h), = position(rows).holdings.items()
    assert key[2] == 2 and h.units == 260 and h.cost == D("5400.00")
    assert [x.on.day for x in h.lots] == [3, 5, 3]      # oldest first
    assert not position(rows).sales
    with pytest.raises(LedgerError, match="held 100.0000"):
        position([rows[0], replace(rows[3], units=D("90"))])


# ── reading ──────────────────────────────────────────────────────────────────

def t(on, kind, amount, units=None, nav=None, text=""):
    return dict(date=d(on), type=kind, description=text, amount=amount,
                units=units, nav=nav)


def cas(*schemes, folio="123 / 45", cas_type="DETAILED"):
    return dict(statement_period={"from": "01-Jan-2027", "to": "31-Mar-2027"},
                cas_type=cas_type, file_type="CAMS", parse_warnings=[],
                folios=[dict(folio=folio, name="U Bagchi HUF", schemes=[
                    dict(scheme=n, isin=isin, amfi=str(code), open=D(opened),
                         close=D(close), transactions=rows)
                    for n, isin, code, opened, close, rows in schemes])])


FUND = ("Calm  Debt Fund", "INF000000011", 1, 0, "900", [
    t("2027-01-05", "PURCHASE", D("100005"), D("1000"), D("100"), "Purchase"),
    t("2027-01-05", "STAMP_DUTY_TAX", D("5"), text="*** Stamp Duty ***"),
    t("2027-02-05", "MISC", None, text="*** Address changed ***"),
    t("2027-02-10", "REDEMPTION", D("-10100"), D("-100"), D("101"), "Sold"),
    t("2027-02-10", "STT_TAX", D("1.5"), text="*** STT Paid ***")])


def test_the_statement_of_a_registrar():
    s = statement.from_cas(cas(FUND))
    a, b = s.rows
    assert (a.kind, a.units, a.nav, a.stamp, a.name) == (
        BUY, 1000, 100, 5, "Calm Debt Fund")
    assert (b.kind, b.units, b.stt) == (SELL, 100, D("1.5"))
    assert (s.first, s.last) == (d("2027-01-01"), d("2027-03-31"))
    assert s.accounts == ["123/45"] and s.holders["123/45"] == "U Bagchi HUF"
    assert s.held[0].units == 900 and not s.notes


def test_what_cannot_be_used_is_said():
    odd = ("Odd", "INF000000029", 2, "10", "0", [
        t("2027-01-05", "BONUS", None, D("5"), None, "Bonus units"),
        t("2027-01-06", "SWITCH_OUT_MERGER", D("-9"), D("-9"), D("1"), "Merger")])
    s = statement.from_cas(cas(odd))
    assert not s.rows and len(s.notes) == 3
    assert "before the statement begins" in s.notes[0]
    assert "Bonus units" in s.notes[1] and "could not be made out" in s.notes[2]
    assert "summary" in statement.from_cas(cas(cas_type="SUMMARY")).notes[0]


def test_a_merger_on_the_statement():
    s = statement.from_cas(cas(
        ("Old", "INF000000029", 2, 0, "0", [
            t("2027-01-06", "SWITCH_OUT_MERGER", D("-900"), D("-90"), D("10"))]),
        ("New", "INF000000037", 3, 0, "45", [
            t("2027-01-07", "SWITCH_IN_MERGER", D("900"), D("45"), D("20"))])))
    r, = s.rows
    assert (r.kind, r.name, r.units) == (CHANGE, "Old", 90)
    assert (r.to.name, r.to.units) == ("New", 45)


def test_a_depositorys_statement_is_for_comparing():
    s = statement.from_cas(dict(
        file_type="CDSL", statement_period={"from": "2027-03-01",
                                            "to": "2027-03-31"},
        accounts=[dict(name="ZERODHA", client_id="99", owners=[
            dict(name="U Bagchi", PAN="x")], mutual_funds=[
            dict(name="Calm", isin="INF000000011", amfi="1",
                 balance=D("900"))])]))
    assert not s.rows and s.held[0].account == "ZERODHA 99"
    assert "only be compared" in s.notes[0]


def tradebook(tmp_path, text):
    p = tmp_path / "Zerodha.csv"
    p.write_text(text, encoding="utf-8-sig")
    return p


def test_a_tradebook(tmp_path):
    s = statement.read(tradebook(
        tmp_path, "Client,U\n\nsymbol,isin,trade_date,trade_type,quantity,price\n"
        "CALM,INF000000011,2027-01-05,buy,600.5,100\n"
        "CALM,INF000000011,2027-01-05,buy,399.5,100\n"
        "SHARE,INE000000011,2027-01-05,buy,1,100\n"
        "CALM,INF000000011,2027-02-10,sell,100,101\n"))
    a, b = s.rows                                       # parts put together
    assert (a.units, a.nav, a.stamp, a.account) == (1000, 100, 5, "Zerodha")
    assert b.kind == SELL and (s.first, s.last) == (a.on, b.on)
    with pytest.raises(LedgerError, match="no line with the columns"):
        statement.read(tradebook(tmp_path, "a,b\n1,2\n"))
    with pytest.raises(LedgerError, match="cannot be read"):
        statement.read(tradebook(
            tmp_path, "isin,date,type,units,nav\nINF1,2027-01-01,buy,x,1\n"))


# ── comparing ────────────────────────────────────────────────────────────────

@pytest.fixture
def book(conn):
    b = new_test_book(conn, "U", "Statement", d("2027-01-01"))
    b.move_to(d("2027-03-31"))
    return b


def look(book, s, places=None):
    return statement.compare(
        book, s, places or dict.fromkeys(s.accounts, ("huf", "HUF A")),
        lambda x: x.code, lambda code, then: f"Our name {code}")


def test_an_empty_record_is_filled_and_then_agrees(book):
    s = statement.from_cas(cas(FUND))
    found = look(book, s)
    assert [f.kind for f in found] == [statement.NEW] * 2
    assert statement.enter(book, found) == 2
    a, b = book.entries()
    assert (a.purse, a.account, a.fund, a.stamp, b.stt) == (
        "huf", "HUF A", "Our name 1", 5, D("1.5"))
    assert [f.kind for f in look(book, s)] == [statement.SAME] * 2
    places = {"123/45": ("huf", "HUF A")}
    assert statement.units_off(book, s, places, lambda x: x.code) == []
    book.record(replace(a, id=None, units=D(1), on=d("2027-03-05")))
    assert [f.kind for f in look(book, s)] == [
        statement.SAME, statement.SAME, statement.MISSING]
    off, = statement.units_off(book, s, places, lambda x: x.code)
    assert "900.0000 units on the statement, 901.0000 in the record" in off


def test_what_was_entered_a_little_wrong_is_corrected(book):
    book.adopt({}, [Order(d("2027-01-01"), "huf", "HUF A", "buy", "F1",
                          D("100005"), 1)], 1)
    order = book.orders()[0].id
    book.record(Entry(BUY, d("2027-01-04"), "huf", "HUF A", 1, "F1",
                      D("1001.2"), D("99.88"), D("5"), order_id=order))
    s = statement.from_cas(cas(FUND))
    found = look(book, s)
    assert [f.kind for f in found] == [statement.DIFFERENT, statement.NEW]
    assert "dated 04 Jan 2027, 1,001.2000 units, NAV 99.88" in found[0].text
    statement.enter(book, found)
    from swp_planner.book.ledger import in_force
    first = in_force(book.entries())[0]
    assert (first.on, first.units, first.order_id) == (
        d("2027-01-05"), 1000, order)
    assert len(book.entries()) == 4                     # with the reversal
    assert book.orders()[0].done


def test_a_purchase_is_corrected_though_some_was_sold_that_day(book):
    a = Entry(BUY, d("2027-01-05"), "huf", "HUF A", 1, "F1", D(990), D(101), D(5))
    book.record(a, replace(a, kind=SELL, units=D(10), stamp=D(0)))
    found = look(book, statement.from_cas(cas(FUND)))
    assert found[0].kind == statement.DIFFERENT
    statement.enter(book, found[:1])
    h, = position(book.entries()).holdings.values()
    assert h.units == 990


def test_a_new_one_fills_its_order(book):
    book.adopt({}, [Order(d("2027-01-01"), "huf", "HUF A", "reinvest", "F1",
                          D("100005"), 1)], 1)
    found = look(book, statement.from_cas(cas(FUND)))
    assert found[0].text == "In the To Do list" and found[0].new.reinvested
    statement.enter(book, found)
    assert book.orders()[0].done


def test_all_or_nothing(book):
    s = statement.from_cas(cas(FUND))
    found = look(book, s)
    with pytest.raises(LedgerError):                    # only the sale
        statement.enter(book, found[1:])
    assert not book.entries()


def test_two_purchases_close_together_are_not_mixed_up(book):
    fund = (*FUND[:5], [
        t("2027-01-05", "PURCHASE", D("1000"), D("10"), D("100")),
        t("2027-01-07", "PURCHASE", D("1000"), D("10"), D("100"))])
    s = statement.from_cas(cas(fund))
    book.record(Entry(BUY, d("2027-01-07"), "huf", "HUF A", 1, "F1", D(10),
                      D(100)))
    assert [(f.kind, f.new.on.day) for f in look(book, s)] == [
        (statement.NEW, 5), (statement.SAME, 7)]


def test_a_change_is_kept_and_can_be_reversed(book):
    book.record(entry(BUY, "2027-01-05", "100", "50"))
    i, = book.record(entry(CHANGE, "2027-02-01", "100", "1", to_code=2,
                           to_fund="F2", to_units=D("200")))
    (key, h), = position(book.entries()).holdings.items()
    assert key[2] == 2 and h.units == 200
    book.reverse(i)
    (key, h), = position(book.entries()).holdings.items()
    assert key[2] == 1 and h.units == 100
    with pytest.raises(LedgerError, match="what the units became"):
        book.record(entry(CHANGE, "2027-02-01", "100", "1"))


def test_the_import_window(book, qtbot, monkeypatch, tmp_path):
    from swp_planner.gui import statement_dialog as gui
    said = []
    for name in ("warning", "information"):
        monkeypatch.setattr(gui.QMessageBox, name, lambda *a: said.append(a[2]))
    w = gui.StatementDialog(book, {1: "Calm"})
    qtbot.addWidget(w)
    w._read()
    assert "Choose a file" in said[-1]
    s = statement.from_cas(cas(FUND))
    w._use(s)
    assert w.places["123/45"][0] == "huf"               # by the holder's name
    w._compare()
    assert w.t_found.rowCount() == 2 and "2 new" in w.l_found.text()
    w.t_found.item(1, 0).setCheckState(gui.Qt.CheckState.Unchecked)
    w._enter()
    assert "1 transaction(s)" in said[-1] and w.done == 1
    assert "Units held that differ" in w.l_found.text()
    w._enter()
    assert "The units held agree" in w.l_found.text()
    assert {e.fund for e in book.entries()} == {"Calm"}
    # The same folio finds its way back to the account
    w._use(s)
    assert w.places["123/45"][1] == book.entries()[0].account
    c = gui.ChangeDialog(book, {"Calm": 1, "Other": 2})
    qtbot.addWidget(c)
    c.w_units.setText("9,000")
    c._save()
    h, = position(book.entries()).holdings.values()
    assert h.units == 9000 and book.entries()[-1].kind == CHANGE


# ── what has changed ─────────────────────────────────────────────────────────

def test_falls():
    days = [(None, x) for x in (100, 90, 120, 114, 96, 102)]
    now, worst = fund_check.falls(days)
    assert now == pytest.approx(1 - 102 / 120) and worst == pytest.approx(.1)
    assert fund_check.falls(days[:3]) == (0, pytest.approx(.1))


def test_what_is_said_about_funds(book):
    from swp_planner.core.models import AllocationChunk, FundEntry, default_state
    from swp_planner.ingest.nav_store import apply_schema
    apply_schema(book.conn)
    with book.conn, book.conn.cursor() as cur:
        cur.execute("""
            INSERT INTO india.nav_load (from_date, to_date, rows_received,
                rows_changed, rows_unreadable)
            VALUES ('2027-01-01', '2027-03-30', 1, 1, 0);
            INSERT INTO india.nav_scheme (scheme_code, name, kind, first_date,
                last_date) VALUES (1, 'a', 'direct', '2020-01-01', '2027-03-30'),
                (2, 'b', 'direct', '2020-01-01', '2027-02-10');
            INSERT INTO india.nav_adjustment VALUES (1, '2027-02-01', 0.1, 1);
            INSERT INTO india.nav_adjusted VALUES
                (1, '2027-01-01', 10, 'direct'), (1, '2027-01-02', 9, 'direct'),
                (1, '2027-01-03', 11, 'direct'), (1, '2027-03-30', 8, 'direct')
            """)
    s = default_state()
    f = FundEntry("F1", "debt", 100.0, amfi_fund_type="Debt Scheme - Gilt Fund")
    s.allocation_chunks = [AllocationChunk(1, 30, [f])]
    book.adopt(s.to_dict(), [], 1)
    book.record(entry(BUY, "2027-01-05", "10", "10"),
                entry(BUY, "2027-01-05", "10", "10", 2))

    def said():
        return [(w.fund, w.serious, w.text) for w in fund_check.check(
            book, s, {"F1": 1}, {"F1": "Equity Scheme - Flexi Cap Fund"})]
    got = said()
    for n, (fund, serious, words) in enumerate((
            ("F1", True, "changed to 0.1 times"),
            ("F1", True, "27.3% below its peak. Its deepest fall before was 10.0%"),
            ("F1", True, "Flexi Cap Fund, and is taxed differently"),
            ("F2", True, "No NAV since 10 Feb 2027"),
            ("F2", False, "no longer among the funds"),
            ("F2", False, "not in the option's mix"))):
        assert got[n][:2] == (fund, serious) and words in got[n][2], got[n]
    assert len(got) == 6
    book.record(entry(CHANGE, "2027-02-02", "10", "1", to_code=1, to_fund="F1",
                      to_units=D(100)))
    assert "times" not in str(said())
