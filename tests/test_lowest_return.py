# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""The lowest Min Ret% with which a plan still works."""
import json
from datetime import date

import pytest

from swp_planner.core.models import WindfallEntry, empty_state
from swp_planner.core.net_income_plan import project_plan
from swp_planner.optimiser import allocate_funds as A
from swp_planner.optimiser import lowest_return as L
from tests.test_fund_limits import metrics, period  # noqa: F401


def state(need=30.0, money=450.0):
    s = empty_state()
    s.investment_date = date(2027, 4, 1)
    s.windfalls = [WindfallEntry(2027, money, "personal", 4)]
    s.annual_requirements = {1: need}
    s.huf_withdrawal_chunks = []
    return s


@pytest.fixture
def search(metrics):  # noqa: F811
    df = A.load_and_filter(metrics, 60)

    def make(s, *periods):
        return L.Search(s, list(periods), df, str(metrics))
    return make


def test_the_answer_works_and_a_step_less_does_not(search):
    q = search(state(), period(1, 30, 7.2))
    leave = 400.0
    t = q.lowest(leave, lambda _: None)
    assert t.works(leave) and q.floor[0] < t.returns[0] < q.top[0]
    assert not q.trial(t.returns[0] - L.STEP).works(leave)
    # The plan it was tried on is the one these funds give
    s = q.planned(q.mixes(t.returns))
    y = project_plan(s)[1][-1]
    assert y.corpus_debt_personal + y.corpus_equity_personal == pytest.approx(
        t.left)
    # More to leave needs more return
    assert q.lowest(leave + 100, lambda _: None).returns > t.returns


def test_an_easy_plan_gets_the_calmest_mix(search):
    q = search(state(need=12.0), period(1, 30, 7.2))
    said = []
    t = L.report(q, 0.0, said.append)
    assert t.returns == q.floor and not t.short
    said = "\n".join(said)
    assert "calmest mix there is" in said and "<- entered" in said
    edge = float(said.split("only about ")[1].split("%")[0])
    assert 0 < edge < t.returns[0]


def test_a_return_that_falls_short_is_marked(search):
    q = search(state(need=35.0), period(1, 30, 6.6))
    said = []
    t = L.report(q, 0.0, said.append)
    assert t.returns[0] > 6.6 and not t.short
    row, = (x for x in said if "<- entered" in x)
    assert "income not met from year" in row


def test_periods_keep_their_differences(search):
    q = search(state(), period(1, 15, 7.2), period(16, 30, 7.0))
    assert q.returns(7.1) == [7.1, 6.9]
    assert q.returns(1.0) == q.floor            # never below the calmest
    assert q.returns(50.0) == q.top


def test_a_plan_that_no_return_can_save_says_so(search):
    said = []
    q = search(state(need=90.0), period(1, 30, 7.0))
    assert L.report(q, 0.0, said.append) is None
    assert "No return is enough" in said[-1] and "not met in year" in said[-1]


def test_the_window_takes_the_return_found(
        qtbot, tmp_path, monkeypatch, metrics):  # noqa: F811
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QMessageBox

    from swp_planner.gui import main as gui
    said, ran = [], []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a: said.append(a[2]))
    monkeypatch.setattr(gui._SubprocessWorker, "start",
                        lambda self: ran.append(self._cmd))
    d = gui.AllocateCapitalDialog(metrics, tmp_path, state())
    qtbot.addWidget(d)
    d.w_leave.setValue(500)
    d._find_lowest()
    cmd, = ran
    assert cmd[cmd.index("--leave") + 1] == "500.0"
    assert not d.btn_run.isEnabled() and not d.btn_lowest.isEnabled()
    saved = json.loads((tmp_path / "_plan_tmp.json").read_text())
    assert saved["windfalls"][0]["amount"] == 450.0
    found = [dict(d.chunk_table.get_data()[0], min_return=5.4)]
    (tmp_path / "_chunks_tmp.json").write_text(json.dumps(found))
    d._on_lowest(0, "")
    assert d.chunk_table.get_data()[0]["min_return"] == 5.4
    assert d.btn_run.isEnabled() and not (tmp_path / "_plan_tmp.json").exists()
    d._find_lowest()
    d._log("  ✗  No return is enough: even at 9%")
    d._on_lowest(1, "")
    assert said == ["No return is enough: even at 9%"]
    d.chk_auto.setChecked(False)                # its limits are the user's
    assert not d.btn_lowest.isEnabled() and d.btn_run.isEnabled()
    d._run()
    assert d.state.allocation_params["leave_at_end"] == 500.0
