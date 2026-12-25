# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.

"""
Table of periods of years. Every cell can be edited; problem() says what is
wrong with the years.
"""
import math
from typing import Callable, List

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


class ChunkTableWidget(QWidget):
    """
    Generic chunk editor. A chunk is a dict with keys including 'year_from' and 'year_to'
    plus any number of editable value fields.
    """
    chunks_changed = Signal()

    def __init__(self, columns: list, make_default_chunk: Callable, parent=None,
                 horizon: int = 30):
        """
        columns: list of (key, label, type, min, max, decimals)
          type: 'int' or 'float'
        make_default_chunk: callable(year_from, year_to) -> dict
        """
        super().__init__(parent)
        self.columns = columns
        self.make_default_chunk = make_default_chunk
        self.horizon = horizon
        self._data: List[dict] = []
        self._locked: set = set()

        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        # Toolbar
        bar = QHBoxLayout()
        self.btn_add = QPushButton("➕ Add Chunk")
        self.btn_del = QPushButton("🗑 Remove Last")
        self.btn_add.clicked.connect(self._add_chunk)
        self.btn_del.clicked.connect(self._remove_last)
        bar.addWidget(self.btn_add)
        bar.addWidget(self.btn_del)
        bar.addStretch()
        layout.addLayout(bar)

        # Table
        col_keys = ["year_from", "year_to"] + [c[0] for c in self.columns]
        col_labels = ["Year From", "Year To"] + [c[1] for c in self.columns]
        self.table = QTableWidget(0, len(col_keys))
        self.table.setHorizontalHeaderLabels(col_labels)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.table.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self.table)

    def set_data(self, chunks: List[dict]):
        self._data = [dict(c) for c in chunks]
        self._refresh_table()

    def get_data(self) -> List[dict]:
        return [dict(c) for c in self._data]

    def set_locked(self, keys):
        """Show these columns greyed, and not to be edited."""
        self._locked = set(keys)
        self._refresh_table()

    def _refresh_table(self):
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        for row_idx, chunk in enumerate(self._data):
            self._insert_row(row_idx, chunk)
        self.table.blockSignals(False)

    def _insert_row(self, row_idx: int, chunk: dict):
        self.table.insertRow(row_idx)
        all_keys = ["year_from", "year_to"] + [c[0] for c in self.columns]
        for col_idx, key in enumerate(all_keys):
            val = chunk.get(key, 0)
            item = QTableWidgetItem(str(round(val, 6) if isinstance(val, float) else val))
            if key in self._locked:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                item.setBackground(QColor("#e8e8e8"))
                item.setForeground(QColor("#666666"))
            self.table.setItem(row_idx, col_idx, item)

    def _add_chunk(self):
        """Add a period after the last. When the years are used up it starts
        after the end, which problem() then says; edit the years to fit."""
        new_from = self._data[-1]["year_to"] + 1 if self._data else 1
        new_to = max(new_from, min(new_from + 4, self.horizon))
        chunk = self.make_default_chunk(new_from, new_to)
        chunk["year_from"], chunk["year_to"] = new_from, new_to
        self._data.append(chunk)
        self._refresh_table()
        self.chunks_changed.emit()

    def _remove_last(self):
        if not self._data:
            return
        self._data.pop()
        self.table.removeRow(self.table.rowCount() - 1)
        self.chunks_changed.emit()

    def _on_item_changed(self, item):
        row, col = item.row(), item.column()
        if row >= len(self._data):
            return
        key, whole = ([("year_from", True), ("year_to", True)]
                      + [(c[0], c[2] == "int") for c in self.columns])[col]
        try:
            val = float(item.text())
            if not math.isfinite(val):
                raise ValueError
        except ValueError:
            # Not a number: put back what was there
            self.table.blockSignals(True)
            item.setText(str(self._data[row].get(key, 0)))
            self.table.blockSignals(False)
            return
        self._data[row][key] = int(val) if whole else val
        self.chunks_changed.emit()

    def problem(self) -> str:
        """What stops these periods from covering each year of the plan once,
        in order; "" if nothing does."""
        if not self._data:
            return "Add at least one period."
        last, said = self.horizon, []

        def years(a, b):
            return f"Year {a} is" if a == b else f"Years {a}-{b} are"
        expected = 1
        for i, c in enumerate(self._data, 1):
            a, b = int(c.get("year_from", 0)), int(c.get("year_to", 0))
            if a > b:
                said.append(f"Row {i}: Year From is after Year To")
                continue
            if a < 1 or b > last:
                said.append(f"Row {i}: the plan has years 1-{last}")
            if a > expected:
                said.append(f"{years(expected, min(a - 1, last))} not covered"
                            if expected <= last else "")
            elif a < expected:
                said.append(f"{years(a, min(b, expected - 1))} in more than "
                            "one row, or the rows are out of order")
            expected = max(expected, b + 1)
        if expected <= last:
            said.append(f"{years(expected, last)} not covered")
        return "; ".join(dict.fromkeys(x for x in said if x))
