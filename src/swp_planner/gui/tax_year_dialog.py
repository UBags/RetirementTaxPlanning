# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Taxpayer Details, and the figures of one tax year."""
from __future__ import annotations

import datetime as dt
from dataclasses import asdict

from PySide6.QtCore import QDate
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from swp_planner.book import ledger, receipts, taxes
from swp_planner.book.ledger import LedgerError
from swp_planner.book.store import TaxYear
from swp_planner.core.models import AppState, Loss, OtherIncome, Taxpayer

PURSES = {"personal": "Personal", "huf": "HUF"}


def named(year: int) -> str:
    return f"{year}-{(year + 1) % 100:02d}"


def _amount(text: str) -> float:
    """Rupees as typed -> Rs lakh. ValueError if it is not an amount."""
    v = float(text.replace(",", "").replace("₹", "").strip() or 0)
    if not 0 <= v < 1e12:
        raise ValueError(text)
    return v / taxes.LAKH


def digits(lakh: float) -> str:
    from swp_planner.gui.book_dialog import rupees
    return rupees(lakh * taxes.LAKH).replace("₹", "")


class TaxpayerDialog(QDialog):
    def __init__(self, state: AppState, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Taxpayer Details")
        self.resize(620, 460)
        self.state, t = state, state.taxpayer
        layout = QVBoxLayout(self)
        note = QLabel(
            "About you, the individual. The HUF is taken to be resident, and "
            "always pays advance tax.")
        note.setWordWrap(True)
        layout.addWidget(note)
        form = QFormLayout()
        self.w_known = QCheckBox("Date of birth:")
        self.w_known.setChecked(t.born is not None)
        born = t.born or dt.date(1965, 1, 1)
        self.w_born = QDateEdit(QDate(born.year, born.month, born.day))
        self.w_born.setDisplayFormat("dd-MMM-yyyy")
        self.w_born.setCalendarPopup(True)
        self.w_born.setMinimumDate(QDate(1900, 1, 1))
        self.w_born.setEnabled(t.born is not None)
        self.w_known.toggled.connect(self.w_born.setEnabled)
        form.addRow(self.w_known, self.w_born)
        self.w_resident = QCheckBox("Resident in India for tax")
        self.w_resident.setToolTip("A non-resident gets no rebate (s.87A)")
        self.w_resident.setChecked(t.resident)
        form.addRow("", self.w_resident)
        self.w_business = QCheckBox("Income from a business or profession")
        self.w_business.setChecked(t.business)
        form.addRow("", self.w_business)
        layout.addLayout(form)
        note = QLabel(
            "From 60, a resident without business income pays no advance tax. "
            "The slabs of the new regime are the same at every age; if you use "
            "the old one, change them under Tax Rules.<br><br>"
            "<b>Capital losses of earlier years</b> that can still be set off "
            "(eight tax years, if that year's return was filed in time):")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(
            ["For", "Tax year began in", "Short-term (₹)", "Long-term (₹)"])
        for c in range(4):
            self.table.setColumnWidth(c, 140)
        layout.addWidget(self.table)
        for x in t.losses:
            self._add(x)
        row = QHBoxLayout()
        for name, slot in (("Add Loss", lambda: self._add(None)),
                           ("Remove Selected", self._remove)):
            b = QPushButton(name)
            b.clicked.connect(lambda _=False, slot=slot: slot())
            row.addWidget(b)
        row.addStretch()
        layout.addLayout(row)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                               | QDialogButtonBox.StandardButton.Cancel)
        box.accepted.connect(self._save)
        box.rejected.connect(self.reject)
        layout.addWidget(box)

    def _add(self, loss):
        r = self.table.rowCount()
        self.table.insertRow(r)
        purse = QComboBox()
        for k, name in PURSES.items():
            purse.addItem(name, k)
        x = loss or Loss("personal", ledger.tax_year(
            self.state.investment_date) - 1)
        purse.setCurrentIndex(purse.findData(x.purse))
        self.table.setCellWidget(r, 0, purse)
        for c, v in enumerate((x.year, x.short, x.long), 1):
            self.table.setItem(r, c, QTableWidgetItem(
                str(v) if c == 1 else digits(v)))

    def _remove(self):
        for r in sorted({i.row() for i in self.table.selectedIndexes()},
                        reverse=True):
            self.table.removeRow(r)

    def _save(self):
        losses = []
        for r in range(self.table.rowCount()):
            def text(c, r=r):
                item = self.table.item(r, c)
                return item.text() if item else ""
            try:
                x = Loss(self.table.cellWidget(r, 0).currentData(),
                         int(text(1)), _amount(text(2)), _amount(text(3)))
                if not 1990 <= x.year <= 2200:
                    raise ValueError(x.year)
            except ValueError:
                QMessageBox.warning(self, self.windowTitle(),
                                    f"Row {r + 1}: enter a year such as 2025, "
                                    "and amounts of 0 or more.")
                return
            if x.short or x.long:
                losses.append(x)
        self.state.taxpayer = Taxpayer(
            self.w_born.date().toPython() if self.w_known.isChecked() else None,
            self.w_resident.isChecked(), self.w_business.isChecked(), losses)
        self.accept()


