"""Sharpe, Sortino, Calmar and Max_DD."""
import numpy as np
import pandas as pd
import pytest

from swp_planner.fund_filters import fund_score as FS
from swp_planner.funddata import get_funds_data as G

DEBT = "Debt Scheme - Short Duration Fund"
RF = 0.005


@pytest.fixture(autouse=True)
def flat_rates(monkeypatch):
    flat = pd.Series(RF, index=pd.date_range("2000-01-31", "2026-12-31",
                                             freq="ME"))
    monkeypatch.setattr(G, "get_rf_monthly", lambda: flat)
    monkeypatch.setattr(G, "get_debt_benchmark_monthly", lambda s: flat)


def metrics(returns):
    idx = pd.date_range(end="2026-12-31", periods=len(returns) + 1, freq="ME")
    nav = pd.Series(10 * np.cumprod([1, *(1 + np.asarray(returns))]), index=idx)
    return G.compute_metrics(
        pd.DataFrame({"nav": nav, "ret": nav.pct_change()}), DEBT)


def test_a_losing_fund_has_a_negative_calmar():
    m = metrics([-0.01, 0.002] * 18)
    assert m["Calmar_3Y"] < 0
    assert m["Combined_Ratio_3Y"] == 0.0


def test_calmar_is_annual_growth_over_the_worst_fall():
    r = [0.01] * 36
    r[10] = -0.05
    growth = (1.01 ** 35 * 0.95) ** (1 / 3) - 1
    m = metrics(r)
    assert m["Max_DD_3Y"] == pytest.approx(-0.05, abs=1e-4)
    assert m["Calmar_3Y"] == pytest.approx(growth / 0.05, rel=1e-3)


def test_a_fall_in_the_first_month_of_a_window_counts():
    assert metrics([0.01] * 30 + [-0.05] + [0.01] * 35)["Max_DD_3Y"] == (
        pytest.approx(-0.05, abs=1e-4))


def test_sortino_is_the_shortfall_below_the_risk_free_rate():
    r = np.array([0.02, 0.001, 0.009] * 12)
    down = np.sqrt((np.minimum(r - RF, 0) ** 2).mean() * 12)
    assert metrics(r)["Sortino_3Y"] == pytest.approx(
        (r.mean() - RF) * 12 / down, rel=1e-3)


def test_being_steadily_bad_is_not_low_risk():
    """The old formula saw no spread in the bad months and called it safe."""
    steady = metrics([0.02, 0.0] * 18)["Sortino_3Y"]
    assert 0 < steady < 10


@pytest.mark.parametrize("months, filled", [
    (20, {"SI"}), (36, {"3Y"}), (59, {"3Y"}), (60, {"3Y", "5Y"}),
    (120, {"3Y", "5Y", "7Y", "10Y"})])
def test_a_window_is_blank_until_the_fund_has_lived_through_it(months, filled):
    m = metrics([0.01, 0.002] * (months // 2) + [0.01] * (months % 2))
    for stem in ("Sharpe", "Sortino", "Calmar", "Max_DD", "Std_Dev"):
        got = {w for w in ("3Y", "5Y", "7Y", "10Y", "SI")
               if np.isfinite(m[f"{stem}_{w}"])}
        assert got == filled, stem


def test_a_young_fund_is_still_scored_and_says_how_young():
    got = FS.from_metrics_row(
        {k: str(v) for k, v in metrics([0.01, 0.002] * 10).items()})
    assert got["sortino"] is not None and got["volatility"] is not None
    assert got["window"] == "20m" and got["window_label"] == "SI"


@pytest.mark.parametrize("months, label",
                         [(36, "3Y"), (60, "5Y"), (84, "7Y"), (120, "10Y")])
def test_rolling_returns_cover_the_whole_window(months, label):
    m = metrics([1.07 ** (1 / 12) - 1] * (months + 30))
    for stem in ("Avg_CAGR", "Min_CAGR", "Pctile_CAGR"):
        assert m[f"{stem}_{label}"] == pytest.approx(0.07, abs=1e-4), stem


def test_rolling_drawdown_sees_a_fall_in_a_windows_first_month():
    r = [-0.05] + [0.01] * 35
    assert metrics(r)["Worst_Max_DD_3Y"] == pytest.approx(-0.05, abs=1e-4)
