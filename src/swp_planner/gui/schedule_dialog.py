# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""My Plan -> Investment Schedule: money that goes in after the plan starts."""
from __future__ import annotations

import calendar
import copy
from dataclasses import dataclass, replace
from math import fsum
from typing import List, Optional, Tuple

from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QVBoxLayout,
)

from swp_planner.core.models import (
    CORPUS,
    NEW_MONEY,
    AppState,
    IncomeChange,
    OtherIncome,
    WindfallEntry,
)
from swp_planner.core.pro_rated_utils import financial_year_of, plan_months
from swp_planner.gui.dialogs import INCOME_STREAMS, income_tabs

MONTHS = list(calendar.month_abbr)[1:]
Date = Tuple[int, int]


def _add_months(year: int, month: int, n: int) -> Date:
    total = year * 12 + month - 1 + n
    return total // 12, total % 12 + 1


def _name(date: Date) -> str:
    return f"{MONTHS[date[1] - 1]} {date[0]}"


def _grown(income: OtherIncome, years: int) -> OtherIncome:
    """The same income, with the figures it will have `years` later."""
    return replace(income, **{
        k: round(income._grown(k, k + "_growth", years + 1), 2)
        for k, _ in INCOME_STREAMS})


@dataclass
class _Row:
    entry: WindfallEntry
    #: Other income of both purses from this month on; None: as before
    income: Optional[Tuple[OtherIncome, OtherIncome]] = None
    #: Whether the user has been asked for it
    asked: bool = False

    @property
    def date(self) -> Date:
        return self.entry.year, self.entry.month


class IncomeFromDialog(QDialog):
    """Other income from the month that some money goes in."""
    SAME, SAME_FOR_ALL = 2, 3

    def __init__(self, date: Date, money: str, now, parent=None,
                 more: bool = False):
        super().__init__(parent)
        self.setWindowTitle(f"Other Income from {_name(date)}")
        self.resize(520, 560)
        layout = QVBoxLayout(self)
        text = QLabel(
            f"<b>{money} goes into the plan in {_name(date)}.</b><br>"
            "What will the other income be from then on? For instance, "
            "interest stops on a deposit that this money comes from. "
            "Amounts are per year; the figures shown are those that would "
            "apply without a change.")
        text.setWordWrap(True)
        layout.addWidget(text)
        tabs, self._getter = income_tabs(*now)
        self._shown = self._getter()
        layout.addWidget(tabs)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self._ok)
        btns.rejected.connect(self.reject)
        same = btns.addButton("No change", QDialogButtonBox.ButtonRole.ActionRole)
        same.clicked.connect(lambda: self.done(self.SAME))
        if more:
            rest = btns.addButton("No change, now or for later dates",
                                  QDialogButtonBox.ButtonRole.ActionRole)
            rest.clicked.connect(lambda: self.done(self.SAME_FOR_ALL))
        layout.addWidget(btns)
        self.income = None

    def _ok(self):
        try:
            got = self._getter()
        except ValueError as exc:
            QMessageBox.warning(self, "Other Income", str(exc))
            return
        self.income = got
        self.done(self.SAME if got == self._shown
                  else QDialog.DialogCode.Accepted)