class TaxYearDialog(QDialog):
    """Other income as received, and what the tax comes to."""

    def __init__(self, book_window):
        super().__init__(book_window)
        self.setWindowTitle("Tax Year")
        self.resize(900, 600)
        self.main, self.changed = book_window, False
        book = book_window.book
        now = ledger.tax_year(book.today)
        dates = [p.made_on for p in book.plans()] + [
            e.on for e in ledger.in_force(book.entries())]
        first = min(map(ledger.tax_year, dates), default=now)
        layout = QVBoxLayout(self)
        row = QHBoxLayout()
        self.w_year = QComboBox()
        for y in range(now, first - 1, -1):
            self.w_year.addItem(named(y), y)
        row.addWidget(QLabel("Tax year:"))
        row.addWidget(self.w_year)
        self.l_state = QLabel()
        row.addWidget(self.l_state, 1)
        layout.addLayout(row)
        note = QLabel(
            "Rupees, for the whole tax year from April to March: what was "
            "received so far, and what you still expect. The plan's own figures "
            "are filled in until you change them.")
        note.setWordWrap(True)
        layout.addWidget(note)
        grid = QGridLayout()
        for c, text in enumerate(("Personal, planned", "Personal, actual",
                                  "HUF, planned", "HUF, actual"), 1):
            grid.addWidget(QLabel(f"<b>{text}</b>"), 0, c)
        self.boxes, self.plans = {}, {}
        rows = [*taxes.streams(), ("tds", "Tax deducted at source"),
                ("advance", "Advance tax paid")]
        for r, (key, label) in enumerate(rows, 1):
            grid.addWidget(QLabel(label), r, 0)
            for i, purse in enumerate(PURSES):
                if key not in ("tds", "advance"):
                    self.plans[purse, key] = QLabel()
                    grid.addWidget(self.plans[purse, key], r, 1 + 2 * i)
                box = self.boxes[purse, key] = QLineEdit()
                box.editingFinished.connect(self._show)
                grid.addWidget(box, r, 2 + 2 * i)
        layout.addLayout(grid)
        self.l_tax = {}
        row = QHBoxLayout()
        for purse in PURSES:
            self.l_tax[purse] = QLabel()
            self.l_tax[purse].setWordWrap(True)
            row.addWidget(self.l_tax[purse], 1)
        layout.addLayout(row)
        layout.addStretch()
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.b_save = box.addButton("Save", QDialogButtonBox.ButtonRole.ActionRole)
        self.b_close = box.addButton("Close This Tax Year",
                                     QDialogButtonBox.ButtonRole.ActionRole)
        self.b_save.clicked.connect(lambda: self._keep(False))
        self.b_close.clicked.connect(self._shut)
        box.rejected.connect(self.reject)
        layout.addWidget(box)
        self.w_year.currentIndexChanged.connect(self._load)
        # The one that has to be dealt with first
        kept = book.tax_years()
        for y in range(first, now):
            if y not in kept or not kept[y].closed:
                self.w_year.setCurrentIndex(self.w_year.findData(y))
                break
        self._load()

    @property
    def year(self) -> int:
        return self.w_year.currentData()

    def _load(self, *_):
        state, book = self.main.state, self.main.book
        kept = book.tax_years().get(self.year)
        self.closed = bool(kept and kept.closed)
        fy = taxes.plan_year(state, self.year)
        for purse in PURSES:
            plan = (state.planned_income(purse, fy)
                    if 1 <= fy <= state.horizon else OtherIncome())
            actual = kept.income[purse] if kept else plan
            for key, _ in taxes.streams():
                self.plans[purse, key].setText(digits(getattr(plan, key)))
                self.boxes[purse, key].setText(digits(getattr(actual, key)))
            for key in ("tds", "advance"):
                self.boxes[purse, key].setText(
                    digits(getattr(kept, key)[purse]) if kept else "0")
        for box in self.boxes.values():
            box.setReadOnly(self.closed)
        over = book.today > dt.date(self.year + 1, 3, 31)
        self.b_save.setEnabled(not self.closed)
        self.b_close.setText("Open It Again" if self.closed
                             else "Close This Tax Year")
        self.b_close.setEnabled(over)
        self.b_close.setToolTip("" if over else
                                f"From 1 April {self.year + 1}")
        self.l_state.setText(
            "Closed: no more entries in it." if self.closed else
            "Over. Enter the final figures, and close it." if over else
            "Not entered yet: these are the plan's figures." if not kept else
            "As you last entered it.")
        self._show()

    def _figures(self) -> TaxYear:
        def value(purse, key):
            try:
                return _amount(self.boxes[purse, key].text())
            except ValueError:
                raise LedgerError(
                    f"“{self.boxes[purse, key].text()}” is not an amount of "
                    "rupees.") from None
        return TaxYear(
            {p: OtherIncome(**{k: value(p, k) for k, _ in taxes.streams()})
             for p in PURSES},
            {p: value(p, "tds") for p in PURSES},
            {p: value(p, "advance") for p in PURSES})

    def _show(self):
        from swp_planner.gui.book_dialog import rupees
        try:
            figures = self._figures()
        except LedgerError as exc:
            for label in self.l_tax.values():
                label.setText(str(exc))
            return
        self.years = {}

        def money(v):
            return rupees(v * taxes.LAKH)
        over = self.main.book.today > dt.date(self.year + 1, 3, 31)
        for purse, name in PURSES.items():
            adv, y = self.main._advance(purse, self.year, figures)
            self.years[purse] = y
            g = y.gains
            text = [f"<b>{name}</b>",
                    f"Other income, after deductions: {money(y.assessable)}"]
            text += [f"{label}: {money(v)}" for label, v in (
                ("Gains taxed at the slab", g.slab),
                ("Equity gains within 12 months", g.short_equity),
                ("Equity gains, long-term", g.long_equity),
                ("Other long-term gains", g.long_other)) if abs(v) > 5e-6]
            if g == taxes.Gains():
                text.append("No gains or losses from sales"
                            + ("" if over else " so far"))
            if y.short_in + y.long_in > 5e-6:
                text.append(f"Losses of earlier years: {money(y.short_in)} "
                            f"short-term, {money(y.long_in)} long-term")
            text.append(f"<b>Tax{'' if over else ' so far'}: {money(y.tax)}</b>")
            came = receipts.of_year(self.main.book.receipts(), purse, self.year)
            tds = float(sum(r.tds for r in came)) / taxes.LAKH
            if came:
                text.insert(2, "Of it unplanned: " + rupees(sum(
                    r.taxed for r in came)) + f", with TDS of {money(tds)}. Do "
                    "not enter these above")
            paid = figures.tds[purse] + figures.advance[purse] + tds
            if over:
                left = y.tax - paid
                text.append(f"{'Still to pay' if left >= 0 else 'Refund'}: "
                            f"{money(abs(left))}, before interest")
            else:
                equity, debt = taxes.room(
                    self.main._state_with(figures, self.year), purse, y)
                text.append(f"Tax-free gains left: {money(equity)} in equity, "
                            f"or {money(debt)} in debt funds")
                text.append("Advance tax: " + (
                    adv.exempt if adv.exempt else
                    f"{money(adv.amount)} by {adv.due:%d %b %Y} "
                    f"({adv.share:.0%} of the year's in all)"))
            text += [f"Loss of {named(a)} to carry forward: {money(s)} "
                     f"short-term, {money(lo)} long-term"
                     for a, s, lo in y.losses]
            if y.assessable + g.total > 50:
                text.append("Over ₹50 lakh there is a surcharge, which is not "
                            "included")
            self.l_tax[purse].setText("<br>".join(text))

    def _keep(self, closed: bool) -> bool:
        try:
            figures = self._figures()
            figures.closed = closed
            if closed:
                self._show()
                figures.result = {p: asdict(y) for p, y in self.years.items()}
            self.main.book.keep_tax_year(self.year, figures)
        except LedgerError as exc:
            QMessageBox.warning(self, self.windowTitle(), str(exc))
            return False
        self.changed = True
        self._load()
        return True

    def _shut(self):
        if self.closed:
            self._keep(False)
        elif QMessageBox.question(
                self, self.windowTitle(), f"Close {named(self.year)} with these "
                "figures? Its purchases and sales can then no longer be "
                "changed, unless you open it again.\n\nHave you compared the "
                "gains with your fund houses' capital gains statements?"
                ) == QMessageBox.StandardButton.Yes:
            self._keep(True)
