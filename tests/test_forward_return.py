# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""The return assumed for each year ahead: core/forward_return.py."""
import math

import numpy as np
import pandas as pd
import pytest

from swp_planner.core import forward_return as fr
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


# ── the debt curve ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("values, expected", [
    ([9, 7, 4, 5, 8, 7], (2, 4)),
    ([10, 6, 9, 11, 5, 4, 7, 6.5], (5, 6)),        # the latest of two lows
    ([10, 5, 9, 11, 8.5, 9], (1, 3)),              # the last fall is too small
    ([10, 5, 9, 11, 7, 6], (1, 3)),                # ... or not over yet
    ([10, 5, 9, 11, 7, 6, 8], (5, 6)),             # ... and now it is
    ([10, 5, 7, 4, 8], (3, 4)),                    # turned up too early
    ([4, 5, 6], (0, 2)),
    ([9, 7, 4], (2, 2)),                           # still falling
    ([6, 6, 6], (0, 0))])
def test_the_latest_cycle(values, expected):
    assert fr.last_cycle(values) == expected


def curve(low=4, high=8, now=7, half=36):
    return [fr.cycle_ahead(low, high, now, half, m) for m in np.arange(0, 400, .25)]


@pytest.mark.parametrize("now", [8, 7, 5, 4])
def test_the_curve_goes_on_from_today_to_the_low_and_five_sixths_back(now):
    c = curve(now=now)
    assert c[0] == pytest.approx(now)
    assert max(abs(a - b) for a, b in zip(c, c[1:])) < .05          # no jumps
    assert min(c) == pytest.approx(4, abs=1e-3)
    bottom = c.index(min(c[:145]))                   # within one half wave
    assert all(a >= b - 1e-9 for a, b in zip(c[:bottom], c[1:bottom + 1]))
    top = max(c[bottom:])
    assert top == pytest.approx(4 + 4 * 5 / 6, abs=1e-3)
    assert abs(c.index(top, bottom) - bottom - 36 * 4) <= 1
    # half a wave from the high, a quarter from the middle
    if now == 8:
        assert bottom == pytest.approx(36 * 4, abs=1)
    if now == 4:
        assert bottom == 0


def test_below_the_last_low_the_low_moves_down():
    c = curve(now=3)
    assert c[0] == min(c) == pytest.approx(3)
    assert max(c) == pytest.approx(3 + 5 * 5 / 6, abs=1e-3)


def test_the_half_wave_joins_low_and_high():
    w = fr.half_wave(4, 8, 36)
    assert (w[0], w[18], w[36]) == pytest.approx((4, 6, 8)) and len(w) == 37


def test_a_very_short_or_long_half_wave_is_limited():
    assert curve(half=3) == curve(half=12) and curve(half=114) == curve(half=60)


# ── equity and hybrid ────────────────────────────────────────────────────────
def growth(model="equity", now=9.0, long_term=11.0, usual=30.0):
    return fr.yearly_returns(model, None, None, now, None, long_term, usual)


def test_ninety_percent_of_the_long_term():
    r = growth()
    assert r[0] == r[40] == pytest.approx(9.9)       # a poor spell adds nothing


def test_recent_excess_is_given_back():
    r = growth(now=18.0)
    assert r[5] == pytest.approx(9.9) and r[0] == r[4] < 7
    eight = 1.18 ** 3 * (1 + r[0] / .9 / 100) ** 5
    assert eight == pytest.approx(1.11 ** 8)
    assert growth(now=60.0)[0] == 0                  # never a loss on that score


def test_ceiling_usual_figure_and_young_funds():
    assert growth(long_term=20.0)[9] == pytest.approx(10.8)
    assert growth("hybrid", long_term=20.0)[9] == pytest.approx(9.0)
    assert growth(usual=6.0)[9] == pytest.approx(5.4)
    assert growth(long_term=None, usual=8.0)[9] == pytest.approx(7.2)
    assert growth(long_term=None, usual=None) is None
    assert growth(long_term=-2.0)[9] == pytest.approx(-2.2)


