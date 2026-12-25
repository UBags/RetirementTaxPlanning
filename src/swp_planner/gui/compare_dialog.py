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
from swp_planner.core.option_rating import LEVEL, ranks, rate

COLUMNS = ("Option", "Rank", "Reward\nfor risk", "CAGR", "Risk", "Std", "|DD|",
           "Riskiest period\n(risk, years)", "Worst fall costs\nat the end (₹ L)",
           "Final corpus,\nlikely range (₹ L)")


class CompareOptionsDialog(QDialog):
    def __init__(self, options: list, parent=None):
        """options: [(state, results or None, whether the plan has changed
        since)]"""
        super().__init__(parent)
        self.setWindowTitle("Compare Options")
        self.resize(1040, 440)
        layout = QVBoxLayout(self)
        free = float(config.risk_free_rate)
        rated = [rate(state, res[0], res[2], free) if res else None
                 for state, res, _ in options]
        places = ranks([r and r.reward for r in rated])

        self.table = t = QTableWidget(len(options), len(COLUMNS))
        t.setHorizontalHeaderLabels(COLUMNS)
        t.verticalHeader().hide()
        t.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for i, r in enumerate(rated):
            stale = options[i][2]
            cells = [f"Option {i + 1}" + (" *" if stale else "")]
            cells += ["–", "Run Calculations"] if r is None else [
                places[i], f"{r.reward:.2f}", f"{r.cagr:.2f}%",
                f"{r.risk:.2f}%", f"{r.std:.2f}%", f"{r.fall:.2f}%",
                f"{r.worst_risk:.2f}%  ({r.worst_years})",
                f"{r.fall_cost:.0f}", f"{r.left:,.0f} ± {r.spread:,.0f}"]
            for c, words in enumerate(cells):
                item = QTableWidgetItem(words)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if places[i] == "1":
                    item.setBackground(QColor("#d5f5e3"))
                    item.setForeground(QColor("#1b1b1b"))
                t.setItem(i, c, item)
        layout.addWidget(t)
        note = QLabel(
            f"<b>Reward for risk</b> = (CAGR − risk-free rate of {free:.2%}) ÷ "
            "Risk. Higher is better.<br>"
            "<b>CAGR</b>: what all the money earns a year, counting every "
            "investment, withdrawal and the final corpus.<br>"
            "<b>Risk</b>: half of Std plus half of |DD|. Each month counts by "
            "what its money grows to by the end, as an early loss also loses "
            "the growth after it.<br>"
            "<b>Worst fall costs</b>: how much less is left at the end if a "
            "period's |DD| comes once, at its worst moment.<br>"
            "<b>Likely range</b>: about two chances in three, if returns vary "
            "as in the past and withdrawals stay as planned."
            + (f"<br><b>1=</b> Within {LEVEL:.0%} of the best, which is too "
               "close to choose on." if "1=" in places else "")
            + ("<br><b>*</b> The plan has changed since: Run Calculations again."
               if any(s for *_, s in options) else ""))
        note.setWordWrap(True)
        layout.addWidget(note)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        box.rejected.connect(self.reject)
        layout.addWidget(box)
