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
    QProgressDialog,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from swp_planner.book import ledger, receipts, store
from swp_planner.book.ledger import BUY, CHANGE, SELL, Entry, LedgerError
from swp_planner.book.navs import Navs
from swp_planner.book.simulate import navs_of
from swp_planner.core.models import AppState
from swp_planner.funddata.fund_kind import true_type

PURSES = {"personal": "Personal", "huf": "HUF"}
KINDS = {BUY: "Buy", SELL: "Sell"}
ACTIONS = KINDS | {"reinvest": "Buy with sale money",
                   "emergency": "Sell (emergency)"}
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


def _table(headings, wide: str = "Fund") -> QTableWidget:
    t = QTableWidget(0, len(headings))
    t.setHorizontalHeaderLabels(headings)
    t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    t.setAlternatingRowColors(True)
    t.horizontalHeader().setSectionResizeMode(
        QHeaderView.ResizeMode.ResizeToContents)
    t.horizontalHeader().setSectionResizeMode(
        headings.index(wide), QHeaderView.ResizeMode.Stretch)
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


def relaxed_in_words(state: AppState, relaxed, most: int = 5) -> str:
    """PlanSolution.relaxed, for the user."""
    seen, start = [], state.investment_date
    for m, purse, what in relaxed:
        y, k = divmod(start.year * 12 + start.month - 1 + m, 12)
        seen.append(f"{dt.date(y, k + 1, 1):%b %Y}, {PURSES[purse]}: {what}")
    return "; ".join(seen[:most]) + (
        f"; and {len(seen) - most} more" if len(seen) > most else "") + "."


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
        self.w_urgent = QCheckBox("Emergency: beyond the planned income")
        self.w_urgent.setToolTip("Its gain counts for tax, but the planned "
                                 "withdrawals go on as before")
        form.addRow("", self.w_urgent)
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
            self.w_urgent.setChecked(order.action == "emergency")
            for w in (self.w_action, self.w_purse, self.w_fund, self.w_again,
                      self.w_urgent):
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
            self.w_urgent.setEnabled(self.action == SELL)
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
                     reinvested=self.action == BUY and self.w_again.isChecked(),
                     emergency=self.action == SELL and self.w_urgent.isChecked())

    def _save(self):
        try:
            self.book.record(self.entry())
        except LedgerError as exc:
            QMessageBox.warning(self, "Not Recorded", str(exc))
            return
        self.accept()


class _Cancelled(Exception):
    pass


