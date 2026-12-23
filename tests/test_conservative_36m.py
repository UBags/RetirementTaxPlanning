# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""The 36-month low-high average as one more return candidate, and the fund
list that comes from the database instead of a file someone picks."""
import csv

import pandas as pd
import pytest

from swp_planner.core.engine import Engine
from swp_planner.core.models import (
    AllocationChunk,
    AppState,
    FundEntry,
    ReturnChunk,
    default_state,
)
from swp_planner.funddata import get_funds_data as G
from swp_planner.optimiser import allocate_funds as A


@pytest.mark.parametrize("series, expected", [
    ([9, 7, 4, 5, 7.5, 7], (4 + 7.5) / 2),            # one fall and recovery
    ([9, 8, 8.4, 4, 7, 6.8], (4 + 7) / 2),            # a wobble is not major
    ([9, 4, 8, 3.5, 7], (4 + 8) / 2),                 # the first, not the lowest
    ([4, 5, 7.5, 7], (4 + 7.5) / 2),                  # begins at its low
    ([5, 9, 4, 4.5], (4 + 4.5) / 2),                  # fallen, not recovered
    ([9, 7, 4], 4.0),                                 # still falling
    ([6, 6, 6], 6.0),
])
def test_the_first_major_low_and_the_high_after_it(series, expected):
    assert G.trough_peak_average(series) == pytest.approx(expected)


def test_too_little_history_gives_no_figure():
    assert G.trough_peak_average([]) is None
    nav = pd.Series([1.005 ** i for i in range(50)],
                    index=pd.date_range("2020-01-31", periods=50, freq="ME"))
    ret = nav.pct_change().dropna()
    assert G._rolling_stats(nav, ret, 36)["trough_peak"] is None    # 14 windows
    nav = pd.Series([1.005 ** i for i in range(80)],
                    index=pd.date_range("2018-01-31", periods=80, freq="ME"))
    got = G._rolling_stats(nav, nav.pct_change().dropna(), 36)["trough_peak"]
    assert got == pytest.approx(1.005 ** 12 - 1)


def fund(name="Alpha", low_high=6.0, amount=100.0):
    return FundEntry(name=name, fund_type="debt", allocation=amount, std_dev=.6,
                     pctile_cagr_3=7.0, pctile_cagr_5=7.4,
                     trough_peak_cagr=low_high)


def plan(*funds):
    s = default_state()
    s.allocation_chunks = [AllocationChunk(1, 30, list(funds))]
    s.funds = list(funds)
    s.return_chunks = [ReturnChunk(1, 30, s.allocation_chunks[0].portfolio_yield())]
    return s


def test_the_lowest_candidate_wins_only_when_ticked():
    f = fund()
    assert f.expected_return() == 7.0
    f.use_trough_peak = True
    assert f.expected_return() == 6.0
    f.trough_peak_cagr = 9.0
    assert f.expected_return() == 7.0
    f.trough_peak_cagr = None
    assert f.expected_return() == 7.0


def test_the_whole_plan_follows_and_goes_back():
    s = plan(fund("A", 6.0), fund("B", 9.0))
    s.set_conservative_36m(True)
    assert s.return_chunks[0].annual_return == pytest.approx(.065)
    assert Engine(s)._fund_annual_return(s.funds[0], 1) == pytest.approx(.06)
    again = AppState.from_dict(s.to_dict())
    assert again.conservative_36m
    assert again.allocation_chunks[0].portfolio_yield() == pytest.approx(.065)
    s.set_conservative_36m(False)
    assert s.return_chunks[0].annual_return == pytest.approx(.07)


def test_a_typed_in_rate_stays():
    s = plan(fund())
    s.return_chunks[0].annual_return = .05
    s.set_conservative_36m(True)
    assert s.return_chunks[0].annual_return == .05


def metrics(path, column=True):
    row = {"Fund Name": "Alpha", "Fund Type": "Corporate Bond Fund",
           "History_Months": 120, "Avg_CAGR_3Y": .07, "Avg_CAGR_5Y": .074,
           "Max_Std_Dev_3Y": .01, "Worst_Max_DD_3Y": -.01,
           **{f"Combined_Ratio_{w}Y": 1.0 for w in (3, 5, 10)},
           **({"Trough_Peak_CAGR_3Y": .06} if column else {})}
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        w.writeheader()
        w.writerow(row)
    return str(path)


def test_new_funds_and_figures_take_the_setting(tmp_path):
    s = plan(fund())
    s.set_conservative_36m(True)
    new = FundEntry(name="Alpha", fund_type="debt", allocation=1.0)
    s.allocation_chunks[0].funds = [new]
    s.import_fund_metrics(metrics(tmp_path / "m.csv"))
    assert new.expected_return() == pytest.approx(6.0)


def test_fund_choice_uses_it_or_says_why_it_cannot(tmp_path):
    m = metrics(tmp_path / "m.csv")
    assert A.load_and_filter(m, 60)["adj_ret"].tolist() == [.07]
    assert A.load_and_filter(m, 60, conservative_36m=True)["adj_ret"].tolist() == [.06]
    old = metrics(tmp_path / "old.csv", column=False)
    with pytest.raises(RuntimeError, match="Fetch Fund Metrics"):
        A.load_and_filter(old, 60, conservative_36m=True)


# ── where the fund list comes from ───────────────────────────────────────────

class _Conn:
    def close(self):
        pass


def test_db_reads_the_database(monkeypatch):
    import psycopg2
    monkeypatch.setattr(psycopg2, "connect", lambda dsn: _Conn())
    monkeypatch.setattr(G, "rows_from_db", lambda c: [
        dict(zip(("Fund Type", "Fund Name", "Fund Size", "AMFI Code"),
                 ("Liquid Fund", "Alpha", "", 1)))])
    assert G._load_fund_list("db", "x")["Fund Name"].tolist() == ["Alpha"]


def test_without_a_database_the_old_list_is_used_or_it_stops(monkeypatch, tmp_path):
    import psycopg2

    def refuse(dsn):
        raise psycopg2.OperationalError("no server")
    monkeypatch.setattr(psycopg2, "connect", refuse)
    monkeypatch.setattr(G, "INPUT_FILE", str(tmp_path / "Fund Details.csv"))
    with pytest.raises(SystemExit):
        G._load_fund_list("db", "x")
    (tmp_path / "Fund Details.csv").write_text("Fund Type,Fund Name\nLiquid Fund,Beta\n")
    assert G._load_fund_list("db", "x")["Fund Name"].tolist() == ["Beta"]


# ── the window ───────────────────────────────────────────────────────────────

@pytest.fixture
def window(qtbot, tmp_path, monkeypatch):
    pytest.importorskip("PySide6", reason="Qt not available")
    from swp_planner.gui import main as gui
    said = []
    monkeypatch.setattr(gui.QMessageBox, "information",
                        lambda parent, title, text, *a: said.append(text))
    w = gui.MainWindow(output_dir=tmp_path, user_name="t")
    qtbot.addWidget(w)
    w.said = said
    return w


def test_the_checkbox_sets_all_four_options_and_says_what_changed(window):
    window.scenarios[:] = [plan(fund(), fund("Young", None)) for _ in range(4)]
    window.act_conservative.trigger()
    assert all(s.conservative_36m for s in window.scenarios)
    text, = window.said
    assert "Option 4, years 1–30: 7.00% → 6.50%" in text and "Young" in text
    window.act_conservative.trigger()
    assert not any(s.conservative_36m for s in window.scenarios)


def test_old_figures_ask_for_a_new_fetch(window):
    window.scenarios[:] = [plan(fund(low_high=None)) for _ in range(4)]
    window.act_conservative.trigger()
    assert "Fetch Fund Metrics" in window.said[0]


def test_opening_a_project_shows_its_setting(window, tmp_path):
    import json
    s = plan(fund())
    s.set_conservative_36m(True)
    p = tmp_path / "p.swp.json"
    p.write_text(json.dumps({"scenarios": [s.to_dict()] * 4}), encoding="utf-8")
    window.load_project(p)
    assert window.act_conservative.isChecked() and window.said == []


def test_fetching_metrics_asks_for_no_file(window, qtbot, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QLineEdit

    from swp_planner.gui import main as gui
    started = []
    monkeypatch.setattr(gui._SubprocessWorker, "start",
                        lambda self: started.append(self._cmd))
    d = gui.FetchFundMetricsDialog(tmp_path)
    qtbot.addWidget(d)
    assert [e for e in d.findChildren(QLineEdit)
            if e.objectName() != "qt_spinbox_lineedit"] == []
    d.btn_run.click()
    cmd, = started
    assert cmd[cmd.index("--input") + 1] == "db"