# ── from the NAVs to the plan ────────────────────────────────────────────────
def navs(rate, months=180):
    """Month ends of a fund that earns rate(month) percent a year."""
    ret = [0] + [(1 + rate(m) / 100) ** (1 / 12) - 1 for m in range(months)]
    ends = pd.date_range("2011-12-31", periods=months + 1, freq="ME")
    nav = pd.Series(100 * np.cumprod(1 + np.array(ret)), ends)
    return pd.DataFrame({"nav": nav, "ret": nav.pct_change()})


@pytest.fixture
def rows(monkeypatch):
    ends = pd.date_range("2000-01-31", "2027-12-31", freq="ME")
    flat = pd.Series(.004, ends)
    for name in ("get_nifty_monthly", "get_debt_benchmark_monthly"):
        monkeypatch.setattr(G, name, lambda s: flat)
    monkeypatch.setattr(G, "get_rf_monthly", lambda: flat)

    def wave(m):
        return 6.5 - 2 * math.sin(2 * math.pi * m / 84)
    made = []
    for name, kind, rate in (
            ("Debt", "Debt Scheme - Corporate Bond Fund", wave),
            ("Equity", "Equity Scheme - Large Cap Fund", lambda m: 11),
            ("Hybrid", "Hybrid Scheme - Equity Savings", lambda m: 8),
            ("Gold", "Other Scheme - Gold ETF", lambda m: 9)):
        out = G.compute_metrics(navs(rate), kind, name)
        out.pop("_rolling_series")
        made.append({"Fund Name": name, "Fund Type": kind} | out)
    return made


def test_the_metrics_name_the_model_and_its_inputs(rows):
    by = {r["Fund Name"]: r for r in rows}
    assert {n: r["Forward_Model"] for n, r in by.items()} == {
        "Debt": "cycle", "Equity": "equity", "Hybrid": "hybrid", "Gold": "hybrid"}
    d = by["Debt"]
    assert d["Cycle_Low_3Y"] <= d["Now_CAGR_3Y"] <= d["Cycle_High_3Y"]
    assert abs(d["Half_Cycle_Months"] - 42) <= 1     # half of 84
    assert by["Equity"]["Long_Term_CAGR"] == pytest.approx(.11, abs=1e-3)
    assert np.isnan(G.compute_metrics(navs(lambda m: 11, 48), "equity")
                    ["Long_Term_CAGR"])
    import inspect
    columns = inspect.getsource(G.main)
    for c in ("Forward_Model", "Cycle_Low_3Y", "Cycle_High_3Y", "Now_CAGR_3Y",
              "Half_Cycle_Months", "Long_Term_CAGR"):
        assert f'"{c}"' in columns


@pytest.fixture
def plan(rows, tmp_path):
    path = tmp_path / "m.csv"
    pd.DataFrame(rows).to_csv(path, index=False)
    s = default_state()
    s.allocation_chunks = [
        AllocationChunk(a, b, [FundEntry(n, "debt", 100.0, pctile_cagr_3=7.0)
                               for n in ("Debt", "Equity", "Hybrid")])
        for a, b in ((1, 1), (2, 10), (11, 30))]
    s.funds = s.allocation_chunks[-1].funds
    s.return_chunks = [ReturnChunk(c.year_from, c.year_to, c.portfolio_yield())
                       for c in s.allocation_chunks]
    s.refresh_fund_figures(str(path))
    s.csv = path
    return s


def test_engine_screen_and_rates_agree(plan):
    e = Engine(plan)
    for c, r in zip(plan.allocation_chunks, plan.return_chunks):
        for f in c.funds:
            grown = math.prod(1 + e._fund_annual_return(f, y)
                              for y in range(c.year_from, c.year_to + 1))
            years = c.year_to - c.year_from + 1
            assert grown ** (1 / years) - 1 == pytest.approx(
                f.return_over(c.year_from, c.year_to) / 100)
        assert r.annual_return == pytest.approx(c.portfolio_yield())
    debt = plan.allocation_chunks[0].funds[0]
    assert len({e._fund_annual_return(debt, y) for y in range(1, 11)}) >= 6