class EmergencyDialog(QDialog):
    """Cash beyond the planned income: how much, and what to sell for it."""

    def __init__(self, start, today: dt.date, work, parent=None):
        """`work`: BookDialog._work"""
        super().__init__(parent)
        self.setWindowTitle("Emergency Withdrawal")
        self.resize(760, 520)
        self.start, self.today, self.work = start, today, work
        self.way, self.ways = None, []
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.w_purse = QComboBox()
        for key, name in PURSES.items():
            total = sum(x.units for a in start.holdings.lots[key].values()
                        for lots in a.values() for x in lots)
            if total > 0:
                self.w_purse.addItem(f"{name} ({rupees(total * 100000)} held)",
                                     key)
        self.w_amount = QLineEdit()
        self.w_amount.setPlaceholderText("Rupees")
        b = QPushButton("Show Ways to Raise It")
        b.clicked.connect(self._show)
        form.addRow("From:", self.w_purse)
        form.addRow("Cash needed (₹):", self.w_amount)
        form.addRow("", b)
        layout.addLayout(form)
        self.w_way = QComboBox()
        self.w_way.currentIndexChanged.connect(self._pick)
        layout.addWidget(self.w_way)
        self.table = _table(["Account", "Fund", "Sell"])
        layout.addWidget(self.table)
        self.l_effect = QLabel()
        self.l_effect.setWordWrap(True)
        layout.addWidget(self.l_effect)
        self.box = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.b_add = self.box.addButton("Add to To Do List",
                                        QDialogButtonBox.ButtonRole.AcceptRole)
        self.b_add.setEnabled(False)
        self.box.accepted.connect(self.accept)
        self.box.rejected.connect(self.reject)
        layout.addWidget(self.box)

    def _show(self):
        from swp_planner.book.emergency import ways
        from swp_planner.book.replan import project
        self.ways, self.way = [], None
        self.b_add.setEnabled(False)
        self.table.setRowCount(0)
        self.l_effect.clear()

        def do(tick):
            amount = _number(self.w_amount, "Cash needed")
            found = ways(self.start, self.w_purse.currentData(),
                         float(amount) / 100000, self.today)
            tick()
            return (found, project(self.start),
                    [(tick(), project(self.start, holdings=w.after))[1]
                     for w in found])
        got = self.work("Working out what it changes...", do)
        if got is None:
            return
        self.ways, self.before, self.plans = got
        self.w_way.blockSignals(True)
        self.w_way.clear()
        for w in self.ways:
            self.w_way.addItem(
                f"{w.name}: tax {rupees(w.tax * 100000)}, {len(w.orders)} sale(s)")
        self.w_way.blockSignals(False)
        self._pick(0)

    def _pick(self, i: int):
        if not 0 <= i < len(self.ways):
            return
        self.way, plan, was = self.ways[i], self.plans[i], self.before
        w = self.way
        _fill(self.table, [(o.account, o.fund, rupees(o.amount))
                           for o in w.orders], 2)
        text = [f"Gain {rupees(w.gain * 100000)}. Tax on it: "
                f"{rupees(w.tax * 100000)}, on top of this tax year's sales so "
                "far."]
        if w.young > 1e-6:
            text += [f"{rupees(w.young * 100000)} comes from units held for under "
                     "a year, which may have an exit load. Check before you sell."]
        lost = min(plan.short, default=None), min(was.short, default=None)
        text += [f"Left at the end of the plan: {rupees(plan.left * 100000)} "
                 f"instead of {rupees(was.left * 100000)}.",
                 "Your income is still met in every year." if not plan.short else
                 f"Your income is fully met until March {lost[0]}" + (
                     f" instead of March {lost[1]}." if lost[1] else
                     " instead of to the end of the plan.")]
        self.l_effect.setText("<br>".join(text))
        self.b_add.setEnabled(True)


