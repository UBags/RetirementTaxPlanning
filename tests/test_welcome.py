# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""The first window: pick a name and its latest project opens, or add one."""
import json
import os

import pytest

pytest.importorskip("PySide6", reason="Qt not available")

from PySide6.QtWidgets import QDialog, QMessageBox  # noqa: E402

from swp_planner.core.models import default_state  # noqa: E402
from swp_planner.gui import app  # noqa: E402
from swp_planner.gui import main as gui  # noqa: E402


def project(path, at, first_year=30.0):
    s = default_state()
    s.annual_requirements = {1: first_year}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"scenarios": [s.to_dict()] * 4,
                                "active_scenario": 2}), encoding="utf-8")
    os.utime(path, (at, at))
    return path


@pytest.fixture
def outputs(tmp_path, monkeypatch):
    out = tmp_path / "outputs"
    out.mkdir()
    (out / "README.md").write_text("x")
    monkeypatch.setattr(app, "OUTPUTS_DIR", out)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: None)
    return out


def welcome(qtbot):
    d = app.UserNameDialog()
    qtbot.addWidget(d)
    return d


def add(d, name):
    d.name_box.setCurrentIndex(d.name_box.count() - 1)
    d.name_edit.setText(name)


def test_the_list_holds_people_last_saved_first(qtbot, outputs):
    project(outputs / "Asha" / "Asha_project.swp.json", 1000)
    project(outputs / "User1" / "User1_project.swp.json", 2000)
    (outputs / "Empty").mkdir()
    (outputs / "quality_comparison" / "off").mkdir(parents=True)
    (outputs / ".cache").mkdir()
    d = welcome(qtbot)
    shown = [t for i in range(d.name_box.count()) if (t := d.name_box.itemText(i))]
    assert shown == ["User1", "Asha", "Empty", d.NEW]
    assert d.user_name() == "User1" and d.name_edit.isHidden()
    assert "User1_project.swp.json" in d.info.text()


def test_the_latest_project_is_the_one_opened(qtbot, outputs):
    project(outputs / "User1" / "User1_project.swp.json", 1000)
    new = project(outputs / "User1" / "try two.swp.json", 2000)
    assert welcome(qtbot).project() == new


def test_with_nobody_there_it_asks_for_a_name(qtbot, outputs):
    d = welcome(qtbot)
    assert d.name_box.isHidden() and not d.name_edit.isHidden()
    d._accept()
    assert d.result() != QDialog.DialogCode.Accepted
    d.name_edit.setText("Asha")
    d._accept()
    assert d.result() == QDialog.DialogCode.Accepted
    assert (d.user_name(), d.project()) == ("Asha", None)


def test_a_name_typed_again_is_the_same_person(qtbot, outputs):
    p = project(outputs / "User1" / "User1_project.swp.json", 1000)
    d = welcome(qtbot)
    add(d, " user1 ")
    assert (d.user_name(), d.project()) == ("User1", p)


@pytest.mark.parametrize("name", ["", "..", ".hidden"])
def test_names_that_would_leave_the_folder_are_refused(qtbot, outputs, name):
    d = welcome(qtbot)
    d.name_edit.setText(name)
    d._accept()
    assert d.result() != QDialog.DialogCode.Accepted
    d.name_edit.setText("a/b")
    assert d.user_name() == "a_b"


@pytest.mark.parametrize("pick, first_year", [("User1", 41.5), (None, None)])
def test_starting_the_app_opens_that_project(
        qtbot, outputs, monkeypatch, pick, first_year):
    project(outputs / "User1" / "User1_project.swp.json", 1000, 41.5)
    made = []

    class Window(gui.MainWindow):
        def __init__(self, **k):
            super().__init__(**k)
            made.append(self)

    class App:
        def __init__(self, *_): pass
        def setStyle(self, *_): pass
        def exec(self): return 0

    def choose(d):
        if pick is None:
            add(d, "Asha")
        d._accept()
        return d.result()

    monkeypatch.setattr(gui, "MainWindow", Window)
    monkeypatch.setattr(app, "QApplication", App)
    monkeypatch.setattr(app.UserNameDialog, "exec", choose)
    with pytest.raises(SystemExit):
        app.main()
    w, = made
    qtbot.addWidget(w)
    assert w.output_dir == outputs / (pick or "Asha")
    sample = default_state().annual_requirements
    want = {1: first_year} if pick else sample
    assert all(s.annual_requirements == want for s in w.scenarios)
    assert w._active_scenario_idx == (2 if pick else 0)


def test_a_file_that_cannot_be_read_changes_nothing(qtbot, tmp_path, monkeypatch):
    said = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a: said.append(a[1]))
    w = gui.MainWindow(output_dir=tmp_path, user_name="t")
    qtbot.addWidget(w)
    before = [s.to_dict() for s in w.scenarios]
    for bad in ("{", json.dumps({"scenarios": [default_state().to_dict(), 5]})):
        f = tmp_path / "bad.swp.json"
        f.write_text(bad)
        w.load_project(f)
    assert len(said) == 2 and [s.to_dict() for s in w.scenarios] == before


def test_a_file_from_before_the_four_options_still_opens(qtbot, tmp_path):
    s = default_state()
    s.annual_requirements = {1: 12.0}
    f = tmp_path / "old.swp.json"
    f.write_text(json.dumps(s.to_dict()))
    w = gui.MainWindow(output_dir=tmp_path, user_name="t")
    qtbot.addWidget(w)
    w.load_project(f)
    assert all(x.annual_requirements == {1: 12.0} for x in w.scenarios)
    assert len({id(x) for x in w.scenarios}) == 4