class InvestmentScheduleDialog(QDialog):
    def __init__(self, state: AppState, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Investment Schedule")
        self.resize(820, 560)
        self.state = state
        d = state.investment_date
        self._first = (d.year, d.month)
        self._last = _add_months(*self._first,
                                 plan_months(d, state.horizon) - 1)
        tables = {(c.year, c.month): (copy.deepcopy(c.personal),
                                      copy.deepcopy(c.huf))
                  for c in state.income_changes}
        self.rows: List[_Row] = []
        for w in state.windfalls:
            e = self._dated(w)
            self.rows.append(_Row(e, tables.get((e.year, e.month)), True))
        self._before = [copy.deepcopy(r.entry) for r in self.rows]

        layout = QVBoxLayout(self)
        text = QLabel(
            "One row for each time money goes in after the plan starts: new "
            "money, such as a windfall, or a part of the starting corpus that "
            "is not invested on the first day. The plan chooses which funds "
            "to buy, given what is held by then. Until it is invested, enter "
            "what the money earns under Other Income; you will be asked for "
            "the other income from each date on.")
        text.setWordWrap(True)
        layout.addWidget(text)

        bar = QHBoxLayout()
        for label, slot in (("Add Row", self._add),
                            ("Repeat Above Row", self._repeat),
                            ("Repeat Above Row Many Times...",
                             self._repeat_many),
                            ("Remove Selected", self._remove)):
            b = QPushButton(label)
            b.setAutoDefault(False)
            b.clicked.connect(lambda _=False, slot=slot: slot())
            bar.addWidget(b)
        bar.addStretch()
        layout.addLayout(bar)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["Month", "Year", "Amount", "For", "From",
             "Other income from then"])
        self.table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        layout.addWidget(self.table)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self._save)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)
        self._refresh()

    # ── Rows ──────────────────────────────────────────────────────────────────
    def _dated(self, w: WindfallEntry) -> WindfallEntry:
        """A copy with a calendar month, for rows from older projects."""
        if w.month:
            return copy.deepcopy(w)
        date = _add_months(*self._first, self.state.inflow_month(w))
        return replace(w, year=date[0], month=date[1])

    def _refresh(self, select: Optional[int] = None):
        self.table.setRowCount(0)
        for i, row in enumerate(self.rows):
            self.table.insertRow(i)
            e = row.entry
            month = QComboBox()
            month.addItems(MONTHS)
            month.setCurrentIndex(e.month - 1)
            year = QSpinBox()
            year.setRange(min(self._first[0], e.year), max(self._last[0], e.year))
            year.setValue(e.year)
            amount = QDoubleSpinBox()
            amount.setRange(0, 99999)
            amount.setDecimals(2)
            amount.setSuffix(" L")
            amount.setValue(e.amount)
            target = QComboBox()
            target.addItem("Personal", "personal")
            target.addItem("HUF", "huf")
            target.setCurrentIndex(target.findData(e.target))
            source = QComboBox()
            source.addItem("New money", NEW_MONEY)
            source.addItem("Starting corpus", CORPUS)
            source.setCurrentIndex(source.findData(e.source))
            target.setEnabled(e.source != CORPUS)
            income = QPushButton()
            income.setAutoDefault(False)

            month.currentIndexChanged.connect(
                lambda v, e=e: self._set(e, month=v + 1))
            year.valueChanged.connect(lambda v, e=e: self._set(e, year=v))
            amount.valueChanged.connect(lambda v, e=e: self._set(e, amount=v))
            target.currentIndexChanged.connect(
                lambda _, e=e, c=target: self._set(e, target=c.currentData()))
            source.currentIndexChanged.connect(
                lambda _, e=e, c=source, t=target: self._set_source(e, c, t))
            income.clicked.connect(
                lambda _=False, row=row: self._ask(row, more=False))
            for col, w in enumerate((month, year, amount, target, source,
                                     income)):
                self.table.setCellWidget(i, col, w)
        if select is not None and self.rows:
            self.table.selectRow(min(select, len(self.rows) - 1))
        self._describe()

    def _set(self, entry: WindfallEntry, **values):
        for k, v in values.items():
            setattr(entry, k, v)
        self._describe()

    def _set_source(self, entry, source, target):
        entry.source = source.currentData()
        # The starting corpus is personal
        if entry.source == CORPUS:
            target.setCurrentIndex(target.findData("personal"))
        target.setEnabled(entry.source != CORPUS)
        self._describe()

    def _above(self) -> int:
        i = self.table.currentRow()
        return i if 0 <= i < len(self.rows) else len(self.rows) - 1

    def _add(self):
        if self.rows:
            date = _add_months(*max(r.date for r in self.rows), 1)
        else:
            date = _add_months(*self._first, 1)
        self.rows.append(_Row(WindfallEntry(date[0], 0.0, "personal", date[1])))
        self._refresh(len(self.rows) - 1)

    def _repeat(self, times: int = 1, every: int = 1):
        if not self.rows:
            return
        at = self._above()
        above = self.rows[at].entry
        for k in range(1, times + 1):
            y, m = _add_months(above.year, above.month, k * every)
            self.rows.insert(at + k, _Row(replace(above, year=y, month=m)))
        self._refresh(at + times)

    def _repeat_many(self):
        if not self.rows:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("Repeat Above Row")
        form = QFormLayout(dlg)
        times, every = QSpinBox(), QSpinBox()
        times.setRange(1, 360)
        times.setValue(11)
        every.setRange(1, 120)
        every.setSuffix(" month(s)")
        form.addRow("How many times:", times)
        form.addRow("Every:", every)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        form.addRow(btns)
        if dlg.exec():
            self._repeat(times.value(), every.value())

    def _remove(self):
        for i in sorted({x.row() for x in
                         self.table.selectionModel().selectedRows()},
                        reverse=True):
            del self.rows[i]
        self._refresh()

    def _describe(self):
        for i, row in enumerate(self.rows):
            b = self.table.cellWidget(i, 5)
            if b:
                like = [r for r in self.rows if r.date == row.date]
                b.setText("Changed" if any(r.income for r in like) else
                          "No change" if any(r.asked for r in like)
                          else "Not set yet")
        total = self.state.total_allocation()
        later = fsum(r.entry.amount for r in self.rows
                     if r.entry.source == CORPUS)
        new = {p: fsum(r.entry.amount for r in self.rows
                       if r.entry.source != CORPUS and r.entry.target == p)
               for p in ("personal", "huf")}
        self.summary.setText(
            f"Starting corpus ₹{total:,.2f} L: ₹{total - later:,.2f} L "
            f"invested in {_name(self._first)}, ₹{later:,.2f} L later.  "
            f"New money: ₹{new['personal']:,.2f} L personal, "
            f"₹{new['huf']:,.2f} L HUF.")

    # ── Other income ──────────────────────────────────────────────────────────
    def _income_on(self, date: Date) -> Tuple[OtherIncome, OtherIncome]:
        """The other income on this date, in that year's figures."""
        def fy(d):
            return d[0] if d[1] >= 4 else d[0] - 1

        since = financial_year_of(self.state.investment_date)
        now = self.state.personal_income, self.state.huf_income
        for r in sorted(self.rows, key=lambda r: r.date):
            if r.income and r.date <= date:
                since, now = fy(r.date), r.income
        return tuple(_grown(x, fy(date) - since) for x in now)

    def _ask(self, row: _Row, more: bool) -> int:
        like = [r for r in self.rows if r.date == row.date]
        money = " and ".join(
            f"₹{r.entry.amount:,.2f} L "
            + ("of the starting corpus" if r.entry.source == CORPUS else
               "of new money" + (" for the HUF" if r.entry.target == "huf"
                                 else "")) for r in like)
        dlg = IncomeFromDialog(row.date, money, self._income_on(row.date),
                               self, more)
        got = dlg.exec()
        if got:
            for r in like:
                r.asked = True
                if dlg.income and got == QDialog.DialogCode.Accepted:
                    r.income = dlg.income
        self._describe()
        return got

    # ── Saving ────────────────────────────────────────────────────────────────
    def _problem(self) -> str:
        bad = sorted({r.date for r in self.rows
                      if not self._first <= r.date <= self._last})
        if bad:
            return (f"The plan runs from {_name(self._first)} to "
                    f"{_name(self._last)}. Outside it: "
                    f"{', '.join(map(_name, bad[:6]))}"
                    f"{' and more' if len(bad) > 6 else ''}.")
        later = fsum(r.entry.amount for r in self.rows
                     if r.entry.source == CORPUS)
        total = self.state.total_allocation()
        if later > total + 1e-6:
            return (f"The rows from the starting corpus add up to "
                    f"₹{later:,.2f} L, but it is only ₹{total:,.2f} L.")
        return ""

    def _save(self):
        self.rows = [r for r in self.rows if r.entry.amount > 0]
        self.rows.sort(key=lambda r: r.date)        # keeps the order of a day
        self._refresh()
        problem = self._problem()
        if problem:
            QMessageBox.warning(self, "Investment Schedule", problem)
            return
        for row in self.rows:
            waiting = {r.date for r in self.rows} - {
                r.date for r in self.rows if r.asked}
            if row.date not in waiting:
                continue
            got = self._ask(row, more=len(waiting) > 1)
            if not got:
                return
            if got == IncomeFromDialog.SAME_FOR_ALL:
                for r in self.rows:
                    r.asked = True
                self._describe()
                break
        # Left as it was, an older project keeps its rows, and its results
        if [r.entry for r in self.rows] != self._before:
            self.state.windfalls = [r.entry for r in self.rows]
        self.state.income_changes = [
            IncomeChange(*date, *income) for date, income in sorted(
                ((r.date, r.income) for r in {
                    r.date: r for r in self.rows if r.income}.values()),
                key=lambda x: x[0])]
        self.accept()
