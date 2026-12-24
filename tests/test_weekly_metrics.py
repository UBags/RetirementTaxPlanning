# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Fund metrics refresh themselves: every Monday, or at the next start."""
import datetime as dt
import json
import os

import pandas as pd
import pytest

from swp_planner.config.chunk_defaults import TROUGH_WEIGHTS, low_high_column
from swp_planner.funddata import weekly_metrics as W

MONDAY = dt.datetime(2026, 12, 21, 8, 0)


def write(folder, when, funds=10, ret=.06, weights=True,
          navs=True):
    folder.mkdir(parents=True, exist_ok=True)
    rows = pd.DataFrame({"Fund Name": [f"F{i}" for i in range(funds)],
                         "Pctile_CAGR_3Y": ret})
    if weights:
        for w in TROUGH_WEIGHTS:
            rows[low_high_column(w)] = .05
    if navs:
        rows["Latest_NAV"] = 50.0
    path = folder / W.METRICS
    rows.to_csv(path, index=False)
    os.utime(path, (when.timestamp(),) * 2)
    return path


@pytest.fixture
def funds(tmp_path, monkeypatch):
    folder = tmp_path / "funds"
    monkeypatch.setattr(W, "FUNDS_DIR", folder)
    monkeypatch.setattr(W, "LOGS_DIR", tmp_path / "logs")
    return folder


def test_the_weightages():
    assert TROUGH_WEIGHTS == (.2, .25, .3, .35, .4, .45, .5, .55, .6, .65, .7,
                              .75, .8)


@pytest.mark.parametrize("made, now, expected", [
    (MONDAY, MONDAY + dt.timedelta(days=6), False),          # the Sunday after
    (MONDAY, MONDAY + dt.timedelta(days=7), True),           # the next Monday
    (MONDAY - dt.timedelta(hours=9), MONDAY, True),          # Sunday night
    (MONDAY, MONDAY + dt.timedelta(days=30), True),          # long closed
    (MONDAY + dt.timedelta(days=2), MONDAY + dt.timedelta(days=5), False)])
def test_due_from_monday_on(funds, made, now, expected):
    write(funds, made)
    assert W.due(now) is expected


def test_due_without_a_file_or_without_the_weightages(funds):
    assert W.due(MONDAY)
    write(funds, MONDAY, weights=False)
    assert W.due(MONDAY)
    write(funds, MONDAY, navs=False)
    assert W.due(MONDAY)


def test_a_failure_is_tried_again_an_hour_later(funds):
    funds.mkdir()
    (funds / W.FAILED).write_text(json.dumps(
        {"when": MONDAY.isoformat(), "why": "no network"}))
    assert not W.should_start(MONDAY + dt.timedelta(minutes=59))
    assert W.should_start(MONDAY + dt.timedelta(minutes=61))


def test_only_one_run_at_a_time(funds, monkeypatch):
    if W.fcntl is None:
        pytest.skip("no file locks here")
    monkeypatch.setattr(W, "refresh", lambda: pytest.fail("ran twice"))
    assert not W.running()
    with W._lock(funds) as mine:
        assert mine and W.running() and not W.should_start(MONDAY)
        assert W.main(["--now"]) == 0
    assert not W.running()


def job(monkeypatch, make):
    monkeypatch.setattr(W, "_update_navs", lambda dsn: None)
    monkeypatch.setattr(W, "_work_out", make)


def test_a_run_replaces_the_files_together(funds, monkeypatch):
    path = write(funds, MONDAY)
    (funds / ".new_old").mkdir()
    (funds / W.ERRORS).write_text("last week's")

    def make(out):
        write(out.parent, dt.datetime.now(), funds=11)
        (out.parent / W.ROLLING).write_text("{}")
    job(monkeypatch, make)
    assert W.main(["--now"]) == 0
    assert W._rows(path) == 11 and (funds / W.ROLLING).exists()
    assert not (funds / W.ERRORS).exists() and not list(funds.glob(".new_*"))
    assert not W.due() and W.main([]) == 0


def broken(out):
    raise RuntimeError("get_funds_data stopped with code 1")


@pytest.mark.parametrize("make, why", [
    (broken, "code 1"),
    (lambda out: write(out.parent, MONDAY, funds=7), "only 7 funds"),
    (lambda out: write(out.parent, MONDAY, weights=False), "10 funds")])
def test_a_failed_run_changes_nothing_and_says_why(funds, monkeypatch, make, why):
    path = write(funds, MONDAY)
    before = path.read_bytes()
    job(monkeypatch, make)
    assert W.main(["--now"]) == 1
    assert path.read_bytes() == before and not list(funds.glob(".new_*"))
    assert why in W.last_failure()[1]
    job(monkeypatch, lambda out: write(out.parent, dt.datetime.now()))
    assert W.main(["--now"]) == 0 and W.last_failure() is None


def test_the_job_starts_as_a_process_of_its_own(funds):
    """Really started: finds nothing due and ends."""
    p = W.start()
    p.kill()
    p.wait()
    assert (W.LOGS_DIR / "weekly_metrics.log").exists()


