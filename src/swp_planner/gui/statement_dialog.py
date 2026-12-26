# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Comparing the record with a statement, and entering a split or a merger."""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidgetItem,
    QVBoxLayout,
)

from swp_planner.book import ledger, statement
from swp_planner.book.ledger import CHANGE, Entry, LedgerError
from swp_planner.core.engine import account_name

PURSES = {"personal": "Personal", "huf": "HUF"}
SAID = {statement.NEW: "New", statement.SAME: "Same",
        statement.DIFFERENT: "Correct", statement.MISSING: "Look at this",
        statement.BY_HAND: "By hand"}
WHAT = {ledger.BUY: "Buy", ledger.SELL: "Sell", CHANGE: "Split or merger"}


def places_for(s: statement.Statement, book, code_of) -> dict:
    """A first guess: statement's account -> (purse, account in the record)."""
    entries = ledger.in_force(book.entries())
    codes = {a: {code_of(x) for x in [*s.rows, *s.held] if x.account == a}
             - {None} for a in s.accounts}
    known = {(e.purse, e.account) for e in entries}
    out, taken = {}, {}
    for a in s.accounts:
        named = [k for k in known if k[1] == a]
        holding = {(e.purse, e.account) for e in entries
                   if e.code in codes[a]}
        if len(named) == 1:
            out[a] = named[0]
        elif len(holding) == 1:
            out[a] = holding.pop()
        else:
            purse = "huf" if "HUF" in s.holders.get(a, "").upper().replace(
                "(", " ").replace(")", " ").split() else "personal"
            # Units of one fund in two folios are sold separately
            out[a] = next(k for i in range(1, 100)
                          if not codes[a] & taken.get(
                              k := (purse, account_name(purse, f"F{i}")), set()))
        taken.setdefault(out[a], set()).update(codes[a])
    return out


