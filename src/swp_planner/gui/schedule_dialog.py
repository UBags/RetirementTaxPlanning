# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""My Plan -> Investment Schedule: the money that goes into the plan."""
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
    AppState,
    IncomeChange,
    OtherIncome,
    WindfallEntry,
    continues,
    income_in_month,
)
from swp_planner.core.pro_rated_utils import plan_months
from swp_planner.gui.dialogs import INCOME_STREAMS, income_tabs

MONTHS = list(calendar.month_abbr)[1:]
Date = Tuple[int, int]


def _add_months(year: int, month: int, n: int) -> Date:
    total = year * 12 + month - 1 + n
    return total // 12, total % 12 + 1


def _name(date: Date) -> str:
    return f"{MONTHS[date[1] - 1]} {date[0]}"


@dataclass
class _Row:
    entry: WindfallEntry
    #: Other income of both purses from this month on; None: as before
    income: Optional[Tuple[OtherIncome, OtherIncome]] = None

    @property
    def date(self) -> Date:
        return self.entry.year, self.entry.month


class IncomeFromDialog(QDialog):
    """Other income of both purses from the month of a row on."""
    AS_ABOVE = 2

    def __init__(self, date: Date, now, own: bool, huf: bool, parent=None):
        """`now` is what applies from this month as things stand; `own` says
        that it was entered here; `huf` opens the HUF's page."""
        super().__init__(parent)
        self.setWindowTitle(f"Other Income from {_name(date)}")
        self.resize(520, 480)
        layout = QVBoxLayout(self)
        text = QLabel(
            f"Other income from <b>{_name(date)}</b> until a later row changes "
            "it. Amounts are per year."
            + ("" if own else " It starts with what the row before gives, "
               "after any yearly growth due by then: amounts grow every 12 "
               "months from the month you entered them."))
        text.setWordWrap(True)
        layout.addWidget(text)
        tabs, self._getter = income_tabs(*now)
        tabs.setCurrentIndex(int(huf))
        self._shown = self._getter()
        layout.addWidget(tabs)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self._ok)
        btns.rejected.connect(self.reject)
        if own:
            b = btns.addButton("Same as Row Before",
                               QDialogButtonBox.ButtonRole.ActionRole)
            b.clicked.connect(lambda: self.done(self.AS_ABOVE))
        layout.addWidget(btns)
        self.income = None

    def _ok(self):
        try:
            got = self._getter()
        except ValueError as exc:
            QMessageBox.warning(self, "Other Income", str(exc))
            return
        if got != self._shown:
            self.income = got
        self.accept()