# ── the window ───────────────────────────────────────────────────────────────
@pytest.fixture
def window(qtbot, funds, tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    from swp_planner.core.models import (
        AllocationChunk,
        FundEntry,
        ReturnChunk,
        default_state,
    )
    from swp_planner.gui import main as gui
    from swp_planner.gui import metrics_file as M
    monkeypatch.setattr(M, "FUNDS_DIR", funds)
    for ask in ("question", "information", "warning", "critical"):
        monkeypatch.setattr(gui.QMessageBox, ask,
                            lambda *a: pytest.fail(f"asked: {a[1:3]}"))
    w = gui.MainWindow(output_dir=tmp_path / "out", user_name="t")
    qtbot.addWidget(w)
    w.started = []
    monkeypatch.setattr(W, "start", lambda: w.started.append(1))
    for i in range(4):
        s = default_state()
        s.allocation_chunks = [AllocationChunk(1, 30, [
            FundEntry("F1", "debt", 350.0, pctile_cagr_3=7.0)])]
        s.return_chunks = [ReturnChunk(1, 30, .07)]
        w.scenarios[i] = s
    return w


def figures(w):
    return [s.allocation_chunks[0].funds[0].expected_return()
            for s in w.scenarios]


def test_the_window_starts_the_job_and_takes_its_result(window, funds):
    window.start_weekly_metrics()
    window._look_after_metrics()
    assert window.started == [1] and "none yet" in window.lbl_metrics.text()
    write(funds, dt.datetime.now())
    window._look_after_metrics()
    assert window.started == [1]
    assert figures(window) == pytest.approx([6.0] * 4)
    assert all(s.return_chunks[0].annual_return == pytest.approx(.06)
               and s.allocation_chunks[0].funds[0].allocation == 350
               for s in window.scenarios)
    assert (window.output_dir / W.METRICS).exists()
    assert "Run Calculations" in window.statusBar().currentMessage()
    assert f"{dt.date.today():%d %b %Y}" in window.lbl_metrics.text()


def test_nothing_changes_under_an_open_window(window, funds, monkeypatch):
    from swp_planner.gui import main as gui
    window.start_weekly_metrics()
    write(funds, dt.datetime.now())
    monkeypatch.setattr(gui.QApplication, "activeModalWidget", lambda: window)
    window._look_after_metrics()
    assert figures(window) == [7.0] * 4
    monkeypatch.undo()


def test_an_opened_project_takes_the_figures_too(window, funds, tmp_path):
    old = tmp_path / "old.swp.json"
    old.write_text(json.dumps({"scenarios": [s.to_dict() for s in
                                             window.scenarios]}))
    window.start_weekly_metrics()
    write(funds, dt.datetime.now())
    window._look_after_metrics()
    window.load_project(old)
    assert figures(window) == [7.0] * 4
    window.output_dir = tmp_path / "out"
    window._look_after_metrics()
    assert figures(window) == pytest.approx([6.0] * 4)


def test_an_older_kind_of_file_is_left_alone(window, funds):
    window.start_weekly_metrics()
    write(funds, dt.datetime.now(), weights=False)
    window._look_after_metrics()
    assert figures(window) == [7.0] * 4 and window.started


def test_a_failure_shows_quietly(window, funds):
    write(funds, MONDAY - dt.timedelta(days=30))
    (funds / W.FAILED).write_text(json.dumps(
        {"when": dt.datetime.now().isoformat(), "why": "no network"}))
    window.start_weekly_metrics()
    window._look_after_metrics()
    assert not window.started and "failed" in window.lbl_metrics.text()
    assert "no network" in window.lbl_metrics.toolTip()


def test_the_light_blinks_red_while_working_and_ends_green(window, funds,
                                                           monkeypatch):
    working = [True]
    monkeypatch.setattr(W, "running", lambda folder=None: working[0])
    window.start_weekly_metrics()
    window._look_after_metrics()
    looks = set()
    for _ in range(4):
        window._beat()
        looks.add(window.lamp.styleSheet())
    assert len(looks) == 2 and "background" in window.lbl_metrics.text()

    write(funds, dt.datetime.now())
    working[0] = False
    for _ in range(4):                      # two seconds, not a minute
        window._beat()
    assert "#1e9e3e" in window.lamp.styleSheet()
    assert figures(window) == pytest.approx([6.0] * 4)
    assert window.scenarios[0].allocation_chunks[0].funds[0].nav == 50.0


def test_the_light_is_steady_red_when_the_last_refresh_failed(window, funds):
    write(funds, MONDAY - dt.timedelta(days=30))
    (funds / W.FAILED).write_text(json.dumps(
        {"when": dt.datetime.now().isoformat(), "why": "no network"}))
    window.start_weekly_metrics()
    window._look_after_metrics()
    looks = set()
    for _ in range(8):
        window._beat()
        looks.add(window.lamp.styleSheet())
    assert len(looks) == 1 and "#e02020" in looks.pop()


def test_every_weightage_is_stored_as_the_plan_works_it_out(monkeypatch):
    import numpy as np

    from swp_planner.core.models import FundEntry
    from swp_planner.funddata import get_funds_data as G
    flat = pd.Series(.004, pd.date_range("2000-01-31", "2027-12-31", freq="ME"))
    for f in ("get_nifty_monthly", "get_debt_benchmark_monthly"):
        monkeypatch.setattr(G, f, lambda s: flat)
    monkeypatch.setattr(G, "get_rf_monthly", lambda: flat)
    ret = .005 + .002 * np.sin(np.arange(150) / 13)
    nav = pd.Series(np.cumprod(1 + ret), flat.index[:150])
    out = G.compute_metrics(pd.DataFrame({"nav": nav, "ret": nav.pct_change()}),
                            "Debt Scheme - Liquid Fund")
    f = FundEntry("x", "debt", 1, trough_cagr=out["Trough_CAGR_3Y"] * 100,
                  peak_cagr=out["Peak_CAGR_3Y"] * 100)
    for w in TROUGH_WEIGHTS:
        f.trough_weight = w
        assert out[low_high_column(w)] * 100 == pytest.approx(
            f.low_high_return(), abs=1e-3)
    assert out[low_high_column(.2)] > out[low_high_column(.8)]
