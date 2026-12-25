# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Which benchmark Alpha, Beta and Treynor are measured against."""
import numpy as np
import pandas as pd
import pytest

from swp_planner.funddata import get_funds_data as G


@pytest.mark.parametrize("fund_type, name, kind", [
    ("Equity Scheme - Large Cap Fund", "", "equity"),
    ("Equity Schemes - Mid Cap Fund", "", "equity"),        # SEBI's 2026 name
    ("Equity Scheme - ELSS", "", "equity"),
    ("equity", "", "equity"),
    ("Hybrid Scheme - Aggressive Hybrid Fund", "", "hybrid"),
    ("Hybrid Schemes - Equity Savings Fund", "", "hybrid"),
    ("Hybrid Scheme - Arbitrage Fund", "", "hybrid"),
    ("Hybrid Scheme - Dynamic Asset Allocation or Balanced Advantage", "",
     "hybrid"),
    ("Solution Oriented Scheme - Retirement Fund", "", "hybrid"),
    ("Debt Scheme - Corporate Bond Fund", "", "debt"),
    ("Income/Debt Oriented Schemes - Short Term Fund", "", "debt"),
    ("Tax Efficient Income", "", "debt"),
    ("", "", "debt"),
    ("Index Funds - Equity", "UTI Nifty 50 Index Fund", "equity"),
    ("Other Scheme - Index Funds", "SBI Nifty PSU Bank Index Fund", "equity"),
    ("Other Scheme - Index Funds", "HDFC Nifty SDL Oct 2036 Index Fund", "debt"),
    ("Other Scheme - Index Funds", "Axis Nifty Dec 2030 Index Fund", "debt"),
    ("Other Scheme - Index Funds",
     "ICICI Prudential Nifty 5 yr Benchmark G-SEC Index Fund", "debt"),
    ("Other Scheme - Other ETFs", "Kotak Nifty 50 ETF", "equity"),
    ("Other Scheme - Gold ETF", "SBI Gold ETF", "debt"),
    ("Other Scheme - FoF Domestic", "BHARAT Bond FOF - April 2033", "debt"),
    ("Other Scheme - FoF Domestic", "HSBC Aggressive Hybrid Active FOF",
     "hybrid"),
    ("Other Scheme - FoF Overseas", "Franklin U.S. Opportunities FoF",
     "equity"),
    ("Other Scheme - FoF Overseas",
     "Invesco India Invesco Global Equity Income Fund of Fund", "equity"),
    ("Other Scheme - FoF Domestic", "HDFC Income Plus Arbitrage Active FOF",
     "debt"),
    ("Other Scheme - FoF Domestic", "ABC Equity Savings Hybrid FOF", "hybrid"),
])
def test_the_benchmark_follows_the_category(fund_type, name, kind):
    assert G.benchmark_kind(fund_type, name) == kind


@pytest.fixture
def market(monkeypatch):
    """Ten years of a Nifty, a debt index and a flat risk-free rate."""
    ends = pd.date_range("2016-01-31", periods=121, freq="ME")
    rng = np.random.default_rng(1)
    m = {"nifty": pd.Series(rng.normal(.01, .05, 121), ends),
         "debt": pd.Series(rng.normal(.006, .006, 121), ends),
         "rf": pd.Series(.005, ends)}
    for f, k in (("get_nifty_monthly", "nifty"),
                 ("get_debt_benchmark_monthly", "debt")):
        monkeypatch.setattr(G, f, lambda start, k=k: m[k][m[k].index >= start])
    monkeypatch.setattr(G, "get_rf_monthly", lambda: m["rf"])
    return m


def metrics(ret, fund_type):
    nav = 100 * (1 + ret.where(ret.index > ret.index[0], 0)).cumprod()
    return G.compute_metrics(
        pd.DataFrame({"nav": nav, "ret": nav.pct_change()}), fund_type)


@pytest.mark.parametrize("fund_type, share", [
    ("Equity Scheme - Large Cap Fund", 1.0),
    ("Hybrid Scheme - Aggressive Hybrid Fund", .65),
    ("Debt Scheme - Corporate Bond Fund", 0.0)])
def test_a_fund_that_is_its_benchmark_has_beta_one_and_no_alpha(
        market, fund_type, share):
    ret = share * market["nifty"] + (1 - share) * market["debt"]
    out = metrics(ret, fund_type)
    assert out["Beta_10Y"] == pytest.approx(1, abs=1e-3)
    assert out["Alpha_10Y"] == pytest.approx(0, abs=1e-3)
    assert np.isfinite(out["Treynor_10Y"])


