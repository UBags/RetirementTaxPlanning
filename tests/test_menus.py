# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Every action stays reachable, once, and the messages name real menu items."""
import json
import re
from pathlib import Path

import pytest

pytest.importorskip("PySide6", reason="Qt not available")

from PySide6.QtWidgets import QWidgetAction  # noqa: E402

from swp_planner.gui import main as gui  # noqa: E402

# Every handler the 0.10.0 menus could reach, but for importing metrics from a
# CSV: Allocate Capital does that itself.
HANDLERS = """
_new_project _open_project _save_project _save_all_csvs close
_fetch_scheme_names _fetch_fund_metrics _run_capital_allocation
_run_sticky_optimization _show_glide_path_charts _show_optimization_report
_evaluate_best_chunk _open_plan_period _open_tax_rules
_open_requirements _open_fd_rate_chunks _open_schedule
_open_huf_withdrawals _open_funds _open_return_rate _open_split
_open_glide_path_params _open_rebal_constraints _run_sensitivity
_run_monte_carlo _run_calculations _set_conservative _set_accounts
_compare_options _open_book _open_taxpayer
""".split()


def items(w):
    """{menu name without number: [item labels]}"""
    def clean(s):
        s = s.replace("&&", "\0").replace("&", "").replace("\0", "&")
        return re.sub(r"^\d\. ", "", s).removesuffix("...")
    return {clean(m.text()): [clean(a.text()) for a in m.menu().actions()
                              if not a.isSeparator()]
            for m in w.menuBar().actions()}


@pytest.fixture
def window(qtbot, tmp_path, monkeypatch):
    called = []
    for name in HANDLERS:
        monkeypatch.setattr(gui.MainWindow, name,
                            lambda self, *a, n=name: called.append(n))
    w = gui.MainWindow(output_dir=tmp_path, user_name="t")
    qtbot.addWidget(w)
    w.called = called
    yield w
    monkeypatch.undo()


def test_every_action_is_reachable_exactly_once(window, qtbot):
    for m in window.menuBar().actions():
        for a in m.menu().actions():
            if not a.isSeparator():
                if a.menu():                         # 1, 2 or 3 accounts
                    for choice in a.menu().actions():
                        choice.trigger()
                    assert window.called[-3:] == ["_set_accounts"] * 3
                    del window.called[-2:]
                    continue
                before = len(window.called)
                if isinstance(a, QWidgetAction):     # applied on leaving
                    m.menu().aboutToHide.emit()
                    qtbot.wait(1)
                else:
                    a.trigger()
                assert len(window.called) == before + 1, a.text()
    assert sorted(window.called) == sorted(HANDLERS)


def test_run_calculations_waits_for_the_one_in_progress(window):
    act = next(a for m in window.menuBar().actions()
               for a in m.menu().actions() if a.text() == "Run Calculations")
    window.btn_run.setEnabled(False)
    act.trigger()
    assert window.called == []


def test_messages_name_menu_items_that_exist(window):
    menus = items(window)
    src = Path(gui.__file__).parent
    seen = 0
    for f in src.glob("*.py"):
        text = f.read_text(encoding="utf-8").replace("\\u2192", "→")
        assert not re.search(r"\b(Configuration|Analysis) (→|>|menu)", text), f
        for menu, rest in re.findall(
                r"(File|My Plan|Fund Data|Data|Allocation|Results|Advanced)"
                r" → ([^\n]*)", text):
            assert menu in menus, f"{f.name}: {menu} → {rest}"
            assert any(rest.startswith(i) for i in menus[menu]), \
                f"{f.name}: {menu} → {rest}"
            seen += 1
    assert seen >= 10


def test_a_saved_one_portfolio_plan_opens_in_the_only_mode_offered(
        qtbot, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog

    from swp_planner.core.models import default_state
    s = default_state()
    s.allocation_mode = "singular"
    f = tmp_path / "old.swp.json"
    f.write_text(json.dumps({"scenarios": [s.to_dict()] * 4}), encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getOpenFileName",
                        lambda *a, **k: (str(f), ""))
    w = gui.MainWindow(output_dir=tmp_path, user_name="t")
    qtbot.addWidget(w)
    w._open_project()
    assert {x.allocation_mode for x in w.scenarios} == {"chunked_sticky"}


def test_accounts_per_fund(qtbot, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog
    w = gui.MainWindow(output_dir=tmp_path, user_name="t")
    qtbot.addWidget(w)
    ticked = lambda x: [n for n, a in x._accounts_actions.items()  # noqa: E731
                        if a.isChecked()]
    assert ticked(w) == [1]
    w._accounts_actions[3].trigger()
    assert ticked(w) == [3]
    assert {s.accounts_per_fund for s in w.scenarios} == {3}

    f = tmp_path / "p.swp.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        lambda *a, **k: (str(f), ""))
    w._save_project()
    again = gui.MainWindow(output_dir=tmp_path, user_name="t")
    qtbot.addWidget(again)
    again.load_project(f)
    assert ticked(again) == [3]

    # A project from before the choice has one account
    old = json.loads(f.read_text(encoding="utf-8"))
    for s in old["scenarios"]:
        del s["accounts_per_fund"]
    f.write_text(json.dumps(old), encoding="utf-8")
    again.load_project(f)
    assert ticked(again) == [1]
    assert {s.accounts_per_fund for s in again.scenarios} == {1}
