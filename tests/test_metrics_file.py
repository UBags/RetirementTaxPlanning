# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Allocate Capital must not use old metrics when a newer refresh exists."""
import os

import pytest

pytest.importorskip("PySide6", reason="Qt not available")

from PySide6.QtWidgets import QLabel, QMessageBox  # noqa: E402

from swp_planner.core.models import WindfallEntry, default_state  # noqa: E402
from swp_planner.gui import main as gui  # noqa: E402
from swp_planner.gui import metrics_file as M  # noqa: E402

OLD, NEW = 1_750_000_000, 1_790_000_000
B = QMessageBox.StandardButton


def write(path, funds, when):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("Fund Name,History_Months\n"
                    + "".join(f"{f},120\n" for f in funds), encoding="utf-8")
    os.utime(path, (when, when))
    return path


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setattr(M, "FUNDS_DIR", tmp_path / "funds")
    mine = write(tmp_path / "out" / M.METRICS, ["old"], OLD)
    shared = write(tmp_path / "funds" / M.METRICS, ["a", "b"], NEW)
    return mine, shared


@pytest.fixture
def window(qtbot, files, monkeypatch):
    """A main window whose Allocate dialog only records that it opened."""
    w = gui.MainWindow(output_dir=files[0].parent, user_name="t")
    qtbot.addWidget(w)
    for s in w.scenarios:
        s.windfalls = [WindfallEntry(2030, 100.0, "personal", 4)]
    w.opened = []

    class Dialog:
        def __init__(self, metrics_path, **_):
            w.opened.append(metrics_path.read_text(encoding="utf-8"))

        def exec(self):
            return 0
    monkeypatch.setattr(gui, "AllocateCapitalDialog", Dialog)
    return w


def answer(monkeypatch, button):
    asked = []

    def question(_parent, _title, text, *_):
        asked.append(text)
        return button
    monkeypatch.setattr(QMessageBox, "question", question)
    return asked


def test_newer_only_when_it_is(files):
    mine, shared = files
    assert M.newer_metrics(mine) == shared
    os.utime(mine, (NEW, NEW))
    assert M.newer_metrics(mine) is None
    assert M.newer_metrics(shared) is None
    mine.unlink()
    assert M.newer_metrics(mine) == shared
    shared.unlink()
    assert M.newer_metrics(mine) is None


def test_yes_uses_the_new_file_and_keeps_the_old(files, window, monkeypatch):
    mine, shared = files
    shared.with_name(M.ROLLING).write_text("new")
    mine.with_name(M.ROLLING).write_text("old")
    asked = answer(monkeypatch, B.Yes)
    window._run_capital_allocation()
    assert "1 funds" in asked[0] and "2 funds" in asked[0]
    assert window.opened == [shared.read_text(encoding="utf-8")]
    assert "old" in mine.with_name(M.METRICS + ".previous").read_text()
    assert mine.with_name(M.ROLLING).read_text() == "new"
    # The date is the refresh's, not the copy's, and it does not ask again.
    assert mine.stat().st_mtime == NEW
    window._run_capital_allocation()
    assert len(asked) == 1


def test_no_keeps_the_old_file(files, window, monkeypatch):
    answer(monkeypatch, B.No)
    window._run_capital_allocation()
    assert "old" in window.opened[0]


def test_cancel_does_nothing(files, window, monkeypatch):
    answer(monkeypatch, B.Cancel)
    window._run_capital_allocation()
    assert not window.opened and "old" in files[0].read_text()


def test_a_failed_copy_stops_and_leaves_the_old_file(files, window,
                                                     monkeypatch):
    answer(monkeypatch, B.Yes)
    shown = []
    monkeypatch.setattr(QMessageBox, "critical",
                        lambda *a: shown.append(a[-1]))

    def full(*_):
        raise OSError("disk full")
    monkeypatch.setattr(M.shutil, "copy2", full)
    window._run_capital_allocation()
    assert shown == ["disk full"] and not window.opened
    assert "old" in files[0].read_text()


def test_the_dialog_shows_the_date(files, qtbot):
    dlg = gui.AllocateCapitalDialog(files[0], files[0].parent, default_state())
    qtbot.addWidget(dlg)
    text = " ".join(x.text() for x in dlg.findChildren(QLabel))
    assert M.describe(files[0]) in text