@pytest.mark.parametrize("fund_type", ["Equity Scheme - Large Cap Fund",
                                       "Hybrid Scheme - Arbitrage Fund"])
def test_without_the_nifty_they_are_blank_and_the_rest_is_not(market, fund_type):
    ret = market["nifty"].copy()
    full = metrics(ret, fund_type)
    market["nifty"] = pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    out = metrics(ret, fund_type)
    regression = {"Alpha_10Y", "Beta_10Y", "Treynor_10Y"}
    assert all(np.isnan(out[k]) for k in regression)
    for k in set(full) - regression:
        assert out[k] == full[k] or pd.isna(out[k]) and pd.isna(full[k]), k


# NSE Fixed Income Indices Dashboard, NIFTY Composite Debt Index:
# month -> total return over 1, 3, 6 and 12 months, percent.
PUBLISHED = {
    "2025-04": (1.72, 3.53, 5.31, 10.55), "2025-08": (-.79, -.88, 3.43, 6.93),
    "2025-10": (.63, .43, 1.38, 6.76), "2026-01": (-.25, -.05, .37, 4.90),
    "2026-02": (.75, .35, 1.93, 5.43), "2026-03": (-1.37, -.88, -.06, 2.42),
    "2026-06": (2.25, 2.77, 1.86, 2.97), "2026-07": (-.15, 2.22, 1.97, 2.35),
    "2026-08": (-.45, 1.64, .76, 2.71), "2026-09": (-.57, -1.17, 1.58, 1.51),
    "2026-10": (-.93, -1.93, .24, -.05), "2026-11": (.87, -.64, 1.00, .47),
}


def test_the_debt_index_table_agrees_with_every_published_return():
    table = pd.Series(G.NIFTY_DEBT_MONTHLY_PCT)
    assert list(table.index) == [
        str(m) for m in pd.period_range(table.index[0], table.index[-1], freq="M")]
    checked = 0
    for month, returns in PUBLISHED.items():
        end = table.index.get_loc(month) + 1
        for n, expected in zip((1, 3, 6, 12), returns):
            if end >= n:
                got = ((1 + table.iloc[end - n:end] / 100).prod() - 1) * 100
                assert got == pytest.approx(expected, abs=.03), (month, n)
                checked += 1
    assert checked == 40


def test_the_debt_index_has_every_month_once():
    s = G._debt_index_monthly()
    assert s.index.equals(pd.date_range(s.index[0], s.index[-1], freq="ME"))
    assert s["2026-02-28"] == .0075             # not the half month of prices


def test_months_still_to_be_added_are_named():
    assert G._missing_debt_months(pd.Timestamp("2026-12-24")) == []
    assert G._missing_debt_months(pd.Timestamp("2027-02-01")) == [
        "2026-12", "2027-01"]


@pytest.mark.parametrize("fund_type, share", [
    ("Hybrid Scheme - Aggressive Hybrid Fund", .65),
    ("Debt Scheme - Corporate Bond Fund", 0.0)])
def test_months_without_the_debt_index_are_left_out(market, fund_type, share):
    ret = share * market["nifty"] + (1 - share) * market["debt"]
    market["debt"] = market["debt"].iloc[:-10]
    out = metrics(ret, fund_type)
    assert out["Beta_10Y"] == pytest.approx(1, abs=1e-3)
    assert out["Alpha_10Y"] == pytest.approx(0, abs=1e-3)


@pytest.mark.parametrize("fund_type, name, hit", [
    ("Hybrid Scheme - Arbitrage Fund", "Kotak Arbitrage", True),
    ("Hybrid Schemes - Arbitrage Fund", "Kotak Arbitrage", True),
    ("arbitrage", "", True),
    ("Tax Efficient Income", "", True),
    ("Other Scheme - FoF Domestic", "HDFC Income Plus Arbitrage Active FoF", True),
    ("Fund of Funds Scheme (Domestic)", "Axis Income Plus Arbitrage FOF", True),
    ("Other Scheme - FoF Domestic", "BHARAT Bond FOF - April 2033", False),
    ("Hybrid Scheme - Equity Savings", "Kotak Equity Savings", False),
    ("Debt Scheme - Liquid Fund", "", False)])
def test_who_pays_stt(fund_type, name, hit):
    assert G.pays_stt(fund_type, name) is hit
