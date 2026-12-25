# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Investments -> Record of Investments: what the plan says to do, what was
done, and what is held. For the real record or a test book, whose date can be
moved."""
from __future__ import annotations

import csv
import datetime as dt
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, Optional, Tuple

from PySide6.QtCore import QDate, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from swp_planner.book import ledger, store
from swp_planner.book.ledger import BUY, SELL, Entry, LedgerError
from swp_planner.book.navs import Navs
from swp_planner.core.models import AppState

PURSES = {"personal": "Personal", "huf": "HUF"}
KINDS = {BUY: "Buy", SELL: "Sell"}
ACTIONS = KINDS | {"reinvest": "Buy with sale money"}
TITLE = "Record of Investments"


def rupees(x, paise: bool = False) -> str:
    """1234567.8 -> ₹12,34,568"""
    x = Decimal(x)
    whole, _, part = f"{abs(x):.2f}" .partition(".") if paise else (
        f"{abs(x):.0f}", "", "")
    head, tail = whole[:-3], whole[-3:]
    while head:
        tail, head = f"{head[-2:]},{tail}", head[:-2]
    sign = "-" if x < 0 and (whole != "0" or part.strip("0")) else ""
    return f"{sign}₹{tail}" + (f".{part}" if paise else "")


def _number(edit: QLineEdit, what: str, least: Decimal = Decimal(0)) -> Decimal:
    try:
        got = Decimal(edit.text().replace(",", "").replace("₹", "").strip() or "0")
    except InvalidOperation:
        got = None
    if got is None or not got.is_finite() or got < least:
        raise LedgerError(f"{what} is not a number that can be used.")
    return got


def _qdate(d: dt.date) -> QDate:
    return QDate(d.year, d.month, d.day)


def _table(headings) -> QTableWidget:
    t = QTableWidget(0, len(headings))
    t.setHorizontalHeaderLabels(headings)
    t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    t.setAlternatingRowColors(True)
    t.horizontalHeader().setSectionResizeMode(
        QHeaderView.ResizeMode.ResizeToContents)
    t.horizontalHeader().setSectionResizeMode(
        headings.index("Fund"), QHeaderView.ResizeMode.Stretch)
    t.verticalHeader().hide()
    return t


def _fill(t: QTableWidget, rows: list, number_from: int, colours=None) -> None:
    t.setRowCount(len(rows))
    for r, row in enumerate(rows):
        for c, x in enumerate(row):
            item = QTableWidgetItem(str(x))
            if c >= number_from:
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight
                                      | Qt.AlignmentFlag.AlignVCenter)
            if colours and colours[r]:
                item.setForeground(QColor(colours[r]))
            t.setItem(r, c, item)


class RecordDialog(QDialog):
    """One purchase or sale, as on the statement."""

    def __init__(self, book: store.Book, navs: Navs, codes: Dict[str, int],
                 order: Optional[store.Order] = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Record a Transaction")
        self.book, self.navs, self.codes, self.order = book, navs, codes, order
        form = QFormLayout(self)
        self.w_action, self.w_purse = QComboBox(), QComboBox()
        for w, names in ((self.w_action, KINDS), (self.w_purse, PURSES)):
            for key, name in names.items():
                w.addItem(name, key)
        self.w_date = QDateEdit(_qdate(book.today))
        self.w_date.setCalendarPopup(True)
        self.w_date.setDisplayFormat("dd-MMM-yyyy")
        self.w_date.setMaximumDate(_qdate(book.today))
        self.w_account, self.w_fund = QComboBox(), QComboBox()
        for w in (self.w_account, self.w_fund):
            w.setEditable(True)
        held = book.entries()
        self.w_account.addItems(sorted({e.account for e in held}
                                       | ({order.account} if order else set())))
        self.w_fund.addItems(sorted(codes))
        self.w_fund.completer().setFilterMode(Qt.MatchFlag.MatchContains)
        self.w_amount, self.w_nav, self.w_units, self.w_stamp, self.w_load, \
            self.w_stt = (QLineEdit() for _ in range(6))
        self.l_amount, self.l_nav = QLabel(), QLabel()
        self.l_nav.setStyleSheet("color:#555;")
        for name, w in (("Action:", self.w_action), ("Date of the NAV:", self.w_date),
                        ("Purse:", self.w_purse), ("Account:", self.w_account),
                        ("Fund:", self.w_fund)):
            form.addRow(name, w)
        form.addRow(self.l_amount, self.w_amount)
        form.addRow("NAV:", self.w_nav)
        form.addRow("", self.l_nav)
        form.addRow("Units:", self.w_units)
        form.addRow("Stamp duty (₹):", self.w_stamp)
        form.addRow("Exit load (₹):", self.w_load)
        form.addRow("STT (₹):", self.w_stt)
        self.w_again = QCheckBox("Bought with money from a sale")
        self.w_again.setToolTip("Not ticked: new money, as in the Investment "
                                "Schedule")
        form.addRow("", self.w_again)
        note = QLabel("NAV, units and stamp duty are worked out for you. Change "
                      "them to match your statement: fund houses round units "
                      "differently.")
        note.setWordWrap(True)
        form.addRow(note)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Save
                               | QDialogButtonBox.StandardButton.Cancel)
        box.accepted.connect(self._save)
        box.rejected.connect(self.reject)
        form.addRow(box)
        if order:
            self.w_action.setCurrentIndex(self.w_action.findData(order.kind))
            self.w_purse.setCurrentIndex(self.w_purse.findData(order.purse))
            self.w_account.setCurrentText(order.account)
            self.w_fund.setCurrentText(order.fund)
            self.w_amount.setText(str(order.left))
            self.w_again.setChecked(order.action == "reinvest")
            for w in (self.w_action, self.w_purse, self.w_fund, self.w_again):
                w.setEnabled(False)     # else it is not this order
        else:
            self.w_fund.setCurrentIndex(-1)
        self.w_action.currentIndexChanged.connect(self._price)
        self.w_date.dateChanged.connect(self._price)
        self.w_fund.currentTextChanged.connect(self._price)
        self.w_amount.textEdited.connect(self._work_out)
        self.w_nav.textEdited.connect(self._work_out)
        self._price()

    @property
    def action(self) -> str:
        return self.w_action.currentData()

    def _code(self) -> Optional[int]:
        name = self.w_fund.currentText().strip()
        if self.order and self.order.code and name == self.order.fund:
            return self.order.code
        return self.codes.get(name)

    def _price(self, *_):
        """The NAV of this fund on this date."""
        self.l_amount.setText("Amount paid (₹):" if self.action == BUY
                              else "Value sold (₹):")
        self.w_stamp.setEnabled(self.action == BUY)
        for w in (self.w_load, self.w_stt):
            w.setEnabled(self.action == SELL)
        if not self.order:
            self.w_again.setEnabled(self.action == BUY)
        day = self.w_date.date().toPython()
        fund = self.w_fund.currentText().strip()
        got = self.navs.on(self._code(), fund, day) if fund else None
        self.w_nav.setText(str(got[1]) if got else "")
        self.l_nav.setText(
            "" if not fund else
            "Not known: enter it from your statement." if got is None else
            f"NAV of {got[0]:%d %b %Y}" + (
                "" if got[0] == day else
                ". There is none for the date above: check the date"))
        self._work_out()

    def _work_out(self, *_):
        try:
            amount = _number(self.w_amount, "Amount")
            nav = _number(self.w_nav, "NAV")
        except LedgerError:
            return
        if amount <= 0 or nav <= 0:
            self.w_units.clear()
            return
        if self.action == BUY:
            units, stamp = ledger.purchase(amount, nav)
        else:
            units = (amount / nav).quantize(ledger.UNIT)
            stamp = Decimal(0)
        self.w_units.setText(str(units))
        self.w_stamp.setText(str(stamp))

    def entry(self) -> Entry:
        fund, code = self.w_fund.currentText().strip(), self._code()
        if code is None:
            raise LedgerError("Choose a fund from the list.")
        account = self.w_account.currentText().strip()
        if not account:
            raise LedgerError("Enter the account.")
        units = _number(self.w_units, "Units", Decimal("0.0001"))
        nav = _number(self.w_nav, "NAV", Decimal("0.0001"))
        stamp, load, stt = (_number(w, n) if w.isEnabled() else Decimal(0)
                            for w, n in ((self.w_stamp, "Stamp duty"),
                                         (self.w_load, "Exit load"),
                                         (self.w_stt, "STT")))
        amount = _number(self.w_amount, "Amount")
        value = units * nav + stamp
        if amount and abs(value - amount) > max(Decimal(10), amount / 1000):
            raise LedgerError(
                f"{units} units at {nav} come to {rupees(value)}, not "
                f"{rupees(amount)}. Correct whichever is wrong.")
        return Entry(self.action, self.w_date.date().toPython(),
                     self.w_purse.currentData(), account, code, fund, units, nav,
                     stamp, load, stt, self.order.id if self.order else None,
                     reinvested=self.action == BUY and self.w_again.isChecked())

    def _save(self):
        try:
            self.book.record(self.entry())
        except LedgerError as exc:
            QMessageBox.warning(self, "Not Recorded", str(exc))
            return
        self.accept()


class BookDialog(QDialog):
    def __init__(self, conn, owner: str, state: AppState, option: int,
                 results, metrics: Path, parent=None):
        """`results`: the cash flows of the option on screen, None unless they
        are up to date."""
        super().__init__(parent)
        self.setWindowTitle(TITLE)
        self.resize(1100, 640)
        self.conn, self.owner = conn, owner
        self.state, self.option, self.results = state, option, results
        self.metrics = metrics
        self.codes, self.types = self._codes(metrics)

        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self.w_book = QComboBox()
        self.w_book.currentIndexChanged.connect(self._refresh)
        self.b_new = QPushButton("New Test Book...")
        self.b_new.clicked.connect(self._new_test)
        self.b_delete = QPushButton("Delete Test Book")
        self.b_delete.clicked.connect(self._delete_test)
        self.l_date = QLabel()
        self.b_date = QPushButton("Move Date...")
        self.b_date.clicked.connect(self._move)
        for w in (QLabel("Book:"), self.w_book, self.b_new, self.b_delete):
            top.addWidget(w)
        top.addStretch()
        top.addWidget(self.l_date)
        top.addWidget(self.b_date)
        layout.addLayout(top)
        self.l_plan = QLabel()
        self.l_plan.setWordWrap(True)
        self.b_plan = QPushButton(f"Follow Option {option}'s Plan")
        self.b_plan.clicked.connect(self._adopt)
        row = QHBoxLayout()
        row.addWidget(self.l_plan, 1)
        row.addWidget(self.b_plan)
        layout.addLayout(row)

        self.tabs = QTabWidget()
        self.t_do = _table(["Month", "Purse", "Account", "Action", "Fund",
                            "Planned", "Recorded"])
        self.t_held = _table(["Purse", "Account", "Fund", "Units", "Cost", "NAV",
                              "Value", "Gain", "Oldest units"])
        self.t_txn = _table(["No.", "Date", "Purse", "Account", "Action", "Fund",
                             "Units", "NAV", "Value", "Charges", "Cash"])
        self.l_held, self.l_do = QLabel(), QLabel()
        self.b_record = QPushButton("Record Selected...")
        self.b_record.clicked.connect(self._record_selected)
        self.b_all = QPushButton("Do Everything Due")
        self.b_all.setToolTip("Test books only: records every order due as "
                              "planned, at the NAV of the book's date.")
        self.b_all.clicked.connect(self._do_all)
        b_other = QPushButton("Record Something Else...")
        b_other.clicked.connect(lambda: self._record(None))
        self.b_reverse = QPushButton("Reverse Selected")
        self.b_reverse.setToolTip("Entries are never changed. Reverse a wrong "
                                  "one, and enter it again.")
        self.b_reverse.clicked.connect(self._reverse)
        for name, table, label, buttons in (
                ("To Do", self.t_do, self.l_do,
                 (self.b_record, self.b_all, b_other)),
                ("Holdings", self.t_held, self.l_held, ()),
                ("Transactions", self.t_txn, None, (self.b_reverse,))):
            page = QWidget()
            col = QVBoxLayout(page)
            if label:
                label.setWordWrap(True)
                col.addWidget(label)
            col.addWidget(table)
            line = QHBoxLayout()
            for b in buttons:
                line.addWidget(b)
            line.addStretch()
            col.addLayout(line)
            self.tabs.addTab(page, name)
        layout.addWidget(self.tabs)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        box.rejected.connect(self.reject)
        layout.addWidget(box)
        self._load_books()

    @staticmethod
    def _codes(metrics: Path) -> Tuple[Dict[str, int], Dict[str, str]]:
        """{fund: AMFI code}, {fund: AMFI type}"""
        try:
            with open(metrics, encoding="utf-8-sig", newline="") as f:
                rows = [r for r in csv.DictReader(f)
                        if (r.get("AMFI Code") or "").strip()]
            return ({r["Fund Name"].strip(): int(float(r["AMFI Code"]))
                     for r in rows},
                    {r["Fund Name"].strip(): r.get("Fund Type") or ""
                     for r in rows})
        except (OSError, KeyError, ValueError):
            return {}, {}

    # ── which book ──────────────────────────────────────────────────────────
    def _load_books(self, show: int = None):
        self.books = store.books(self.conn, self.owner)
        self.w_book.blockSignals(True)
        self.w_book.clear()
        for b in self.books:
            self.w_book.addItem(f"Test: {b.name}" if b.is_test
                                else "My investments", b.id)
        self.w_book.setCurrentIndex(max(0, self.w_book.findData(show)))
        self.w_book.blockSignals(False)
        self._refresh()

    @property
    def book(self) -> store.Book:
        return self.books[self.w_book.currentIndex()]

    def _new_test(self):
        name, ok = QInputDialog.getText(
            self, "New Test Book", "Name. Nothing in a test book touches your "
            "real record:")
        if not ok:
            return
        try:
            b = store.new_test_book(self.conn, self.owner, name,
                                    self.state.investment_date)
        except LedgerError as exc:
            QMessageBox.warning(self, TITLE, str(exc))
            return
        self._load_books(b.id)

    def _delete_test(self):
        if QMessageBox.question(
                self, "Delete Test Book", f"Delete the test book "
                f"{self.book.name}, with everything in it? This cannot be "
                "undone.") == QMessageBox.StandardButton.Yes:
            self.book.delete()
            self._load_books()

    def _move(self):
        d = QDialog(self)
        d.setWindowTitle("Move Date")
        form = QFormLayout(d)
        w = QDateEdit(_qdate(self.book.today))
        w.setCalendarPopup(True)
        w.setDisplayFormat("dd-MMM-yyyy")
        form.addRow("Date in this test book:", w)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                               | QDialogButtonBox.StandardButton.Cancel)
        box.accepted.connect(d.accept)
        box.rejected.connect(d.reject)
        form.addRow(box)
        if d.exec():
            self._try(lambda: self.book.move_to(w.date().toPython()))

    def _try(self, do, advice: str = "") -> bool:
        try:
            do()
        except LedgerError as exc:
            QMessageBox.warning(self, TITLE, f"{exc}\n\n{advice}".strip())
            return False
        finally:
            self._refresh()
        return True

    # ── what it shows ───────────────────────────────────────────────────────
    def _refresh(self, *_):
        b, today = self.book, self.book.today
        test = b.is_test
        for w in (self.b_delete, self.b_date, self.b_all):
            w.setVisible(test)
        self.l_date.setText(f"<b>{today:%d %b %Y}</b>" + (
            "  <span style='color:#b9770e'>(test date)</span>" if test else ""))
        plans = b.plans()
        entries = b.entries()
        self.navs = Navs(self.conn, [
            AppState.from_dict(b.plan_state(p.id)) for p in plans[::-1]
            ] if test else [])
        self.l_plan.setText(
            f"Following Option {plans[0].option}'s plan, saved "
            f"{plans[0].made_on:%d %b %Y}."
            + (f" {plans[0].note}" if plans[0].note else "") if plans else
            "No plan is being followed yet. Following one keeps a copy of it "
            "here, and lists what to buy and sell each month.")
        started = bool(ledger.in_force(entries))
        self.started = started
        self.b_plan.setText("Plan Again from Holdings..." if started else
                            f"Follow Option {self.option}'s Plan")
        self.b_plan.setEnabled(started or bool(self.results))
        self.b_plan.setToolTip(
            f"Plans the rest from what is held today, with Option {self.option} "
            "as it now stands:\nits income requirement, investment schedule, "
            "other income and funds.\nChange those in the main window first." if
            started else "" if self.results else
            "Run Calculations for this option first.")

        self.orders = [o for o in b.orders(today) if not o.done]
        _fill(self.t_do, [
            (f"{o.due:%b %Y}", PURSES[o.purse], o.account, ACTIONS[o.action],
             o.fund, rupees(o.amount), rupees(o.recorded)) for o in self.orders],
            5, [("#c0392b" if (o.due.year, o.due.month)
                 < (today.year, today.month) else None) for o in self.orders])
        late = sum((o.due.year, o.due.month) < (today.year, today.month)
                   for o in self.orders)
        upcoming = [o.due for o in b.orders() if o.due > today] if plans else []
        self.l_do.setText(
            (f"{len(self.orders)} to do" + (f", {late} from earlier months"
                                            if late else "") + "."
             if self.orders else "Nothing to do now.")
            + (f" Next: {min(upcoming):%b %Y}." if upcoming else ""))
        self.b_record.setEnabled(bool(self.orders))
        self.b_all.setEnabled(bool(self.orders))

        held = ledger.position(entries)
        rows, value, cost, unknown = [], Decimal(0), Decimal(0), 0
        for (purse, account, code), h in sorted(
                held.holdings.items(), key=lambda x: (x[0][0] == "huf", x[0][1],
                                                      x[1].fund)):
            got = self.navs.on(code, h.fund, today)
            worth = h.units * got[1] if got else None
            cost += h.cost
            if worth is None:
                unknown += 1
            else:
                value += worth
            rows.append((PURSES[purse], account, h.fund, f"{h.units:,.4f}",
                         rupees(h.cost), got[1] if got else "not known",
                         rupees(worth) if got else "",
                         rupees(worth - h.cost) if got else "",
                         f"{h.lots[0].on:%d %b %Y}"))
        _fill(self.t_held, rows, 3)
        gains = ledger.gains_by_year(held.sales)
        self.l_held.setText(
            (f"Cost {rupees(cost)}" + (
                f", value {rupees(value)}, gain {rupees(value - cost)}."
                if not unknown else
                f". The NAV of {unknown} fund(s) is not known, so there is no "
                "total value.") if rows else "Nothing is held.")
            + "".join(f"<br>Gains from sales in {y}-{(y + 1) % 100:02d}, "
                      f"{PURSES[p]}: {rupees(g)}"
                      for (y, p), g in sorted(gains.items())))

        gone = {e.reverses: e.id for e in entries if e.reverses}
        self.txns = sorted(entries, key=lambda e: (e.on, e.id), reverse=True)
        _fill(self.t_txn, [
            (e.id, f"{e.on:%d %b %Y}", PURSES[e.purse], e.account,
             KINDS.get(e.kind, f"Reverses no. {e.reverses}")
             + (f" (reversed by no. {gone[e.id]})" if e.id in gone else ""),
             e.fund, f"{e.units:,.4f}", e.nav, rupees(e.value, True),
             rupees(e.stamp + e.load + e.stt, True),
             rupees(e.cash, True) if e.kind in KINDS else "")
            for e in self.txns], 6,
            ["#999999" if e.id in gone or e.reverses else None
             for e in self.txns])
        self.b_reverse.setEnabled(bool(entries))

    # ── what it does ────────────────────────────────────────────────────────
    def _plan_again(self):
        from swp_planner.book.replan import plan_again
        made = dt.date.fromtimestamp(self.metrics.stat().st_mtime) \
            if self.metrics.exists() else None
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            new = plan_again(self.book, self.state, self.codes, self.types,
                             self.metrics if made else None, made)
        except LedgerError as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, TITLE, str(exc))
            return
        QApplication.restoreOverrideCursor()
        text = [f"From the {rupees(new.held * 100000)} held today:", ""]
        if new.short:
            y, short = next(iter(sorted(new.short.items())))
            text += [f"⚠ Your income is not fully met in {len(new.short)} "
                     f"year(s). The first is {y}-{(y + 1) % 100:02d}, short by "
                     f"{rupees(short * 100000)}."]
        else:
            text += ["Your income is fully met in every year of the plan."]
        text += [f"Left at the end: {rupees(new.left * 100000)}.",
                 f"Tax for this tax year: {rupees(new.tax_now * 100000)}."]
        if new.not_invested > 0.01 * max(new.held, 1):
            text += ["", f"{rupees(new.not_invested * 100000)} that the "
                     "Investment Schedule has before this month was not invested, "
                     "and is not counted. If it is still to come, change its "
                     "month there."]
        if new.leaving:
            text += ["", "Held, but no longer in the option's funds, so they are "
                     "sold over time: " + ", ".join(new.leaving) + "."]
        text += ["", f"Follow this plan from now on? It lists {len(new.orders):,} "
                 "purchases and sales, and replaces what is still to do. The old "
                 "plan stays on record."]
        if QMessageBox.question(self, "Plan Again", "\n".join(text)
                                ) == QMessageBox.StandardButton.Yes:
            self._try(lambda: self.book.adopt(
                self.state.to_dict(), new.orders, self.option,
                f"Made from the {rupees(new.held * 100000)} held then; leaves "
                f"{rupees(new.left * 100000)}.", from_holdings=True))

    def _adopt(self):
        if self.started:
            self._plan_again()
            return
        if self.book.plans() and QMessageBox.question(
                self, TITLE, f"Follow Option {self.option}'s plan instead of the "
                "one followed now? Nothing has been bought yet. The old plan "
                "stays on record.") != QMessageBox.StandardButton.Yes:
            return
        orders = store.orders_of(self.results[0], self.results[2], self.codes)
        lost = sorted({o.fund for o in orders if o.code is None})
        if lost:
            QMessageBox.warning(
                self, TITLE, "The fund metrics file has no AMFI code for these "
                "funds, so purchases of them could not be recorded:\n\n"
                + "\n".join(lost[:10]))
            return
        self._try(lambda: self.book.adopt(self.state.to_dict(), orders,
                                          self.option))

    def _record(self, order: Optional[store.Order]) -> bool:
        done = bool(RecordDialog(self.book, self.navs, self.codes, order,
                                 self).exec())
        self._refresh()
        return done

    def _record_selected(self):
        rows = sorted({i.row() for i in self.t_do.selectedIndexes()}) or [0]
        for order in [self.orders[r] for r in rows]:
            if not self._record(order):
                return

    def _do_all(self):
        """Every order due, as planned, on the book's date."""
        today, new, unknown = self.book.today, [], set()
        held = {k: h.units for k, h in
                ledger.position(self.book.entries()).holdings.items()}
        for o in self.orders:
            got = self.navs.on(o.code, o.fund, today)
            if got is None:
                unknown.add(o.fund)
                continue
            common = dict(on=today, purse=o.purse, account=o.account,
                          code=o.code, fund=o.fund, nav=got[1], order_id=o.id,
                          note="as planned")
            if o.kind == BUY:
                units, stamp = ledger.purchase(o.left, got[1])
                new.append(Entry(BUY, units=units, stamp=stamp,
                                 reinvested=o.action == "reinvest", **common))
                continue
            units = (o.left / got[1]).quantize(ledger.UNIT)
            # "All of it" is planned in rupees and can come out a little over
            has = held.get((o.purse, o.account, o.code), Decimal(0))
            if has < units <= has * Decimal("1.02"):
                units = has
            held[o.purse, o.account, o.code] = has - units
            new.append(Entry(SELL, units=units, **common))
        if unknown:
            QMessageBox.warning(self, TITLE, "The NAV of these funds is not "
                                "known:\n\n" + "\n".join(sorted(unknown)))
            return
        self._try(lambda: self.book.record(*new),
                  "The plan no longer fits what is held. Use Plan Again from "
                  "Holdings.")

    def _reverse(self):
        rows = {i.row() for i in self.t_txn.selectedIndexes()}
        if len(rows) != 1:
            QMessageBox.information(self, TITLE, "Select one entry to reverse.")
            return
        e = self.txns[rows.pop()]
        if QMessageBox.question(
                self, "Reverse", f"Take back no. {e.id}: {e.units:,.4f} units of "
                f"{e.fund}, {e.on:%d %b %Y}? Both entries stay on record."
                ) == QMessageBox.StandardButton.Yes:
            self._try(lambda: self.book.reverse(e.id))
