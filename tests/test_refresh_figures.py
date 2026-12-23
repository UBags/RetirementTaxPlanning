# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""New figures for funds already held, without choosing funds again."""
import copy
import csv

import pytest

from swp_planner.core.models import (
    AllocationChunk,
    FundEntry,
    ReturnChunk,
    default_state,
)

WINDOWS = ("3Y", "5Y", "7Y", "10Y")


def fund(name, amount, ret):
    return FundEntry(name=name, fund_type="debt", allocation=amount,
                     std_dev=.6, **{f"avg_cagr_{w[:-1]}": ret for w in WINDOWS})


def plan():
    s = default_state()
    one = [fund("Alpha", 100.0, 7.0), fund("Beta", 200.0, 7.0)]
    two = [fund("Alpha", 100.0, 7.0), fund("Gone", 200.0, 6.0)]
    s.allocation_chunks = [AllocationChunk(1, 15, one), AllocationChunk(16, 30, two)]
    s.funds = copy.deepcopy(two)
    s.return_chunks = [ReturnChunk(c.year_from, c.year_to, c.portfolio_yield())
                       for c in s.allocation_chunks]
    return s


def metrics(path, **returns):
    """returns: fund -> % a year, or None for a row the fetch left empty."""
    cols = ["Fund Name"] + [f"Avg_CAGR_{w}" for w in WINDOWS] + ["Std_Dev_5Y"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for name, r in returns.items():
            w.writerow([name] + [("" if r is None else r / 100)] * 4 + [.009])
    return path


def money(s):
    return [[(f.name, f.allocation) for f in c.funds] for c in s.allocation_chunks]


def test_figures_change_and_funds_and_amounts_do_not(tmp_path):
    s, before = plan(), money(plan())
    old = s.refresh_fund_figures(str(metrics(tmp_path / "m.csv",
                                             ALPHA=6.4, Beta=6.1, Other=9.0)))
    assert money(s) == before
    a, b = s.allocation_chunks[0].funds
    assert a.expected_return() == pytest.approx(6.4)
    assert b.expected_return() == pytest.approx(6.1) and b.std_dev == pytest.approx(.9)
    assert old == {"Gone"}
    assert s.allocation_chunks[1].funds[1] == plan().allocation_chunks[1].funds[1]
    # each period's rate follows its funds
    assert [r.annual_return for r in s.return_chunks] == pytest.approx(
        [.062, (6.4 + 2 * 6.0) / 300])


def test_a_rate_someone_typed_in_stays(tmp_path):
    s = plan()
    s.return_chunks[0].annual_return = .05
    s.refresh_fund_figures(str(metrics(tmp_path / "m.csv", Alpha=6.4, Beta=6.1)))
    assert s.return_chunks[0].annual_return == .05
    assert s.return_chunks[1].annual_return != plan().return_chunks[1].annual_return


def test_a_row_with_no_returns_does_not_wipe_the_old_ones(tmp_path):
    s = plan()
    old = s.refresh_fund_figures(str(metrics(tmp_path / "m.csv",
                                             Alpha=6.4, Beta=None, Gone=5.5)))
    assert old == {"Beta"}
    assert s.allocation_chunks[0].funds[1] == plan().allocation_chunks[0].funds[1]


# ── After a fetch ────────────────────────────────────────────────────────────
@pytest.fixture
def window(qtbot, tmp_path, monkeypatch):
    pytest.importorskip("PySide6", reason="Qt not available")
    from PySide6.QtWidgets import QMessageBox

    from swp_planner.gui import main as gui
    w = gui.MainWindow(output_dir=tmp_path, user_name="t")
    qtbot.addWidget(w)
    w.scenarios[:] = [plan() for _ in range(4)]
    w.said, w.answer = [], QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a: w.said.append(a[1]) or w.answer)
    for kind in ("information", "critical"):
        monkeypatch.setattr(QMessageBox, kind,
                            lambda *a: w.said.append((a[1], a[2])))
    return w


def finish_fetch(w, code=0):
    from swp_planner.gui.main import FetchFundMetricsDialog
    d = FetchFundMetricsDialog(w.output_dir, w, on_done=w._offer_refresh)
    d._on_finished(code, "")


def test_yes_updates_every_option_and_says_what_changed(window):
    metrics(window.output_dir / "Fund_Metrics_Output.csv", Alpha=6.4, Beta=6.1)
    finish_fetch(window)
    assert all(s.allocation_chunks[0].funds[0].expected_return()
               == pytest.approx(6.4) for s in window.scenarios)
    title, text = window.said[-1]
    assert title == "Funds Updated"
    assert "Option 4, years 1–15: 7.00% → 6.20%" in text and "Gone" in text


def test_no_changes_nothing(window):
    from PySide6.QtWidgets import QMessageBox
    window.answer = QMessageBox.StandardButton.No
    metrics(window.output_dir / "Fund_Metrics_Output.csv", Alpha=6.4)
    finish_fetch(window)
    assert window.said[-1] == "Update Your Funds?"
    assert window.scenarios[0].allocation_chunks == plan().allocation_chunks


def test_it_does_not_ask_when_no_fund_is_held_or_the_fetch_failed(window):
    metrics(window.output_dir / "Fund_Metrics_Output.csv", Other=6.4)
    finish_fetch(window)
    metrics(window.output_dir / "Fund_Metrics_Output.csv", Alpha=6.4)
    finish_fetch(window, code=1)
    assert "Update Your Funds?" not in window.said


def test_a_problem_half_way_changes_nothing(window, monkeypatch):
    metrics(window.output_dir / "Fund_Metrics_Output.csv", Alpha=6.4)
    cls, real, calls = type(window.scenarios[0]), None, []
    real = cls.refresh_fund_figures

    def third_fails(self, path):
        calls.append(1)
        if len(calls) == 3:
            raise ValueError("bad")
        return real(self, path)
    monkeypatch.setattr(cls, "refresh_fund_figures", third_fails)
    finish_fetch(window)
    assert window.said[-1][0] == "Update Error"
    assert all(s.allocation_chunks == plan().allocation_chunks
               for s in window.scenarios)
