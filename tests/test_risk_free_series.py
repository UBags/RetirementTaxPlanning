"""The overnight-fund risk-free series behind Sharpe, Sortino and Alpha."""
import numpy as np
import pandas as pd
import pytest

from swp_planner.funddata import get_funds_data as G


@pytest.fixture
def funds(monkeypatch):
    """Every overnight code earns 5%; a test may swap one for something else."""
    days = pd.date_range("2013-01-01", "2026-11-30")
    steady = 1000 * 1.05 ** (np.arange(len(days)) / 365.25)
    navs = {c: pd.Series(steady.copy(), index=days) for c in G.OVERNIGHT_CODES.values()}

    def answer(url):
        nav = navs[int(url.rsplit("/", 1)[1])]
        return {"data": [{"date": f"{d:%d-%m-%Y}", "nav": f"{v:.6f}"}
                         for d, v in nav.items()][::-1]}
    monkeypatch.setattr(G, "_get_json", answer)
    monkeypatch.setattr(G, "_nav_db", None)
    monkeypatch.setattr(G, "_rf_cache", None)
    return navs


def annual(rf, year):
    return (1 + rf[rf.index.year == year]).prod() - 1


def test_funds_with_an_early_start_are_used_from_2018_on(funds):
    for name, code in G.OVERNIGHT_CODES.items():       # all but one unusable
        if name != "HDFC Overnight Fund":
            funds[code] *= 0
    rf = G.get_rf_monthly()
    assert annual(rf, 2020) == pytest.approx(0.05, abs=1e-3)
    assert rf["2017-12-31"] == pytest.approx(0.06 / 12)     # repo before that


def test_an_equity_fund_among_the_codes_changes_nothing(funds, caplog):
    code = G.OVERNIGHT_CODES["SBI Overnight Fund"]
    rng = np.random.default_rng(1)
    funds[code] = pd.Series(
        10 * np.cumprod(1 + rng.normal(5e-4, .01, len(funds[code]))),
        index=funds[code].index)
    rf = G.get_rf_monthly()
    assert annual(rf, 2024) == pytest.approx(0.05, abs=1e-3)
    assert f"code {code}" in caplog.text and "Wrong code?" in caplog.text


def test_a_unit_consolidation_does_not_reach_the_rate(funds):
    code = G.OVERNIGHT_CODES["ICICI Prudential Overnight Fund"]
    funds[code] = funds[code].where(funds[code].index >= "2022-08-17",
                                    funds[code] / 10)
    rf = G.get_rf_monthly()
    assert annual(rf, 2022) == pytest.approx(0.05, abs=1e-3)