class InvestmentScheduleDialog(QDialog):
    def __init__(self, state: AppState, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Investment Schedule")
        self.resize(1160, 560)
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
            self.rows.append(_Row(e, tables.get((e.year, e.month))))
        dates = {r.date for r in self.rows}
        for (y, m) in tables.keys() - dates:        # income without a row
            income = tables[y, m]
            self.rows.append(_Row(WindfallEntry(y, 0.0, "personal", m), income))
        self._before = [copy.deepcopy(r.entry) for r in self.rows]

        layout = QVBoxLayout(self)
        text = QLabel(
            f"The plan starts in {_name(self._first)} with no money and no "
            "other income. Add a row for each time money goes in. The plan "
            "chooses which funds to buy, given what is held by then. "
            "<b>Other Income</b> sets the income from that month on; until "
            "you change it, a row carries on from the one before it. For a "
            "change of income without new money, leave the amount at 0. "
            "<b>Confidence</b> below 100% marks money that may not come: Run "
            "Calculations counts it, but Investments \u2192 Record of "
            "Investments buys only with what is certain, and shows what the "
            "rest would change.")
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
            ["Month", "Year", "Amount", "For", "Other income from then",
             "Confidence"])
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
            income = QPushButton()
            income.setAutoDefault(False)

            month.currentIndexChanged.connect(
                lambda v, e=e: self._set(e, month=v + 1))
            year.valueChanged.connect(lambda v, e=e: self._set(e, year=v))
            amount.valueChanged.connect(lambda v, e=e: self._set(e, amount=v))
            target.currentIndexChanged.connect(
                lambda _, e=e, c=target: self._set(e, target=c.currentData()))
            income.clicked.connect(
                lambda _=False, row=row: self._ask(row))
            sure = QDoubleSpinBox()
            sure.setRange(1, 100)
            sure.setDecimals(0)
            sure.setSingleStep(5)
            sure.setSuffix("%")
            sure.setValue(e.confidence)
            sure.valueChanged.connect(
                lambda v, e=e: self._set(e, confidence=v))
            for col, w in enumerate((month, year, amount, target, income,
                                     sure)):
                self.table.setCellWidget(i, col, w)
        if select is not None and self.rows:
            self.table.selectRow(min(select, len(self.rows) - 1))
        self._describe()

    def _set(self, entry: WindfallEntry, **values):
        for k, v in values.items():
            setattr(entry, k, v)
        self._describe()

    def _above(self) -> int:
        i = self.table.currentRow()
        return i if 0 <= i < len(self.rows) else len(self.rows) - 1

    def _add(self):
        if self.rows:
            date = _add_months(*max(r.date for r in self.rows), 1)
        else:
            date = self._first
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
            b = self.table.cellWidget(i, 4)
            if b:
                changed = any(r.income for r in self.rows if r.date == row.date)
                before = any(r.income for r in self.rows if r.date < row.date)
                b.setText("Other Income: " + (
                    "changed here" if changed else
                    "as before" if before else "none"))
        new = {p: fsum(r.entry.amount for r in self.rows
                       if r.entry.target == p) for p in ("personal", "huf")}
        self.summary.setText(
            f"Money in: \u20b9{new['personal']:,.2f} L personal, "
            f"\u20b9{new['huf']:,.2f} L HUF."
            + (f" Of this, \u20b9{unsure:,.2f} L is not certain."
               if (unsure := fsum(r.entry.amount for r in self.rows
                                  if not r.entry.certain)) else ""))

    # ── Other income ──────────────────────────────────────────────────────────
    def _income_on(self, date: Date, before: bool = False
                   ) -> Tuple[OtherIncome, OtherIncome]:
        """The yearly figures on this date; `before` leaves out what is
        entered for the date itself."""
        rows = sorted((r for r in self.rows if r.income and (
            r.date < date or (r.date == date and not before))),
            key=lambda r: r.date)
        month = self.state.month_index
        out = []
        for i, base in enumerate((self.state.personal_income,
                                  self.state.huf_income)):
            now = income_in_month(
                [(0, base)] + [(month(*r.date), r.income[i]) for r in rows],
                month(*date))
            out.append(replace(now, **{k: round(getattr(now, k), 2)
                                       for k, _ in INCOME_STREAMS}))
        return tuple(out)

    def _carried(self, row: _Row) -> List[set]:
        """For each purse, the amounts of this row that only carry on."""
        return [{k for k, _ in INCOME_STREAMS if continues(
                    getattr(was, k), getattr(was, k + "_growth"),
                    getattr(now, k), getattr(now, k + "_growth"))}
                for was, now in zip(self._income_on(row.date, before=True),
                                    row.income, strict=True)]

    def _ask(self, row: _Row):
        like = [r for r in self.rows if r.date == row.date]
        dlg = IncomeFromDialog(row.date, self._income_on(row.date),
                               any(r.income for r in like),
                               row.entry.target == "huf", self)
        got = dlg.exec()
        later = [(r, self._carried(r)) for r in sorted(
            self.rows, key=lambda r: r.date) if r.income and r.date > row.date]
        for r in like:              # one income for each month
            if got == IncomeFromDialog.AS_ABOVE:
                r.income = None
            elif got and dlg.income:
                r.income = dlg.income
        # What later rows only carried on follows the change
        for r, carried in later:
            r.income = tuple(
                replace(mine, **{k + end: getattr(new, k + end)
                                 for k in keys for end in ("", "_growth")})
                for mine, new, keys in zip(
                    r.income, self._income_on(r.date, before=True), carried,
                    strict=True))
        self._describe()

    # ── Saving ────────────────────────────────────────────────────────────────
    def _problem(self) -> str:
        bad = sorted({r.date for r in self.rows
                      if not self._first <= r.date <= self._last})
        if bad:
            return (f"The plan runs from {_name(self._first)} to "
                    f"{_name(self._last)}. Outside it: "
                    f"{', '.join(map(_name, bad[:6]))}"
                    f"{' and more' if len(bad) > 6 else ''}.")
        return ""

    def _save(self):
        self.rows = [r for r in self.rows if r.entry.amount > 0 or r.income]
        self.rows.sort(key=lambda r: r.date)        # keeps the order of a day
        self._refresh()
        problem = self._problem()
        if problem:
            QMessageBox.warning(self, "Investment Schedule", problem)
            return
        # Left as it was, an older project keeps its rows, and its results
        if [r.entry for r in self.rows] != self._before:
            self.state.windfalls = [r.entry for r in self.rows]
        self.state.income_changes = [
            IncomeChange(*date, *income) for date, income in sorted(
                ((r.date, r.income) for r in {
                    r.date: r for r in self.rows if r.income}.values()),
                key=lambda x: x[0])]
        self.accept()
