# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""The four options side by side, rated by what they earn for their risk."""
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from swp_planner.config.configuration import config
from swp_planner.core.option_rating import rate

COLUMNS = ("Option", "Rank", "Reward\nfor risk", "CAGR", "Risk", "Std", "|DD|",
           "Riskiest period\n(risk, years)", "Largest fall\n(₹ L)",
           "Final corpus\n(₹ L)")


class CompareOptionsDialog(QDialog):
    def __init__(self, options: list, parent=None):
        """options: [(state, results or None, whether the plan has changed
        since)]"""
        super().__init__(parent)
        self.setWindowTitle("Compare Options")
        self.resize(980, 420)
        layout = QVBoxLayout(self)
        free = float(config.risk_free_rate)
        rated = [rate(state, res[0], res[2], free) if res else None
                 for state, res, _ in options]
        order = sorted((i for i, r in enumerate(rated) if r),
                       key=lambda i: -rated[i].reward)

        self.table = t = QTableWidget(len(options), len(COLUMNS))
        t.setHorizontalHeaderLabels(COLUMNS)
        t.verticalHeader().hide()
        t.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for i, r in enumerate(rated):
            stale = options[i][2]
            cells = [f"Option {i + 1}" + (" *" if stale else "")]
            cells += ["–", "Run Calculations"] if r is None else [
                str(order.index(i) + 1), f"{r.reward:.2f}", f"{r.cagr:.2f}%",
                f"{r.risk:.2f}%", f"{r.std:.2f}%", f"{r.fall:.2f}%",
                f"{r.worst_risk:.2f}%  ({r.worst_years})",
                f"{r.biggest_fall:.1f}", f"{r.left:,.0f}"]
            for c, words in enumerate(cells):
                item = QTableWidgetItem(words)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if r and order[0] == i:
                    item.setBackground(QColor("#d5f5e3"))
                    item.setForeground(QColor("#1b1b1b"))
                t.setItem(i, c, item)
        layout.addWidget(t)
        note = QLabel(
            f"<b>Reward for risk</b> = (CAGR − risk-free rate of {free:.2%}) ÷ "
            "Risk. Higher is better.<br>"
            "<b>CAGR</b>: what all the money earns a year, counting every "
            "investment, withdrawal and the final corpus.<br>"
            "<b>Risk</b>: half of Std plus half of |DD|, each month counting by "
            "the money invested then.<br>"
            "<b>Largest fall</b>: the mix's |DD| on the corpus of the worst "
            "month. The riskiest period counts little if the corpus is still "
            "small, so look at both."
            + ("<br><b>*</b> The plan has changed since: Run Calculations again."
               if any(s for *_, s in options) else ""))
        note.setWordWrap(True)
        layout.addWidget(note)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        box.rejected.connect(self.reject)
        layout.addWidget(box)
