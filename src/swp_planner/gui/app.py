# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.

#!/usr/bin/env python3
"""
SWP Financial Planner – Launch Script

Changes vs original:
  - Asks for a name at startup (via a Qt dialog, before the main window opens):
    one already in outputs/, whose latest project then opens, or a new one.
  - Creates  <project_root>/outputs/<user_name>/  and passes it to MainWindow as output_dir.
  - All file outputs (CSVs, project JSON, fund metrics, allocation results) are
    written into that directory automatically.

Requirements:
  pip install PySide6

Usage:
  python -m swp_planner        (after `pip install -e .`)
  python run.py                (from the project root, no install needed)
"""
import datetime as dt
import sys
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QVBoxLayout,
)

from swp_planner.paths import OUTPUTS_DIR

# What the app leaves in a user's folder. Other folders under outputs/, such as
# the one scripts/compare_quality.py writes, are not people.
USER_FILES = ("*.swp.json", "Fund_Metrics_Output.csv", "allocation_params.json",
              "allocation_summary.csv")


def latest_project(folder: Path) -> "Path | None":
    """The project saved last in a user's folder, whatever it was called."""
    return max((p for p in folder.glob("*.swp.json") if p.is_file()),
               key=lambda p: p.stat().st_mtime, default=None)


def existing_users(outputs: Path) -> dict:
    """{name: latest project or None}, the last one saved first."""
    found = {}
    for d in (outputs.iterdir() if outputs.is_dir() else ()):
        if d.is_dir() and not d.name.startswith((".", "__")) and (
                any(any(d.glob(f)) for f in USER_FILES)
                or not any(d.iterdir())):
            found[d.name] = latest_project(d)
    return dict(sorted(found.items(), key=lambda x: (
        -(x[1].stat().st_mtime if x[1] else 0), x[0].lower())))


class UserNameDialog(QDialog):
    """
    Modal startup dialog: pick a name that is already there, or add one.
    The name is the folder under <project_root>/outputs/. project() is the
    file to open for it, or None when it has none.
    """

    NEW = "Add a new name..."

    def __init__(self):
        super().__init__()
        self.setWindowTitle("SWP Financial Planner – Welcome")
        self.setFixedWidth(420)
        self.setWindowFlags(
            self.windowFlags() & ~Qt.WindowType.WindowContextHelpButtonHint
        )
        self.users = existing_users(OUTPUTS_DIR)

        layout = QVBoxLayout(self)
        layout.setSpacing(14)
        layout.setContentsMargins(24, 20, 24, 16)

        title = QLabel("SWP Financial Planner")
        title.setFont(QFont("", 15, QFont.Weight.Bold))
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)

        sub = QLabel(
            "Everything for a name (fund metrics, allocation results, project\n"
            "files, CSVs) is kept in its own folder under outputs/."
        )
        sub.setWordWrap(True)
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub.setStyleSheet("color:#555; font-size:11px;")
        layout.addWidget(sub)

        row = QHBoxLayout()
        row.addWidget(QLabel("Name:"))
        self.name_box = QComboBox()
        self.name_box.addItems(list(self.users))
        if self.users:
            self.name_box.insertSeparator(self.name_box.count())
        self.name_box.addItem(self.NEW)
        self.name_box.setCurrentIndex(0)
        row.addWidget(self.name_box, 1)
        layout.addLayout(row)

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("New name, e.g.  Uddi")
        self.name_edit.returnPressed.connect(self._accept)
        layout.addWidget(self.name_edit)

        self.info = QLabel("")
        self.info.setStyleSheet("color:#27ae60; font-size:10px;")
        self.info.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.info.setWordWrap(True)
        layout.addWidget(self.info)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok |
            QDialogButtonBox.StandardButton.Cancel
        )
        # Enter in the name field is handled above; without this it would
        # press OK as well.
        btns.button(QDialogButtonBox.StandardButton.Ok).setAutoDefault(False)
        btns.accepted.connect(self._accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

        self.name_box.currentIndexChanged.connect(self._refresh)
        self.name_edit.textChanged.connect(self._refresh)
        self.name_box.setVisible(bool(self.users))
        self._refresh()

    def _adding(self) -> bool:
        return self.name_box.currentText() == self.NEW

    def _refresh(self, *_):
        self.name_edit.setVisible(self._adding())
        if self._adding():
            self.name_edit.setFocus()
        name = self.user_name()
        if not name:
            self.info.setText("")
            return
        project = self.project()
        if project:
            when = dt.datetime.fromtimestamp(project.stat().st_mtime)
            self.info.setText(f"Opens {project.name}, "
                              f"saved {when:%d %b %Y %H:%M}")
        elif name in self.users:
            self.info.setText("No saved project yet: starts with the "
                              "sample plan")
        else:
            self.info.setText("New name: starts with the sample plan")

    def _accept(self):
        name = self.user_name()
        if not name or name.startswith("."):
            QMessageBox.warning(self, "Name required",
                                "Please enter a name to continue. It cannot "
                                "start with a full stop.")
            return
        self.accept()

    def user_name(self) -> str:
        """The folder name. One typed again, in any case, is the same person."""
        if not self._adding():
            return self.name_box.currentText()
        name = self.name_edit.text().strip()
        # Characters that are illegal in directory names
        for ch in r'\/:*?"<>|':
            name = name.replace(ch, "_")
        return next((u for u in self.users if u.lower() == name.lower()), name)

    def project(self) -> "Path | None":
        return self.users.get(self.user_name())


def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")

    # ── Step 1: ask for the name ──────────────────────────────────────────────
    dlg = UserNameDialog()
    if dlg.exec() != QDialog.DialogCode.Accepted:
        sys.exit(0)   # user clicked Cancel – quit cleanly

    user_name = dlg.user_name()

    # ── Step 2: create (or reuse) the per-user output directory ──────────────
    output_dir = OUTPUTS_DIR / user_name
    output_dir.mkdir(parents=True, exist_ok=True)

    # ── Step 3: open the main window, passing output_dir ─────────────────────
    from swp_planner.gui.main import MainWindow
    win = MainWindow(output_dir=output_dir, user_name=user_name)
    win.show()
    if dlg.project():
        win.load_project(dlg.project())
    win.start_weekly_metrics()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
