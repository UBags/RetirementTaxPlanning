# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""store.py -- the ledger and the adopted plans in PostgreSQL.

A Book is one user's real record or one of their test books. Everything goes
through Book.today: nothing here, or in what is built on it, asks the computer
for the date, so a test book can be taken years ahead.
"""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from swp_planner.book import ledger
from swp_planner.book.ledger import BUY, CHANGE, REVERSAL, SELL, Entry, LedgerError
from swp_planner.book.market import Event
from swp_planner.book.receipts import Receipt, check, in_force
from swp_planner.core.models import OtherIncome
from swp_planner.paths import DB_DIR

SCHEMA_FILE = DB_DIR / "book_schema.sql"
#: An order counts as done when this much of its amount has been recorded:
#: units are rounded, and the NAV is not known when the order is placed.
DONE = Decimal("0.98")


class BookError(RuntimeError):
    """The database cannot be used. The text is for the user."""


@dataclass(frozen=True)
class Order:
    due: dt.date                        # the first of its month
    purse: str
    account: str
    #: buy, sell, reinvest (buy with the proceeds of another order), or
    #: emergency (sell for more than the planned income)
    action: str
    fund: str
    amount: Decimal                     # rupees
    code: Optional[int] = None
    id: Optional[int] = None
    recorded: Decimal = Decimal(0)

    @property
    def kind(self) -> str:
        return SELL if self.action in (SELL, "emergency") else BUY

    @property
    def left(self) -> Decimal:
        return max(Decimal(0), self.amount - self.recorded)

    @property
    def done(self) -> bool:
        return self.recorded >= self.amount * DONE


@dataclass(frozen=True)
class Plan:
    id: int
    made_on: dt.date
    option: int
    note: str
    saved: dt.datetime                  # by the clock, also in a test book


def connect(dsn: str = None):
    """A connection with the tables in place."""
    from swp_planner.ingest.nav_store import default_dsn
    try:
        import psycopg2
    except ImportError as exc:
        raise BookError("psycopg2 is not installed, so the record of your "
                        "investments cannot be opened.") from exc
    try:
        conn = psycopg2.connect(dsn or default_dsn(), connect_timeout=10)
        with conn, conn.cursor() as cur:
            cur.execute(SCHEMA_FILE.read_text(encoding="utf-8"))
    except psycopg2.Error as exc:
        raise BookError("The record of your investments is kept in "
                        f"PostgreSQL, which cannot be used:\n{exc}") from exc
    return conn


def books(conn, owner: str) -> List["Book"]:
    """The real one first; it is made when there is none."""
    with conn, conn.cursor() as cur:
        cur.execute("INSERT INTO book.portfolio (owner, name, is_test) VALUES "
                    "(%s, '', FALSE) ON CONFLICT DO NOTHING", (owner,))
        cur.execute("SELECT portfolio_id, name FROM book.portfolio "
                    "WHERE owner = %s ORDER BY is_test, name", (owner,))
        return [Book(conn, *row) for row in cur.fetchall()]


def new_test_book(conn, owner: str, name: str, as_of: dt.date) -> "Book":
    import psycopg2
    name = name.strip()
    if not name:
        raise LedgerError("Give the test book a name.")
    try:
        with conn, conn.cursor() as cur:
            cur.execute("INSERT INTO book.portfolio (owner, name, is_test, "
                        "as_of) VALUES (%s, %s, TRUE, %s) RETURNING portfolio_id",
                        (owner, name, as_of))
            return Book(conn, cur.fetchone()[0], name)
    except psycopg2.errors.UniqueViolation:
        raise LedgerError(f"There is a test book called {name}.") from None


_TXN = ("txn_id, kind, txn_date, purse, account, scheme_code, fund_name, units, "
        "nav, stamp_duty, exit_load, stt, order_id, reverses, note, "
        # Orders say so too: the column is newer than some entries
        "reinvested OR EXISTS (SELECT 1 FROM book.plan_order o WHERE "
        "o.order_id = txn.order_id AND o.action = 'reinvest'), "
        "emergency OR EXISTS (SELECT 1 FROM book.plan_order o WHERE "
        "o.order_id = txn.order_id AND o.action = 'emergency'), posted_at, "
        "to_code, to_fund, to_units")


@dataclass
class TaxYear:
    """What was entered for a tax year, for each purse."""
    income: Dict[str, OtherIncome]      # Rs lakh, the whole tax year
    #: Rs lakh: tax deducted at source, and advance tax paid
    tds: Dict[str, float]
    advance: Dict[str, float]
    closed: bool = False
    result: Dict[str, dict] = None      # what it came to, when closed


class Book:
    def __init__(self, conn, id: int, name: str):
        self.conn, self.id, self.name = conn, id, name

    @property
    def is_test(self) -> bool:
        return self.name != ""

    def _all(self, sql, *params):
        with self.conn, self.conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    # ── the date ────────────────────────────────────────────────────────────
    @property
    def today(self) -> dt.date:
        if not self.is_test:
            return dt.date.today()
        return self._all("SELECT as_of FROM book.portfolio WHERE "
                         "portfolio_id = %s", self.id)[0][0]

    def move_to(self, day: dt.date) -> None:
        if not self.is_test:
            raise LedgerError("Only a test book's date can be moved.")
        with self.conn, self.conn.cursor() as cur:
            self._lock(cur)
            cur.execute("SELECT greatest((SELECT max(txn_date) FROM book.txn "
                        "WHERE portfolio_id = %s), (SELECT max(made_on) FROM "
                        "book.plan WHERE portfolio_id = %s))", (self.id, self.id))
            last = cur.fetchone()[0]
            if last and day < last:
                raise LedgerError(f"This book has entries up to {last:%d %b %Y}, "
                                  "so its date cannot be before that.")
            cur.execute("UPDATE book.portfolio SET as_of = %s WHERE "
                        "portfolio_id = %s", (day, self.id))

    def market(self) -> List[Event]:
        """What happens to this test book's prices, other than as planned."""
        return [Event(**e) for e in self._all(
            "SELECT market FROM book.portfolio WHERE portfolio_id = %s",
            self.id)[0][0]]

    def add_event(self, event: Event) -> None:
        if not self.is_test:
            raise LedgerError("Only a test book has a market of its own.")
        with self.conn, self.conn.cursor() as cur:
            cur.execute("UPDATE book.portfolio SET market = market || %s::jsonb "
                        "WHERE portfolio_id = %s",
                        (json.dumps([asdict(event)]), self.id))

    def delete(self) -> None:
        if not self.is_test:
            raise LedgerError("Only a test book can be deleted.")
        with self.conn, self.conn.cursor() as cur:
            cur.execute("DELETE FROM book.portfolio WHERE portfolio_id = %s "
                        "AND is_test", (self.id,))

    def _lock(self, cur) -> None:
        """One writer at a time, so that two sales cannot both see the units."""
        cur.execute("SELECT 1 FROM book.portfolio WHERE portfolio_id = %s "
                    "FOR UPDATE", (self.id,))

    # ── what was done ───────────────────────────────────────────────────────
    def _entries(self, cur) -> List[Entry]:
        cur.execute(f"SELECT {_TXN} FROM book.txn WHERE portfolio_id = %s "
                    "ORDER BY txn_id", (self.id,))
        return [Entry(kind, on, purse, account, code, fund, units, nav, stamp,
                      load, stt, order, reverses, note, again, urgent, *to, id,
                      posted)
                for (id, kind, on, purse, account, code, fund, units, nav,
                     stamp, load, stt, order, reverses, note, again, urgent,
                     posted, *to)
                in cur.fetchall()]

    def entries(self) -> List[Entry]:
        with self.conn, self.conn.cursor() as cur:
            return self._entries(cur)

    # ── tax years ───────────────────────────────────────────────────────────
    def tax_years(self) -> Dict[int, TaxYear]:
        """{year in which it begins: what was last entered for it}"""
        return {y: TaxYear({p: OtherIncome(**v) for p, v in e["income"].items()},
                           e["tds"], e["advance"], closed, e.get("result"))
                for y, e, closed in self._all(
                    "SELECT DISTINCT ON (tax_year) tax_year, entered, closed "
                    "FROM book.tax_year WHERE portfolio_id = %s "
                    "ORDER BY tax_year, entry_id DESC", self.id)}

    def keep_tax_year(self, year: int, t: TaxYear) -> None:
        """Earlier versions stay on record."""
        today = self.today
        if t.closed and today <= dt.date(year + 1, 3, 31):
            raise LedgerError(f"The tax year {year}-{(year + 1) % 100:02d} ends "
                              f"on 31 Mar {year + 1}. Close it after that.")
        with self.conn, self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO book.tax_year (portfolio_id, tax_year, entered_on, "
                "entered, closed) VALUES (%s, %s, %s, %s, %s)",
                (self.id, year, today, json.dumps(dict(
                    income={p: asdict(v) for p, v in t.income.items()},
                    tds=t.tds, advance=t.advance, result=t.result)), t.closed))

    # ── unplanned income ────────────────────────────────────────────────────
    def receipts(self) -> List[Receipt]:
        """Those in force, in order of date."""
        return in_force(Receipt(*row) for row in self._all(
            "SELECT received_on, purse, kind, amount, expenses, presumed, tds, "
            "invest, months, note, reverses, receipt_id, saved_at FROM "
            "book.receipt WHERE portfolio_id = %s", self.id))

    def add_receipt(self, r: Receipt) -> None:
        check(r)
        if r.on > self.today:
            raise LedgerError(f"{r.on:%d %b %Y} has not come yet. Enter it when "
                              "the money is there.")
        self._not_closed(r.on)
        self._insert_receipt(r)

    def reverse_receipt(self, receipt_id: int) -> None:
        r = next((r for r in self.receipts() if r.id == receipt_id), None)
        if r is None:
            raise LedgerError("This entry is not in force any more.")
        self._not_closed(r.on)
        self._insert_receipt(replace(r, reverses=r.id))

    def _insert_receipt(self, r: Receipt) -> None:
        with self.conn, self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO book.receipt (portfolio_id, received_on, purse, "
                "kind, amount, expenses, presumed, tds, invest, months, note, "
                f"reverses) VALUES ({', '.join(['%s'] * 12)})",
                (self.id, r.on, r.purse, r.kind, r.amount, r.expenses,
                 r.presumed, r.tds, r.invest, r.months, r.note, r.reverses))

    def _not_closed(self, *days: dt.date) -> None:
        shut = {y for y, t in self.tax_years().items() if t.closed}
        for d in days:
            y = ledger.tax_year(d)
            if y in shut:
                raise LedgerError(
                    f"{d:%d %b %Y} is in the tax year {y}-{(y + 1) % 100:02d}, "
                    "which is closed. Open it again under Tax Year first.")

    def record(self, *new: Entry) -> List[int]:
        """Add these, all or none. LedgerError if they cannot have happened."""
        self._not_closed(*(e.on for e in new))
        today = self.today
        with self.conn, self.conn.cursor() as cur:
            self._lock(cur)
            ids = [self._add(cur, e, today) for e in new]
            ledger.position(self._entries(cur))         # raises; nothing kept
        return ids

    def record_statement(self, wrong: List[int], new: List[Entry]) -> None:
        """Take back `wrong` and add `new`, all or none."""
        self._not_closed(*(e.on for e in new),
                         *(e.on for e in self.entries() if e.id in wrong))
        today = self.today
        with self.conn, self.conn.cursor() as cur:
            self._lock(cur)
            for i in wrong:
                self._take_back(cur, i, "the statement differs")
            for e in new:
                self._add(cur, e, today)
            ledger.position(self._entries(cur))

    def _add(self, cur, e: Entry, today: dt.date) -> int:
        if e.on > today:
            raise LedgerError(f"{e.on:%d %b %Y} is after {today:%d %b %Y}, the "
                              "date of this book.")
        if e.kind not in (BUY, SELL, CHANGE):
            raise LedgerError(f"Not a purchase or a sale: {e.kind}")
        if e.kind == CHANGE and not (e.to_code and e.to_units
                                     and e.to_units > 0):
            raise LedgerError("Enter what the units became.")
        if e.units <= 0 or e.nav <= 0:
            raise LedgerError("Units and NAV must be more than 0.")
        return self._insert(cur, e)

    def _insert(self, cur, e: Entry) -> int:
        cur.execute(
            "INSERT INTO book.txn (portfolio_id, kind, txn_date, purse, account, "
            "scheme_code, fund_name, units, nav, stamp_duty, exit_load, stt, "
            "order_id, reverses, note, reinvested, emergency, to_code, to_fund, "
            f"to_units) VALUES ({', '.join(['%s'] * 20)}) RETURNING txn_id",
            (self.id, e.kind, e.on, e.purse, e.account.strip(), e.code, e.fund,
             e.units, e.nav, e.stamp, e.load, e.stt, e.order_id, e.reverses,
             e.note, e.reinvested, e.emergency, e.to_code, e.to_fund,
             e.to_units))
        return cur.fetchone()[0]

    def reverse(self, txn_id: int, note: str = "") -> int:
        self._not_closed(*(e.on for e in self.entries() if e.id == txn_id))
        with self.conn, self.conn.cursor() as cur:
            self._lock(cur)
            new = self._take_back(cur, txn_id, note)
            try:
                ledger.position(self._entries(cur))
            except LedgerError as exc:
                raise LedgerError("Units of this purchase have been sold "
                                  "since. Reverse that sale first.\n\n"
                                  f"({exc})") from None
        return new

    def _take_back(self, cur, txn_id: int, note: str) -> int:
        old = next((e for e in ledger.in_force(self._entries(cur))
                    if e.id == txn_id), None)
        if old is None:
            raise LedgerError("This entry is not in force, so there is "
                              "nothing to reverse.")
        return self._insert(cur, replace(
            old, kind=REVERSAL, reverses=txn_id, note=note, order_id=None))

    # ── what was planned ────────────────────────────────────────────────────
    def adopt(self, state: dict, orders: List[Order], option: int,
              note: str = "", from_holdings: bool = False,
              expected: Dict[str, float] = None) -> int:
        """Keep a plan as the one to follow from today. `from_holdings`: it
        goes on from what this book holds. `expected`: see expected_of()."""
        today = self.today
        if ledger.in_force(self.entries()) and not from_holdings:
            raise LedgerError(
                "This book already has purchases or sales. A plan that does "
                "not start from them would say to buy everything again.")
        with self.conn, self.conn.cursor() as cur:
            cur.execute("INSERT INTO book.plan (portfolio_id, made_on, option_no, "
                        "note, state, expected) VALUES (%s, %s, %s, %s, %s, %s) "
                        "RETURNING plan_id", (
                            self.id, today, option, note,
                            json.dumps(state, default=str),
                            json.dumps(expected or {})))
            plan = cur.fetchone()[0]
            self._insert_orders(cur, plan, orders)
        return plan

    @staticmethod
    def _insert_orders(cur, plan: int, orders: List[Order]) -> None:
        from psycopg2.extras import execute_values
        execute_values(
            cur, "INSERT INTO book.plan_order (plan_id, due_month, purse, "
            "account, action, scheme_code, fund_name, amount) VALUES %s",
            [(plan, o.due, o.purse, o.account, o.action, o.code, o.fund,
              o.amount) for o in orders], page_size=1000)

    def add_orders(self, orders: List[Order]) -> None:
        """More to do, beside what the followed plan has."""
        plans = self.plans()
        if not plans:
            raise LedgerError("Follow a plan first.")
        with self.conn, self.conn.cursor() as cur:
            self._insert_orders(cur, plans[0].id, orders)

    def expected(self, plan_id: int) -> Dict[str, float]:
        return self._all("SELECT expected FROM book.plan WHERE plan_id = %s AND "
                         "portfolio_id = %s", plan_id, self.id)[0][0]

    # ── yearly checks ───────────────────────────────────────────────────────
    def decide(self, suggested: float, chosen: float) -> None:
        today = self.today
        with self.conn, self.conn.cursor() as cur:
            cur.execute("INSERT INTO book.decision (portfolio_id, decided_on, "
                        "suggested, chosen) VALUES (%s, %s, %s, %s)",
                        (self.id, today, suggested, chosen))

    def decisions(self) -> List[Tuple[dt.date, float, float]]:
        """(when, percent suggested, percent chosen), newest first."""
        return [(d, float(s), float(c)) for d, s, c in self._all(
            "SELECT decided_on, suggested, chosen FROM book.decision WHERE "
            "portfolio_id = %s ORDER BY decision_id DESC", self.id)]

    def plans(self) -> List[Plan]:
        """Newest first."""
        return [Plan(*r) for r in self._all(
            "SELECT plan_id, made_on, option_no, note, saved_at FROM book.plan "
            "WHERE portfolio_id = %s ORDER BY plan_id DESC", self.id)]

    def plan_state(self, plan_id: int) -> dict:
        return self._all("SELECT state FROM book.plan WHERE plan_id = %s AND "
                         "portfolio_id = %s", plan_id, self.id)[0][0]

    def orders(self, upto: dt.date = None) -> List[Order]:
        """Those of the latest plan, due in the month of `upto` or before."""
        plans = self.plans()
        if not plans:
            return []
        entries = self.entries()
        done: Dict[int, Decimal] = {}
        for e in ledger.in_force(entries):
            if e.order_id is not None:
                done[e.order_id] = (done.get(e.order_id, Decimal(0))
                                    + e.value + e.stamp)
        rows = self._all(
            "SELECT due_month, purse, account, action, fund_name, amount, "
            "scheme_code, order_id FROM book.plan_order WHERE plan_id = %s AND "
            "due_month <= %s ORDER BY due_month, order_id", plans[0].id,
            upto or dt.date.max)
        return [Order(*r, recorded=done.get(r[-1], Decimal(0))) for r in rows]


def expected_of(personal: list, huf: list) -> Dict[str, float]:
    """The corpus of both purses at the end of each month, Rs lakh."""
    out: Dict[str, float] = {}
    for r in [*personal, *(huf or [])]:
        k = f"{r.calendar_year}-{r.calendar_month:02d}"
        out[k] = round(out.get(k, 0.0) + r.corpus_debt_end + r.corpus_equity_end
                       + r.corpus_other_end, 4)
    return out


def orders_of(personal: list, huf: list, codes: Dict[str, int]) -> List[Order]:
    """The orders in an option's monthly cash flows."""
    out = []
    for rows, purse in ((personal, "personal"), (huf or [], "huf")):
        for r in rows:
            for t in r.trades:
                amount = ledger.paisa(Decimal(repr(t.value)) * 100000)
                if amount > 0:
                    out.append(Order(
                        dt.date(r.calendar_year, r.calendar_month, 1), purse,
                        t.account, t.action.lower(), t.fund_name, amount,
                        codes.get(t.fund_name)))
    return sorted(out, key=lambda o: o.due)