class BookDialog(QDialog):
    def __init__(self, conn, owner: str, state: AppState, option: int,
                 results, metrics: Path, parent=None,
                 on_change=lambda: None):
        """`results`: the cash flows of the option on screen, None unless they
        are up to date. `on_change` is called when the option was changed
        here."""
        super().__init__(parent)
        self.setWindowTitle(TITLE)
        self.resize(1100, 640)
        self.conn, self.owner, self.on_change = conn, owner, on_change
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
        self.b_market = QPushButton("Market...")
        self.b_market.setToolTip("Let prices fall, earn less, or go up and down")
        self.b_market.clicked.connect(self._market)
        self.b_run = QPushButton("Run Ahead...")
        self.b_run.setToolTip("Live through months or years in one go")
        self.b_run.clicked.connect(self._run_ahead)
        for w in (QLabel("Book:"), self.w_book, self.b_new, self.b_delete):
            top.addWidget(w)
        top.addStretch()
        top.addWidget(self.b_market)
        top.addWidget(self.b_run)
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
        row = QHBoxLayout()
        self.b_check = QPushButton("Yearly Check...")
        for b, slot, tip in (
                (QPushButton("Investment Schedule..."), self._schedule,
                 "New money, and money you expect, for the option on screen."),
                (QPushButton("Outlook..."), self._outlook,
                 "What the money that is expected, but not certain, would "
                 "change."),
                (QPushButton("Unplanned Income..."), self._receipts,
                 "Money that came without being planned, such as a consulting "
                 "fee:\nless to redeem, and more tax."),
                (QPushButton("Tax Year..."), self._tax_year,
                 "Other income as received, gains so far, what is still "
                 "tax-free,\nadvance tax, and closing a year that is over."),
                (self.b_check, self._check,
                 "Whether your income lasts, given what is held now, and if not, "
                 "what would.\nNothing is changed unless you say so."),
                (QPushButton("Emergency Withdrawal..."), self._emergency,
                 "What to sell for cash beyond the planned income, and what it "
                 "costs."),
                (QPushButton("Stress Test..."), self._stress,
                 "How the plan does from here if things go worse than it "
                 "expects.")):
            b.setToolTip(tip)
            b.clicked.connect(lambda _=False, slot=slot: slot())
            row.addWidget(b)
        row.addStretch()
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
        b_change = QPushButton("Split or Merger...")
        b_change.setToolTip("Units that turned into others without a sale")
        b_change.clicked.connect(self._change)
        b_funds = QPushButton("Check Funds...")
        b_funds.setToolTip("Splits, mergers, changed categories and unusual "
                           "falls of what is held")
        b_funds.clicked.connect(self._check_funds)
        b_import = QPushButton("Import Statement...")
        b_import.setToolTip("Compare with a statement of CAMS, KFintech or your "
                            "broker, and take over what is missing")
        b_import.clicked.connect(self._import)
        for name, table, label, buttons in (
                ("To Do", self.t_do, self.l_do,
                 (self.b_record, self.b_all, b_other)),
                ("Holdings", self.t_held, self.l_held, (b_change, b_funds)),
                ("Transactions", self.t_txn, None,
                 (self.b_reverse, b_import))):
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
                    {r["Fund Name"].strip(): true_type(
                        r.get("Fund Type") or "", r["Fund Name"])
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
        for w in (self.b_delete, self.b_date, self.b_all, self.b_market,
                  self.b_run):
            w.setVisible(test)
        self.l_date.setText(f"<b>{today:%d %b %Y}</b>" + (
            "  <span style='color:#b9770e'>(test date)</span>" if test else ""))
        plans = b.plans()
        entries = b.entries()
        self.navs = navs_of(b)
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
        unsure = any(not w.certain for w in self.state.windfalls) or bool(
            self.book.receipts())
        self.b_plan.setEnabled(started or bool(self.results) or unsure)
        self.b_plan.setToolTip(
            f"Plans the rest from what is held today, with Option {self.option} "
            "as it now stands:\nits income requirement, investment schedule, "
            "other income and funds.\nChange those in the main window first." if
            started else "" if self.results or unsure else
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
            + (f" Next: {min(upcoming):%b %Y}." if upcoming else "")
            + self._advice(plans, entries, today))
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
             "Sell (emergency)" if e.emergency and e.kind == SELL else
             "Split or merger" if e.kind == CHANGE else
             KINDS.get(e.kind, f"Reverses no. {e.reverses}")
             + (f" (reversed by no. {gone[e.id]})" if e.id in gone else ""),
             e.fund if e.kind != CHANGE else
             f"{e.fund} → {e.to_units:,.4f} of {e.to_fund}",
             f"{e.units:,.4f}", "" if e.kind == CHANGE else e.nav,
             "" if e.kind == CHANGE else rupees(e.value, True),
             rupees(e.stamp + e.load + e.stt, True),
             rupees(e.cash, True) if e.kind in KINDS else "")
            for e in self.txns], 6,
            ["#999999" if e.id in gone or e.reverses else None
             for e in self.txns])
        self.b_reverse.setEnabled(bool(entries))

    def _advice(self, plans, entries, today: dt.date) -> str:
        """When it is time to plan again, or for the yearly check."""
        if not plans or not self.started:
            return ""
        out, last = "", plans[0]
        # A plan that is older than the entry, whichever day it was made
        if any(r.posted > last.saved for r in self.book.receipts()):
            out += ("<br><b>Plan again:</b> there was unplanned income since "
                    "this plan was made.")
        elif any(e.emergency and e.posted > last.saved
                 for e in ledger.in_force(entries)):
            out += ("<br><b>Plan again:</b> there was an emergency withdrawal "
                    "since this plan was made.")
        elif self.orders and (last.made_on.year, last.made_on.month) != (
                today.year, today.month):
            out += (f"<br>These were chosen on {last.made_on:%d %b %Y}. Plan "
                    "again to choose them from today's prices and holdings.")
        year = ledger.tax_year
        checked = [d for d, *_ in self.book.decisions()]
        since = checked[0] if checked else plans[-1].made_on
        if year(since) < year(today):
            out += "<br><b>The yearly check is due.</b>"
        return out + self._tax_advice(year(today), today, year(plans[-1].made_on))

    def _tax_advice(self, now: int, today: dt.date, first: int) -> str:
        out, kept = "", self.book.tax_years()

        def named(y):
            return f"{y}-{(y + 1) % 100:02d}"
        over = [y for y in range(first, now)
                if y not in kept or not kept[y].closed]
        if over:
            out += (f"<br>The tax year {named(over[0])} is over: enter its "
                    "final figures under Tax Year, and close it."
                    + (f" After that, {len(over) - 1} more." if over[1:]
                       else ""))
        entered = kept.get(now)
        if today.month in (2, 3) and not entered:
            out += (f"<br><b>Before the March sales:</b> enter the other income "
                    f"of {named(now)} under Tax Year, and plan again. They use "
                    "up what is tax-free, which depends on it.")
        if today.month == 3 and any(o.action == "reinvest"
                                    for o in self.orders):
            out += ("<br>Place these sales by about 25 March: a sale counts for "
                    "this tax year only if its NAV is dated in March.")
        for purse, name in PURSES.items():
            a, _ = self._advance(purse, now)
            if a.due and a.amount > 0.01 and (a.due - today).days <= 45:
                out += (f"<br>Advance tax, {name}: {rupees(a.amount * 100000)} "
                        f"by {a.due:%d %b %Y}.")
        return out

    def _tax_years(self, purse: str, upto: int, figures=None,
                   extra=None) -> dict:
        """{year: taxes.Year}. `figures`: TaxYear to use for `upto`; `extra`: a
        Receipt that is not recorded yet."""
        from swp_planner.book import taxes
        from swp_planner.book.replan import kinds_of
        return taxes.years(
            self._state_with(figures, upto, extra), purse,
            ledger.position(self.book.entries()).sales,
            kinds_of(self.book, self.state, self.codes, self.types), upto)

    def _state_with(self, figures, year: int, extra=None) -> AppState:
        """The option with other income as entered, and `figures` for a year."""
        from swp_planner.book import taxes
        from swp_planner.book.replan import with_actuals
        state = with_actuals(self.book, self.state)
        if figures:
            fy = taxes.plan_year(state, year)
            state.actual_income.update(
                ((p, fy), income) for p, income in figures.income.items())
        if extra:
            state.unplanned_income = receipts.by_plan_year(
                state, [*self.book.receipts(), extra])
        return state

    def _advance(self, purse: str, year: int, figures=None, extra=None):
        """(taxes.Advance, taxes.Year) of a purse."""
        from swp_planner.book import taxes
        now = self._tax_years(purse, year, figures, extra)[year]
        kept = figures or self.book.tax_years().get(year)
        came = receipts.of_year([*self.book.receipts(), *(
            [extra] if extra else [])], purse, year)
        earned = [r for r in came if r.kind in (receipts.PROFESSION,
                                                receipts.BUSINESS)]
        return taxes.advance_tax(
            self.state, purse, year, now.tax,
            (kept.tds[purse] if kept else 0.0)
            + float(sum(r.tds for r in came)) / 100000,
            kept.advance[purse] if kept else 0.0, self.book.today,
            bool(earned), bool(earned) and all(r.presumed for r in earned)), now

    # ── what it does ────────────────────────────────────────────────────────
    def _start(self):
        """Where planning goes on from, with the option as it stands."""
        from swp_planner.book.replan import start_from
        made = dt.date.fromtimestamp(self.metrics.stat().st_mtime) \
            if self.metrics.exists() else None
        return start_from(self.book, self.state, self.codes, self.types,
                          self.metrics if made else None, made)

    def _work(self, words: str, do):
        """do(tick) behind a progress window; None if it could not be done or
        was cancelled."""
        bar = QProgressDialog(words, "Cancel", 0, 0, self)
        bar.setWindowTitle(TITLE)
        bar.setWindowModality(Qt.WindowModality.WindowModal)
        bar.setMinimumDuration(0)
        bar.show()
        steps = 0

        def tick(where: str = ""):
            nonlocal steps
            steps += 1
            bar.setLabelText(f"{words}\n" + (
                where or f"Plan {steps}, some seconds each"))
            QApplication.processEvents()
            if bar.wasCanceled():
                raise _Cancelled
        try:
            tick()
            return do(tick)
        except _Cancelled:
            return None
        except LedgerError as exc:
            bar.close()
            QMessageBox.warning(self, TITLE, str(exc))
            return None
        finally:
            bar.close()

    def _plan_again(self):
        from swp_planner.book.replan import project
        got = self._work("Planning from what is held...",
                         lambda tick: (s := self._start(), project(s)))
        if got is None:
            return
        start, new = got
        text = [f"From the {rupees(new.held * 100000)} held today:", ""]
        text += self._in_words(new)
        from swp_planner.book.replan import to_redeem
        today = self.book.today
        text += [f"Tax for this tax year: {rupees(new.tax_now * 100000)}.",
                 "Still to redeem for living until "
                 f"March {ledger.tax_year(today) + 1}: "
                 f"{rupees(max(0.0, to_redeem(new.orders, today)) * 100000)}"
                 + (f", instead of {rupees(was * 100000)} by the plan you follow"
                    if (was := max(0.0, to_redeem(self.book.orders(), today)))
                    else "") + "."]
        came = [r for p in PURSES for r in receipts.of_year(
            self.book.receipts(), p, ledger.tax_year(today))]
        if came:
            text += [f"This has {rupees(sum(r.amount for r in came))} of "
                     "unplanned income in it."]
        if start.uncertain:
            text += ["", self._not_counted(start) + " Outlook shows what it would "
                     "change."]
        if new.relaxed:
            text += ["", "⚠ To place new money, some limits had to give way: "
                     + relaxed_in_words(self.state, new.relaxed)]
        if new.not_invested > 0.01 * max(new.held, 1):
            text += ["", f"{rupees(new.not_invested * 100000)} that the "
                     "Investment Schedule has before this month was not invested, "
                     "and is not counted. If it is still to come, change its "
                     "month there."]
        if new.leaving:
            text += ["", "Held, but no longer in the option's funds, so they are "
                     "sold over time: " + ", ".join(new.leaving) + "."]
        plan = self.book.plans()[0] if self.book.plans() else None
        if plan and plan.option != self.option:
            text += ["", f"⚠ You are following Option {plan.option}. This is "
                     f"made with Option {self.option}, the one on screen."]
        urgent = [o for o in self.orders if o.action == "emergency"]
        if urgent:
            text += ["", "⚠ The emergency withdrawal still to do is dropped: "
                     "record it first if you still want it."]
        text += ["", f"Follow this plan from now on? It lists {len(new.orders):,} "
                 "purchases and sales, and replaces what is still to do. The old "
                 "plan stays on record."]
        if QMessageBox.question(self, "Plan Again", "\n".join(text)
                                ) == QMessageBox.StandardButton.Yes:
            self._try(lambda: self.book.adopt(
                self.state.to_dict(), new.orders, self.option,
                f"Made from the {rupees(new.held * 100000)} held then; leaves "
                f"{rupees(new.left * 100000)}.", from_holdings=True,
                expected=new.expected))

    @staticmethod
    def _in_words(plan) -> list:
        """Whether the income is met, and what is left."""
        if plan.short:
            y, short = min(plan.short.items())
            said = (f"Your income is fully met until March {y}. It falls short "
                    f"in {len(plan.short)} year(s), first by "
                    f"{rupees(short * 100000)} in {y}-{(y + 1) % 100:02d}.")
        else:
            said = "Your income is fully met in every year of the plan."
        return [said, f"Left at the end: {rupees(plan.left * 100000)}."]

    @staticmethod
    def _not_counted(start) -> str:
        rows = start.uncertain
        return (f"{rupees(sum(w.amount for w in rows) * 100000)} in "
                f"{len(rows)} row(s) of the Investment Schedule is not certain, "
                "and is not counted.")

    def _adopt(self):
        if self.started:
            self._plan_again()
            return
        expected, came = {}, self.book.receipts()
        if came or any(not w.certain for w in self.state.windfalls):
            from swp_planner.book.replan import project
            got = self._work("Planning with what is known by now...",
                             lambda tick: (s := self._start(), project(s)))
            if got is None:
                return
            start, new = got
            if QMessageBox.question(
                    self, TITLE, "\n".join(
                        ([self._not_counted(start), "Without it:", ""]
                         if start.uncertain else
                         ["With the unplanned income you recorded:", ""])
                        + self._in_words(new) + ["", "Follow this plan?"])
                    ) != QMessageBox.StandardButton.Yes:
                return
            orders, expected = new.orders, new.expected
        else:
            orders = store.orders_of(self.results[0], self.results[2],
                                     self.codes)
            expected = store.expected_of(self.results[0], self.results[2])
        if self.book.plans() and QMessageBox.question(
                self, TITLE, f"Follow Option {self.option}'s plan instead of the "
                "one followed now? Nothing has been bought yet. The old plan "
                "stays on record.") != QMessageBox.StandardButton.Yes:
            return
        lost = sorted({o.fund for o in orders if o.code is None})
        if lost:
            QMessageBox.warning(
                self, TITLE, "The fund metrics file has no AMFI code for these "
                "funds, so purchases of them could not be recorded:\n\n"
                + "\n".join(lost[:10]))
            return
        self._try(lambda: self.book.adopt(self.state.to_dict(), orders,
                                          self.option, expected=expected))

    def _schedule(self):
        """New money, or what is known of it by now."""
        from swp_planner.gui.schedule_dialog import InvestmentScheduleDialog
        if InvestmentScheduleDialog(self.state, self).exec():
            self._changed()

    def _changed(self):
        """The option was changed here: the main window has to know."""
        self.results = None
        self.on_change()
        self._refresh()

    def _outlook(self):
        from swp_planner.book.replan import outlook
        got = self._work("Working out the outlook...",
                         lambda tick: (s := self._start(), outlook(s, tick)))
        if got is None:
            return
        start, out = got
        if not start.uncertain:
            QMessageBox.information(
                self, "Outlook", "\n".join(self._in_words(out.certain) + [
                    "", "All the money in the Investment Schedule is certain. "
                    "Give a row a confidence below 100% to see what difference "
                    "it makes."]))
            return
        rows = "".join(
            f"\n   {rupees(w.amount * 100000)}, {PURSES[w.target]}, "
            f"{dt.date(w.year, w.month or 4, 1):%b %Y}: {w.confidence:.0f}%"
            for w in start.uncertain)
        QMessageBox.information(self, "Outlook", "\n".join([
            "Expected, and not certain:" + rows, "",
            "If none of it comes:", *self._in_words(out.certain), "",
            "If all of it comes:", *self._in_words(out.everything), "",
            "Chance that your income is met in every year: " + (
                f"about {out.chance:.0%}, if each row comes or not by itself, "
                "and funds earn what the plan assumes." if out.chance is not None
                else "not worked out for so many uncertain rows.")]))

    def _check(self):
        """Once a year: does the income last, and if not, what would?"""
        from swp_planner.book.replan import least_cut
        got = self._work("Checking whether your income lasts...",
                         lambda tick: (s := self._start(), *least_cut(s, tick)))
        if got is None:
            return
        start, now, cut = got
        text, planned = [], self._planned_now()
        if planned:
            off = now.held / planned - 1
            text += [f"You hold {rupees(now.held * 100000)}. The plan you follow "
                     f"expected {rupees(planned * 100000)}: you are " + (
                         "on it." if abs(off) < 0.0005 else
                         f"{abs(off):.1%} {'behind' if off < 0 else 'ahead'}."),
                     ""]
        text += self._in_words(now)
        if start.uncertain:
            text += ["This counts the money that is expected but not certain."]
        income = start.state.get_requirement(start.year)
        if not cut:
            self.book.decide(0, 0)
            QMessageBox.information(self, "Yearly Check", "\n".join(
                text + ["", f"There is no need to change your income of "
                        f"{rupees(income * 100000)} a year."]))
            self._refresh()
            return
        text += ["", f"With {cut}% less, {rupees(income * (100 - cut) * 1000)} a "
                 f"year instead of {rupees(income * 100000)}, it would last to "
                 "the end of the plan.", "",
                 "Lower your income by this many percent, from this tax year on "
                 "(0 leaves it as it is):"]
        chosen, ok = QInputDialog.getDouble(
            self, "Yearly Check", "\n".join(text), float(cut), 0, 99, 1)
        if not ok:
            return
        self.book.decide(cut, chosen)
        if chosen:
            state = self.state
            state.annual_requirements = {
                y: round(state.get_requirement(y)
                         * (1 - chosen / 100 * (y >= start.year)), 4)
                for y in state.fy_range()}
            self._changed()
            self._plan_again()
        self._refresh()

    def _planned_now(self) -> Optional[float]:
        """What the followed plan expected to be held by now, Rs lakh."""
        plans, d = self.book.plans(), self.book.today
        if not plans:
            return None
        expected = self.book.expected(plans[0].id)
        if any((o.due.year, o.due.month) == (d.year, d.month)
               for o in self.orders):
            d = d.replace(day=1) - dt.timedelta(1)      # still to be done
        return expected.get(f"{d:%Y-%m}")

    def _change(self):
        from swp_planner.gui.statement_dialog import ChangeDialog
        if not ledger.position(self.book.entries()).holdings:
            QMessageBox.information(self, TITLE, "Nothing is held yet.")
            return
        if ChangeDialog(self.book, self.codes, self).exec():
            self._refresh()

    def _import(self):
        from swp_planner.gui.statement_dialog import StatementDialog
        StatementDialog(self.book, {c: n for n, c in self.codes.items()},
                        self).exec()
        self._refresh()

    def _check_funds(self):
        from swp_planner.book.fund_check import check
        from swp_planner.gui.simulate_dialogs import TableDialog
        found = check(self.book, self.state, self.codes, self.types)
        if not found:
            QMessageBox.information(self, "Check Funds", "Nothing has changed "
                                    "about the funds you hold.")
            return
        TableDialog(
            "Check Funds", "What the NAVs and the fund metrics say about the "
            "funds you hold. Look at the ones marked ⚠ first.",
            ["Fund", "", "What"],
            [(w.fund, "⚠" if w.serious else "", w.text) for w in found], 9,
            self, wide="What").exec()

    def _market(self):
        from swp_planner.gui.simulate_dialogs import MarketDialog
        d = MarketDialog(self.book.market(), self.book.today, self)
        if d.exec():
            self._try(lambda: self.book.add_event(d.event_))

    def _run_ahead(self):
        from swp_planner.book import simulate
        from swp_planner.gui.simulate_dialogs import RunAheadDialog, TableDialog
        if not self.book.plans():
            QMessageBox.information(self, TITLE, "Follow a plan first.")
            return
        end = dt.date(ledger.tax_year(self.state.investment_date)
                      + self.state.horizon, 3, 31)
        d = RunAheadDialog(self.book.today, end, any(
            not w.certain for w in self.state.windfalls), self)
        if not d.exec():
            return
        plans = self.book.plans()
        seen = self._work("Running ahead...", lambda tick: simulate.run(
            self.book, self.state, plans[0].option, self.codes, self.types,
            d.rules, tick))
        self._refresh()
        if not seen:
            return

        def money(v):
            return rupees(v * 100000)
        TableDialog(
            "Run Ahead", "What this test book went through. The plan is the one "
            "that was followed before the run. The option itself has not "
            "changed: cuts were made in the plans of this book only.",
            ["Tax year", "Held at its end", "Planned", "Difference",
             "Taken out", "Income aimed at", "Cut that April",
             "Then lasts until"],
            [(f"{y.year}-{(y.year + 1) % 100:02d}", money(y.held),
              money(y.planned) if y.planned else "",
              f"{y.held / y.planned - 1:+.1%}" if y.planned else "",
              money(y.drawn), money(y.income), f"{y.cut:g}%" if y.cut else "",
              f"March {y.short_from}" if y.short_from else "the end")
             for y in seen], 1, self).exec()

    def _stress(self):
        from swp_planner.book.stress import stress
        from swp_planner.gui.simulate_dialogs import StressDialog, TableDialog
        d = StressDialog(self)
        if not d.exec():
            return
        cases = self._work("Stress test...", lambda tick: stress(
            self._start(), d.trouble, tick))
        if not cases:
            return
        TableDialog(
            "Stress Test", "If the income does not last, the last column is how "
            "much less, from this tax year on, would.",
            ["If", "Income met until", "Left at the end", "Income that lasts"],
            [(c.name, f"March {min(c.plan.short)}" if c.plan.short else
              "the end", rupees(c.plan.left * 100000),
              f"{c.cut}% less" if c.cut else "as it is") for c in cases],
            2, self).exec()

    def _receipts(self):
        from swp_planner.gui.receipts_dialog import ReceiptsDialog
        d = ReceiptsDialog(self)
        d.exec()
        if d.invested:
            self._changed()
        self._refresh()
        if d.changed and self.started and QMessageBox.question(
                self, TITLE, "Plan again with this income?"
                ) == QMessageBox.StandardButton.Yes:
            self._plan_again()

    def _tax_year(self):
        from swp_planner.gui.tax_year_dialog import TaxYearDialog
        d = TaxYearDialog(self)
        d.exec()
        self._refresh()
        if d.changed and self.started and QMessageBox.question(
                self, TITLE, "Plan again with these figures?"
                ) == QMessageBox.StandardButton.Yes:
            self._plan_again()

    def _emergency(self):
        start = self._work("Looking at what is held...", lambda tick:
                           self._start())
        if start is None:
            return
        if start.holdings is None:
            QMessageBox.information(self, TITLE, "Nothing is held yet.")
            return
        d = EmergencyDialog(start, self.book.today, self._work, self)
        if d.exec() and self._try(lambda: self.book.add_orders(d.way.orders)):
            self.tabs.setCurrentIndex(0)
            QMessageBox.information(
                self, TITLE, f"{len(d.way.orders)} sale(s) are in the To Do list. "
                "Record each when it is done, and then plan again: the plan you "
                "follow does not know of them.")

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
        from swp_planner.book.simulate import as_planned
        new, unknown = as_planned(self.book, self.navs, self.orders)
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
