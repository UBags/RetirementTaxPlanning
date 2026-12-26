# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Windows for trying things out: a test book's market, running it ahead, and
the stress test."""
from __future__ import annotations

import datetime as dt

from PySide6.QtCore import QDate
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QLabel,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from swp_planner.book import market, simulate, stress


def _percent(value: float, top: float = 99.0, unit: str = " %") -> QDoubleSpinBox:
    w = QDoubleSpinBox()
    w.setRange(0.0, top)
    w.setDecimals(1)
    w.setValue(value)
    w.setSuffix(unit)
    return w


def _months(value: int, zero: str = "") -> QSpinBox:
    w = QSpinBox()
    w.setRange(0, 600)
    w.setValue(value)
    w.setSuffix(" months")
    if zero:
        w.setSpecialValueText(zero)
    return w


class _Form(QDialog):
    def __init__(self, title: str, text: str, ok: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(520)
        self.col = QVBoxLayout(self)
        note = QLabel(text)
        note.setWordWrap(True)
        self.col.addWidget(note)
        self.form = QFormLayout()
        self.col.addLayout(self.form)
        self.box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                    | QDialogButtonBox.StandardButton.Cancel)
        self.box.button(QDialogButtonBox.StandardButton.Ok).setText(ok)
        self.box.accepted.connect(self.accept)
        self.box.rejected.connect(self.reject)

    def showEvent(self, event):  # noqa: N802
        self.col.addWidget(self.box)
        super().showEvent(event)


class MarketDialog(_Form):
    """Something that happens to prices from the book's date on."""

    def __init__(self, events, today: dt.date, parent=None):
        super().__init__(
            "Market of This Test Book",
            "Prices grow as the plan expects, unless you add something here. It "
            "starts today, adds to what is there, and cannot be taken out again: "
            "use a new test book for another try. The plan does not know of it.",
            "Add", parent)
        self.today = today
        self.col.insertWidget(1, QLabel("<br>".join(
            ["<b>So far:</b>", *(str(e) for e in events)]) if events else
            "<b>So far:</b> as planned"))
        self.w_kind = QComboBox()
        for name, k in (("A fall", market.FALL), ("Lower returns", market.LOWER),
                        ("Ups and downs", market.RANDOM)):
            self.w_kind.addItem(name, k)
        self.form.addRow("What happens:", self.w_kind)
        self.stack = QStackedWidget()
        self.w_kind.currentIndexChanged.connect(self.stack.setCurrentIndex)
        self.fall = (_percent(40), _percent(5), _months(6),
                     _months(24, "never"))
        self.lower = (_percent(2, 20, " points a year"),
                      _percent(1, 20, " points a year"), _months(120, "for good"))
        self.w_seed = QSpinBox()
        self.w_seed.setRange(1, 99999)
        self.w_seed.setToolTip("The same number gives the same ups and downs")
        for rows in (
                (("Equity and gold fall by:", self.fall[0]),
                 ("Debt funds fall by:", self.fall[1]),
                 ("The fall takes:", self.fall[2]),
                 ("Made up in the next:", self.fall[3])),
                (("Equity and gold earn less by:", self.lower[0]),
                 ("Debt funds earn less by:", self.lower[1]),
                 ("For:", self.lower[2])),
                (("Which ones (any number):", self.w_seed),)):
            page = QWidget()
            f = QFormLayout(page)
            for name, w in rows:
                f.addRow(name, w)
            self.stack.addWidget(page)
        self.col.addWidget(self.stack)

    @property
    def event_(self) -> market.Event:
        kind, since = self.w_kind.currentData(), self.today.isoformat()
        if kind == market.FALL:
            e, d, m, back = (w.value() for w in self.fall)
            return market.Event(kind, since, e, d, m, back)
        if kind == market.LOWER:
            e, d, m = (w.value() for w in self.lower)
            return market.Event(kind, since, e, d, m)
        return market.Event(kind, since, seed=self.w_seed.value())


class RunAheadDialog(_Form):
    def __init__(self, today: dt.date, last: dt.date, unsure: bool, parent=None):
        super().__init__(
            "Run Ahead",
            "Goes on month by month in this test book, and does everything due. "
            "Planning again takes some seconds each time, so ten years with a "
            "plan each April take a minute or two, and more where the income "
            "has to be cut.", "Run", parent)
        to = min(last, dt.date(today.year + 5 + (today.month > 3), 3, 31))
        self.w_until = QDateEdit(QDate(to.year, to.month, to.day))
        self.w_until.setDisplayFormat("dd-MMM-yyyy")
        self.w_until.setCalendarPopup(True)
        self.w_until.setMinimumDate(QDate(today.year, today.month, today.day))
        self.w_until.setMaximumDate(QDate(last.year, last.month, last.day))
        self.form.addRow("Until:", self.w_until)
        self.w_again = QComboBox()
        for name, k in (("Each April, and with new money", simulate.YEARLY),
                        ("Every month", simulate.MONTHLY),
                        ("Never", simulate.NEVER)):
            self.w_again.addItem(name, k)
        self.form.addRow("Plan again:", self.w_again)
        self.w_lower = QCheckBox("Lower it by what the yearly check suggests")
        self.w_lower.setChecked(True)
        self.form.addRow("If the income will not last:", self.w_lower)
        self.w_unsure = QComboBox()
        for name, k in (("Does not come", "no"), ("Comes", "yes"),
                        ("Comes or not, by its confidence", "chance")):
            self.w_unsure.addItem(name, k)
        if unsure:
            self.form.addRow("Money that is not certain:", self.w_unsure)

    @property
    def rules(self) -> simulate.Rules:
        return simulate.Rules(
            self.w_until.date().toPython(), self.w_again.currentData(),
            self.w_lower.isChecked(), self.w_unsure.currentData(),
            dt.datetime.now().microsecond)


class StressDialog(_Form):
    def __init__(self, parent=None):
        super().__init__(
            "Stress Test",
            "The plan from what you hold today, with the money that is certain, "
            "if things go worse than it expects. Nothing is changed. Takes a few "
            "minutes: each case looks for the income that lasts.", "Run", parent)
        t = stress.Trouble()
        self.boxes = (_percent(t.equity), _percent(t.debt),
                      _percent(t.lower, 10, " points a year"),
                      _percent(t.dearer, 10, " % a year"))
        for name, w in zip(("Equity and gold fall now by:",
                            "Debt funds fall now by:",
                            "All funds then earn less by:",
                            "Your income need rises, on top of the plan, by:"),
                           self.boxes):
            self.form.addRow(name, w)

    @property
    def trouble(self) -> stress.Trouble:
        return stress.Trouble(*(w.value() for w in self.boxes))


class TableDialog(QDialog):
    def __init__(self, title: str, text: str, headings, rows, number_from: int,
                 parent=None, wide: str = ""):
        from swp_planner.gui.book_dialog import _fill, _table
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(960, 460)
        col = QVBoxLayout(self)
        note = QLabel(text)
        note.setWordWrap(True)
        col.addWidget(note)
        self.table = _table(headings, wide or headings[0])
        _fill(self.table, rows, number_from)
        col.addWidget(self.table)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        box.rejected.connect(self.reject)
        col.addWidget(box)
