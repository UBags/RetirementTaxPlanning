"""Full-year trailing returns, one-day jumps, and write-offs kept as losses."""
import numpy as np
import pandas as pd
import pytest

from swp_planner.funddata import get_funds_data as G

DEBT = "Debt Scheme - Credit Risk Fund"


def series(rate=0.06, start="2016-01-01", end="2026-12-21", events=()):
    """Daily NAV growing at `rate`, times each (date, factor) from that date."""
    d = pd.bdate_range(start, end)
    nav = 10 * (1 + rate) ** ((d - d[0]).days / 365.25)
    df = pd.DataFrame({"date": d, "nav": np.asarray(nav)})
    for day, factor in events:
        df.loc[df["date"] >= day, "nav"] *= factor
    return df


def feed(monkeypatch, df):
    data = [{"date": d.strftime("%d-%m-%Y"), "nav": f"{n:.6f}"}
            for d, n in zip(df["date"], df["nav"])]
    monkeypatch.setattr(G, "_get_json", lambda url: {"data": data[::-1]})


@pytest.mark.parametrize("end", ["2026-12-21", "2026-12-02", "2026-11-30"])
def test_a_year_is_a_year_whatever_day_it_is_run(end):
    got = G.trailing_returns(series(end=end), True)
    for y in G.TRAILING_YEARS:
        assert got[f"{y}Y_CAGR"] == pytest.approx(0.06, abs=4e-4)


def test_history_shorter_than_the_period_gives_no_return():
    got = G.trailing_returns(series(start="2022-01-03"), True)
    assert np.isfinite(got["3Y_CAGR"]) and np.isnan(got["5Y_CAGR"])


def test_jumps_come_out_of_only_the_periods_that_contain_them():
    df = series(events=[("2020-04-24", 0.5), ("2022-03-31", 2.08)])
    got = G.trailing_returns(df, True)
    assert got["5Y_CAGR"] > 0.20
    assert got["1Y_CAGR"] == got["1Y_CAGR_No_Jumps"]
    for y in (1, 5, 7, 10):
        assert got[f"{y}Y_CAGR_No_Jumps"] == pytest.approx(0.06, abs=2e-3)


def test_equity_funds_get_no_jump_free_return():
    assert np.isnan(G.trailing_returns(series(), False)["5Y_CAGR_No_Jumps"])


def test_accrual_across_a_hole_in_the_data_is_not_a_jump():
    df = series()
    df = df[(df["date"] < "2024-01-01") | (df["date"] > "2024-06-01")]
    got = G.trailing_returns(df, True)
    assert got["5Y_CAGR_No_Jumps"] == got["5Y_CAGR"]


def test_a_debt_write_off_stays_a_loss_and_is_flagged(monkeypatch):
    feed(monkeypatch, series(events=[("2023-05-10", 0.3)]))
    df = G._nav_history_frame("1", debt=True)
    assert G.trailing_returns(df, True)["5Y_CAGR"] < -0.10
    assert G.nav_flags(df, True).startswith("2023-05-10 fell 70.0%")


@pytest.mark.parametrize("factor", [100, 10, 1 / 10])
def test_a_round_unit_change_is_still_corrected_and_flagged(monkeypatch,
                                                            factor):
    feed(monkeypatch, series(events=[("2023-05-10", factor)]))
    df = G._nav_history_frame("1", debt=True)
    assert G.trailing_returns(df, True)["5Y_CAGR"] == pytest.approx(
        0.06, abs=5e-3)
    assert "2023-05-10 unit change" in G.nav_flags(df, True)


def test_other_funds_keep_the_old_correction(monkeypatch):
    feed(monkeypatch, series(events=[("2023-05-10", 0.2)]))
    df = G._nav_history_frame("1")
    assert G.trailing_returns(df, False)["5Y_CAGR"] == pytest.approx(
        0.06, abs=5e-3)
    assert "unit change" in G.nav_flags(df, False)


def test_process_fund_carries_the_new_columns(monkeypatch):
    feed(monkeypatch, series(events=[("2022-03-31", 1.15)]))
    flat = pd.Series(0.005, index=pd.date_range("2000-01-31", "2026-12-31",
                                                freq="ME"))
    monkeypatch.setattr(G, "get_rf_monthly", lambda: flat)
    monkeypatch.setattr(G, "get_debt_benchmark_monthly", lambda s: flat)
    row, err = G.process_fund(
        {"Fund Type": DEBT, "Fund Name": "X", "AMFI Code": "1"}, {})
    assert err is None
    assert row["5Y_CAGR"] > row["5Y_CAGR_No_Jumps"] > 0.05
    assert row["NAV_Flags"] == "2022-03-31 rose 15.0%"


def test_a_fund_that_stopped_reporting_gets_no_returns(monkeypatch):
    feed(monkeypatch, series(end="2021-03-12"))
    monkeypatch.setattr(G, "_navs_reach", pd.Timestamp("2026-12-23"))
    _, err = G.process_fund(
        {"Fund Type": DEBT, "Fund Name": "X", "AMFI Code": "147675"}, {})
    assert err.startswith("last NAV is 2021-03-12") and "147675" in err