def test_navs_follow_the_curve_month_by_month(plan, monkeypatch):
    seen, real = [], Engine._fund_monthly_factor

    def note(self, fund, fy, month=None):
        factor = real(self, fund, fy, month)
        if fund.name == "Debt":
            seen.append((month, factor))
        return factor
    monkeypatch.setattr(Engine, "_fund_monthly_factor", note)
    Engine(plan).run()
    debt = plan.allocation_chunks[0].funds[0]
    # From the first month of the plan, whatever month of the year that is
    assert [m for m, _ in seen[:40]] == list(range(40))
    for m, factor in seen[:360]:
        curve = fr.cycle_ahead(debt.cycle_low, debt.cycle_high, debt.now_cagr_3,
                               debt.half_cycle_months, m + .5)
        assert factor ** 12 - 1 == pytest.approx(curve / 100)
    # A year of months averages to the figure quoted for the year
    for y in range(1, 31):
        assert sum(debt.return_in_month(12 * y - 12 + m)
                   for m in range(12)) / 12 == pytest.approx(debt.return_in_year(y))


def test_equity_changes_by_year_of_the_plan(plan):
    f = plan.allocation_chunks[0].funds[1]
    assert f.return_in_month(59) == f.return_in_year(5)
    assert f.return_in_month(60) == f.return_in_year(6)


def test_a_saved_project_keeps_the_curves(plan):
    again = AppState.from_dict(plan.to_dict())
    for a, b in zip(again._every_fund(), plan._every_fund()):
        assert a.yearly_returns() == b.yearly_returns() is not None


def test_funds_without_a_model_earn_what_they_did():
    f = FundEntry("Old", "debt", 1.0, pctile_cagr_3=6.8)
    assert f.yearly_returns() is None
    assert f.return_in_year(1) == f.return_in_year(30) == 6.8
    assert f.return_over(1, 30) == 6.8
    assert FundEntry("Bare", "debt", 1.0).return_over(1, 9, default=7.0) == 7.0


def test_swaps_are_judged_on_the_same_returns(plan):
    df = A.load_and_filter(plan.csv, 60).set_index("Fund Name")
    for f in plan.allocation_chunks[0].funds:
        assert df.at[f.name, "plan_ret"] == pytest.approx(
            f.return_over(1, 30) / 100, abs=1e-6)


def test_the_hover_chart_draws(qtbot, plan):
    pytest.importorskip("PySide6")
    from swp_planner.gui.fund_dialog import RollingChartPopup
    w = RollingChartPopup()
    qtbot.addWidget(w)
    past = {"3Y": {"cagrs": [8, 7, 5, 4, 5, 7, 6.5], "stds": [1] * 7}}
    for f in plan.allocation_chunks[0].funds:
        w.update_chart(f.name, past, f)
        assert w.height() == w.HEIGHT + w.AHEAD_H and not w.grab().isNull()
        assert len(w._ahead()) == (3 if f.name == "Debt" else 1)
        # The line on show is the one the plan itself uses
        label, *_, used = w._ahead()[-1]
        assert label == w.USED
        assert used[-1][1] == pytest.approx(f.return_in_month(119))
        if f.name == "Debt":
            assert [v for _, v in used] == [
                f.return_in_month(m) for m in range(120)]
    w.update_chart("Old", past)
    assert w.height() == w.HEIGHT and not w.grab().isNull()


def test_the_hover_chart_is_in_the_middle_of_the_screen(qtbot, plan):
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtWidgets import QApplication

    from swp_planner.gui.fund_dialog import FundAllocationDialog
    d = FundAllocationDialog(plan)
    qtbot.addWidget(d)
    d._rolling_data = {f.name: {"3Y": {"cagrs": [8, 5, 4, 7], "stds": [1] * 4}}
                       for f in plan.allocation_chunks[0].funds}
    d.show()
    middle = d.screen().availableGeometry().center()
    for row in (1, len(d._row_fund_map) - 1):       # 0 is a heading
        d._on_cell_entered(row, 0)
        popup = d._chart_popup
        off = popup.frameGeometry().center() - middle
        assert popup.isVisible() and max(abs(off.x()), abs(off.y())) <= 3
    # It lies over the table: the mouse goes through, and leaving hides it
    assert popup.windowFlags() & Qt.WindowType.WindowTransparentForInput
    d._on_cell_entered(row, 1)
    assert not popup.isVisible()
    d._on_cell_entered(row, 0)
    QApplication.sendEvent(d.table.viewport(), QEvent(QEvent.Type.Leave))
    assert not popup.isVisible()