class StatementDialog(QDialog):
    def __init__(self, book, names, parent=None):
        """`names`: scheme code -> what the app calls the fund"""
        from swp_planner.gui.book_dialog import _table
        super().__init__(parent)
        self.setWindowTitle("Import Statement")
        self.resize(1080, 720)
        self.book, self.names = book, names
        self.code_of = statement.code_finder(book.conn)
        self.statement, self.findings, self.done = None, [], 0
        col = QVBoxLayout(self)
        note = QLabel(
            "Reads the detailed consolidated account statement of CAMS or "
            "KFintech (PDF), and a broker's tradebook (CSV). The statement of "
            "NSDL or CDSL (PDF) can be compared with what is held. The file and "
            "the password stay on this computer, and neither is kept.")
        note.setWordWrap(True)
        col.addWidget(note)
        row = QHBoxLayout()
        self.w_path, self.w_password = QLineEdit(), QLineEdit()
        self.w_password.setEchoMode(QLineEdit.EchoMode.Password)
        self.w_password.setMaximumWidth(180)
        choose, read = QPushButton("Choose File..."), QPushButton("Read")
        choose.clicked.connect(self._choose)
        read.clicked.connect(self._read)
        for w in (self.w_path, choose, QLabel("Password:"), self.w_password,
                  read):
            row.addWidget(w)
        col.addLayout(row)
        self.l_notes = QLabel()
        self.l_notes.setWordWrap(True)
        col.addWidget(self.l_notes)
        col.addWidget(QLabel("<b>1. Whose is each account, and what is it called "
                             "in the record?</b> Empty: leave it out."))
        self.t_accounts = _table(["On the statement", "Holder", "Purse",
                                  "Account in the record"], "Holder")
        self.t_accounts.setMaximumHeight(170)
        col.addWidget(self.t_accounts)
        self.b_compare = QPushButton("Compare")
        self.b_compare.clicked.connect(self._compare)
        row = QHBoxLayout()
        row.addWidget(self.b_compare)
        row.addStretch()
        col.addLayout(row)
        self.l_found = QLabel("<b>2. What was found</b>")
        self.l_found.setWordWrap(True)
        col.addWidget(self.l_found)
        self.t_found = _table(["Enter", "", "Date", "Action", "Fund", "Units",
                               "NAV", "Note"])
        col.addWidget(self.t_found)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.b_enter = box.addButton("Enter What Is Ticked",
                                     QDialogButtonBox.ButtonRole.ActionRole)
        self.b_enter.clicked.connect(self._enter)
        box.rejected.connect(self.reject)
        col.addWidget(box)
        for b in (self.b_compare, self.b_enter):
            b.setEnabled(False)

    def _choose(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Statement", "", "Statements (*.pdf *.csv);;All Files (*)")
        if path:
            self.w_path.setText(path)

    def _read(self):
        path = Path(self.w_path.text().strip())
        if not path.is_file():
            QMessageBox.warning(self, self.windowTitle(), "Choose a file first.")
            return
        try:
            s = statement.read(path, self.w_password.text())
        except LedgerError as exc:
            QMessageBox.warning(self, self.windowTitle(), str(exc))
            return
        finally:
            self.w_password.clear()
        self._use(s)

    def _use(self, s: statement.Statement):
        self.statement, self.findings = s, []
        self.t_found.setRowCount(0)
        self.b_enter.setEnabled(False)
        when = (f", {s.first:%d %b %Y} to {s.last:%d %b %Y}" if s.first else "")
        self.l_notes.setText("<br>".join(
            [f"<b>{s.source}</b>{when}: {len(s.rows)} transactions, "
             f"{len(s.held)} holdings"] + s.notes[:12] + (
                 [f"... and {len(s.notes) - 12} more notes"]
                 if len(s.notes) > 12 else [])))
        places = places_for(s, self.book, self.code_of)
        self.t_accounts.setRowCount(len(s.accounts))
        for r, a in enumerate(s.accounts):
            self.t_accounts.setItem(r, 0, QTableWidgetItem(a))
            self.t_accounts.setItem(r, 1, QTableWidgetItem(s.holders.get(a, "")))
            purse = QComboBox()
            for k, name in PURSES.items():
                purse.addItem(name, k)
            purse.setCurrentIndex(purse.findData(places[a][0]))
            self.t_accounts.setCellWidget(r, 2, purse)
            self.t_accounts.setCellWidget(r, 3, QLineEdit(places[a][1]))
        self.b_compare.setEnabled(bool(s.accounts))

    @property
    def places(self) -> dict:
        out = {}
        for r, a in enumerate(self.statement.accounts):
            name = self.t_accounts.cellWidget(r, 3).text().strip()
            if name:
                out[a] = (self.t_accounts.cellWidget(r, 2).currentData(), name)
        return out

    def _compare(self):
        from swp_planner.gui.book_dialog import _fill
        self.findings = statement.compare(
            self.book, self.statement, self.places, self.code_of,
            lambda code, then: self.names.get(code, then))
        order = list(SAID)
        order.remove(statement.SAME)
        order.append(statement.SAME)
        self.findings.sort(key=lambda f: (order.index(f.kind), (
            f.new or f.entry or f.row).on))
        rows, colours = [], []
        for f in self.findings:
            x = f.new or f.entry
            name = x.fund if x else f.row.name
            if x and x.kind == CHANGE:
                name += f" → {x.to_fund}"
            x = x or f.row
            rows.append(("", SAID[f.kind], f"{x.on:%d %b %Y}", WHAT[x.kind],
                         name, f"{x.units:,.4f}",
                         "" if x.kind == CHANGE else x.nav, f.text))
            colours.append({statement.SAME: "#999999",
                            statement.MISSING: "#c0392b",
                            statement.BY_HAND: "#c0392b"}.get(f.kind))
        _fill(self.t_found, rows, 5, colours)
        for r, f in enumerate(self.findings):
            self.t_found.item(r, 7).setTextAlignment(
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            if f.kind in (statement.NEW, statement.DIFFERENT):
                self.t_found.item(r, 0).setCheckState(Qt.CheckState.Checked)
        count = {k: sum(f.kind == k for f in self.findings) for k in SAID}
        off = statement.units_off(self.book, self.statement, self.places,
                                  self.code_of) if self.statement.last else []
        self.l_found.setText(
            "<b>2. What was found:</b> " + (", ".join(
                f"{n} {SAID[k].lower()}" for k, n in count.items() if n)
                or "no transactions") + ("<br>Units held that differ:<br>"
                                         + "<br>".join(off[:8]) if off else
                                         "<br>The units held agree."
                                         if self.statement.held else ""))
        self.b_enter.setEnabled(bool(count[statement.NEW]
                                     + count[statement.DIFFERENT]))

    def _enter(self):
        chosen = [f for r, f in enumerate(self.findings)
                  if f.kind in (statement.NEW, statement.DIFFERENT)
                  and self.t_found.item(r, 0).checkState()
                  == Qt.CheckState.Checked]
        try:
            n = statement.enter(self.book, chosen)
        except LedgerError as exc:
            QMessageBox.warning(self, self.windowTitle(),
                                f"Nothing was entered.\n\n{exc}")
            return
        self.done += n
        self._compare()
        QMessageBox.information(self, self.windowTitle(),
                                f"{n} transaction(s) entered or corrected.")


class ChangeDialog(QDialog):
    """All units of one holding became others."""

    def __init__(self, book, codes, parent=None):
        from swp_planner.gui.book_dialog import _qdate
        super().__init__(parent)
        self.setWindowTitle("Split or Merger")
        self.setMinimumWidth(560)
        self.book, self.codes = book, codes
        col = QVBoxLayout(self)
        note = QLabel(
            "For units that turned into others without a sale: a split or a "
            "consolidation, or a fund merged into another. What you paid and "
            "when stay as they are, and there is no gain. A switch is not this: "
            "record it as a sale and a purchase.")
        note.setWordWrap(True)
        col.addWidget(note)
        form = QFormLayout()
        self.w_held = QComboBox()
        self.held = sorted(ledger.position(book.entries()).holdings.items(),
                           key=lambda x: (x[1].fund, x[0]))
        for k, h in self.held:
            self.w_held.addItem(f"{h.fund}, {k[1]} ({h.units:,.4f} units)")
        self.w_date = QDateEdit(_qdate(book.today))
        self.w_date.setDisplayFormat("dd-MMM-yyyy")
        self.w_date.setCalendarPopup(True)
        self.w_date.setMaximumDate(_qdate(book.today))
        self.w_to = QComboBox()
        self.w_to.setEditable(True)
        self.w_to.addItems(sorted(codes))
        self.w_to.completer().setFilterMode(Qt.MatchFlag.MatchContains)
        self.w_units = QLineEdit()
        self.w_units.setPlaceholderText("All units you have after it")
        for name, w in (("Held:", self.w_held), ("On:", self.w_date),
                        ("Became units of:", self.w_to),
                        ("Units after:", self.w_units)):
            form.addRow(name, w)
        col.addLayout(form)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Save
                               | QDialogButtonBox.StandardButton.Cancel)
        box.accepted.connect(self._save)
        box.rejected.connect(self.reject)
        col.addWidget(box)
        self.w_held.currentIndexChanged.connect(self._same)
        self._same()

    def _same(self, *_):
        i = self.w_held.currentIndex()
        if i >= 0:
            self.w_to.setCurrentText(self.held[i][1].fund)

    def _save(self):
        from swp_planner.gui.book_dialog import _number
        try:
            (purse, account, code), h = self.held[self.w_held.currentIndex()]
            on, to = self.w_date.date().toPython(), self.w_to.currentText().strip()
            to_code = code if to == h.fund else self.codes.get(to)
            if to_code is None:
                raise LedgerError("Choose a fund from the list.")
            then = ledger.position(self.book.entries(), on).holdings.get(
                (purse, account, code))
            if then is None:
                raise LedgerError(f"{h.fund} was not held on {on:%d %b %Y}.")
            self.book.record(Entry(
                CHANGE, on, purse, account, code, h.fund, then.units, Decimal(1),
                to_code=to_code, to_fund=to,
                to_units=_number(self.w_units, "Units", Decimal("0.0001"))))
        except LedgerError as exc:
            QMessageBox.warning(self, "Not Recorded", str(exc))
            return
        self.accept()
