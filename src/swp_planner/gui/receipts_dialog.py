# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Income that nobody planned for: entering it, and what it changes."""
from __future__ import annotations

from decimal import Decimal

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from swp_planner.book import ledger, receipts
from swp_planner.book.ledger import LedgerError
from swp_planner.book.receipts import Receipt
from swp_planner.core.models import WindfallEntry

PURSES = {"personal": "Personal", "huf": "HUF"}


class ReceiptsDialog(QDialog):
    def __init__(self, main):
        """`main`: the BookDialog"""
        from swp_planner.gui.book_dialog import _qdate, _table
        super().__init__(main)
        self.setWindowTitle("Unplanned Income")
        self.resize(940, 720)
        self.main, self.changed, self.invested = main, False, False
        self._own_months = False
        today = main.book.today
        col = QVBoxLayout(self)
        note = QLabel(
            "For money that came without being planned, such as a consulting "
            "fee. It adds to the other income of the plan, or to what you "
            "entered under Tax Year: do not enter it there as well.")
        note.setWordWrap(True)
        col.addWidget(note)
        form = QFormLayout()
        self.w_date = QDateEdit(_qdate(today))
        self.w_date.setDisplayFormat("dd-MMM-yyyy")
        self.w_date.setCalendarPopup(True)
        self.w_date.setMaximumDate(_qdate(today))
        self.w_purse, self.w_kind = QComboBox(), QComboBox()
        for w, names in ((self.w_purse, PURSES), (self.w_kind, receipts.KINDS)):
            for k, name in names.items():
                w.addItem(name, k)
        self.w_amount, self.w_tds, self.w_expenses, self.w_invest, \
            self.w_note = (QLineEdit() for _ in range(5))
        self.w_amount.setPlaceholderText("Before TDS, and without GST")
        self.w_presumed = QCheckBox("Tax half of it, whatever was spent "
                                    "(section 58, formerly 44ADA)")
        self.w_presumed.setToolTip(
            "For a resident individual in a listed profession, such as "
            "technical consultancy,\nengineering or accountancy. Choose the same "
            "for all fees of a tax year.")
        self.w_months = QSpinBox()
        self.w_months.setRange(1, 120)
        self.w_months.setSuffix(" months")
        for name, w in (("Received on:", self.w_date), ("For:", self.w_purse),
                        ("Kind:", self.w_kind), ("Amount (₹):", self.w_amount),
                        ("TDS on it (₹):", self.w_tds),
                        ("Spent to earn it (₹):", self.w_expenses),
                        ("", self.w_presumed),
                        ("Of it, to be invested (₹):", self.w_invest),
                        ("Live on the rest over:", self.w_months),
                        ("Note:", self.w_note)):
            form.addRow(name, w)
        col.addLayout(form)
        self.l_effect = QLabel()
        self.l_effect.setWordWrap(True)
        col.addWidget(self.l_effect)
        row = QHBoxLayout()
        self.b_add = QPushButton("Record")
        self.b_add.clicked.connect(self._add)
        row.addWidget(self.b_add)
        row.addStretch()
        col.addLayout(row)
        self.table = _table(["Received", "For", "Kind", "Amount", "Taxed",
                             "TDS", "Invested", "Lived on", "Note"], "Note")
        col.addWidget(self.table)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.b_back = box.addButton("Take Back Selected",
                                    QDialogButtonBox.ButtonRole.ActionRole)
        self.b_back.clicked.connect(self._take_back)
        box.rejected.connect(self.reject)
        col.addWidget(box)
        self.w_months.valueChanged.connect(self._months_chosen)
        for signal in (self.w_purse.currentIndexChanged,
                       self.w_kind.currentIndexChanged, self.w_date.dateChanged,
                       self.w_presumed.toggled, self.w_amount.textEdited,
                       self.w_tds.textEdited, self.w_expenses.textEdited,
                       self.w_invest.textEdited):
            signal.connect(self._show)
        self._list()
        self._show()

    def _months_chosen(self, *_):
        self._own_months = True
        self._show()

    def _receipt(self) -> Receipt:
        from swp_planner.gui.book_dialog import _number

        def number(w, name):
            return _number(w, name) if w.text().strip() else Decimal(0)
        r = Receipt(
            self.w_date.date().toPython(), self.w_purse.currentData(),
            self.w_kind.currentData(), number(self.w_amount, "Amount"),
            number(self.w_expenses, "Spent to earn it"),
            self.w_presumed.isEnabled() and self.w_presumed.isChecked(),
            number(self.w_tds, "TDS"), number(self.w_invest, "To be invested"),
            self.w_months.value(), self.w_note.text().strip())
        receipts.check(r)
        return r

    def _show(self, *_):
        """What the receipt would change."""
        from swp_planner.book.replan import with_actuals
        from swp_planner.gui.book_dialog import rupees
        self.w_presumed.setEnabled(
            self.w_kind.currentData() == receipts.PROFESSION
            and self.w_purse.currentData() == "personal"
            and self.main.state.taxpayer.resident)
        try:
            r = self._receipt()
        except LedgerError as exc:
            self.l_effect.setText(str(exc) if self.w_amount.text() else "")
            self.b_add.setEnabled(False)
            return
        self.b_add.setEnabled(True)
        if not self._own_months:
            n = receipts.months_to_live_on(
                with_actuals(self.main.book, self.main.state),
                float(r.living) / receipts.LAKH, r.on)
            self.w_months.blockSignals(True)
            self.w_months.setValue(n)
            self.w_months.blockSignals(False)
            r = self._receipt()
        year = ledger.tax_year(r.on)
        _, was = self.main._advance(r.purse, year)
        adv, now = self.main._advance(r.purse, year, extra=r)
        more = Decimal(str(round((now.tax - was.tax) * receipts.LAKH, 2)))
        text = [f"Taxed on {rupees(r.taxed)}. Tax of {year}-"
                f"{(year + 1) % 100:02d}, on the sales so far: "
                f"{rupees(now.tax * receipts.LAKH)} instead of "
                f"{rupees(was.tax * receipts.LAKH)}, so {rupees(more)} more; "
                f"TDS covers {rupees(r.tds)} of it."]
        if r.living > 0:
            text += [f"{rupees(r.living / r.months)} a month less to redeem, "
                     f"for {r.months} month(s) from {r.on:%b %Y}, before the "
                     "tax on it."]
            if r.months > 12:
                text += ["That is a long time for cash to wait. Consider "
                         "investing part of it: enter how much above."]
        if r.invest > 0:
            text += [f"{rupees(r.invest)} goes into the Investment Schedule for "
                     "this month."]
        if adv.due and adv.amount > 1e-4:
            text += [f"Advance tax: {rupees(adv.amount * receipts.LAKH)} by "
                     f"{adv.due:%d %b %Y}."]
        fees = sum(x.amount for x in receipts.of_year(
            [*self.main.book.receipts(), r], "personal", year) if x.presumed)
        if fees > receipts.PRESUMED_UP_TO:
            text += ["⚠ Fees taxed on half are over ₹50 lakh this tax year. That "
                     "is allowed up to ₹75 lakh, and only if at most 5% came in "
                     "cash."]
        self.l_effect.setText("<br>".join(text))

    def _list(self):
        from swp_planner.gui.book_dialog import _fill, rupees
        self.rows = self.main.book.receipts()[::-1]
        _fill(self.table, [
            (f"{r.on:%d %b %Y}", PURSES[r.purse], receipts.KINDS[r.kind],
             rupees(r.amount), rupees(r.taxed), rupees(r.tds), rupees(r.invest),
             f"{r.months} months" if r.living > 0 else "", r.note)
            for r in self.rows], 3)
        self.b_back.setEnabled(bool(self.rows))

    def _add(self):
        try:
            r = self._receipt()
            self.main.book.add_receipt(r)
        except LedgerError as exc:
            QMessageBox.warning(self, "Not Recorded", str(exc))
            return
        if r.invest > 0:
            today = self.main.book.today
            self.main.state.windfalls = [*self.main.state.windfalls, WindfallEntry(
                today.year, float(r.invest) / receipts.LAKH, r.purse,
                today.month)]
            self.invested = True
        self.changed, self._own_months = True, False
        for w in (self.w_amount, self.w_tds, self.w_expenses, self.w_invest,
                  self.w_note):
            w.clear()
        self._list()
        self._show()

    def _take_back(self):
        i = self.table.currentRow()
        if not 0 <= i < len(self.rows):
            return
        r = self.rows[i]
        try:
            self.main.book.reverse_receipt(r.id)
        except LedgerError as exc:
            QMessageBox.warning(self, self.windowTitle(), str(exc))
            return
        self.changed = True
        if r.invest > 0:
            QMessageBox.information(
                self, self.windowTitle(), "What was to be invested is still in "
                "the Investment Schedule. Remove its row there.")
        self._list()
        self._show()
