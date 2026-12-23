"""The category_quality switch: off changes nothing, on prefers good funds."""
import importlib.util
import json
import pathlib

import numpy as np
import pandas as pd
import pytest

from swp_planner.fund_filters import fund_score as FS
from swp_planner.optimiser import allocate_funds as A

CATS = ["Debt Scheme - Corporate Bond Fund", "Debt Scheme - Short Duration Fund",
        "Hybrid Scheme - Arbitrage Fund", "Equity Scheme - Large Cap Fund"]
CHUNKS = [dict(year_from=1 + 10 * i, year_to=10 + 10 * i, min_return=6.9,
               max_std_dev=3, max_dd=5, max_per_fund=12, min_per_fund=2,
               max_per_type=45, min_history=5, max_fund_std=5, max_fund_dd=9,
               max_per_amc=30) for i in range(2)]


@pytest.fixture
def metrics(tmp_path):
    """Pairs of funds alike in return and risk, one with the better Sharpe."""
    rows = []
    for c, cat in enumerate(CATS):
        for i in range(12):
            good = i % 2
            std = .008 + .0004 * (i // 2) + .002 * c + .00002 * good
            row = {"Fund Name": f"Amc{i} {cat.split(' - ')[1]} {i}",
                   "Fund Type": cat, "History_Months": 130,
                   "Worst_Exp_Ret_%": .07}
            for w in ("3Y", "5Y", "7Y", "10Y"):
                row |= {f"Avg_CAGR_{w}": .068 + .0006 * (i // 2),
                        f"{w}_CAGR": .07, f"Max_Std_Dev_{w}": std,
                        f"Std_Dev_{w}": std, f"Worst_Max_DD_{w}": -.01,
                        f"Max_DD_{w}": -.01, f"Sharpe_{w}": 1 + good + i / 100,
                        f"Sortino_{w}": 2.0, f"Calmar_{w}": 3.0,
                        f"Combined_Ratio_{w}": 2.4}
            rows.append(row)
    path = tmp_path / "Fund_Metrics_Output.csv"
    pd.DataFrame(rows).to_csv(path, index=False)
    return path


def good_share(result):
    """Share of the debt and hybrid money in the better fund of each pair."""
    df, w = result["df_input"], result["weights"]
    ranked = ~df["Fund Type"].str.startswith("Equity").to_numpy()
    good = df["Sharpe_5Y"].to_numpy() >= 2
    return w[ranked & good].sum() / w[ranked].sum()


@pytest.mark.parametrize("how", [dict(pulp_commonality=True),
                                 dict(frontier_walk=True), dict()])
def test_every_method_prefers_better_funds_only_when_on(metrics, tmp_path, how):
    off, on = (A.allocate_chunks(str(metrics), CHUNKS, 100.0,
                                 str(tmp_path / str(q)), category_quality=q,
                                 pulp_max_portfolios=3, **how)
               for q in (False, True))
    for a, b in zip(off, on):
        assert a["success"] and b["success"]
        assert good_share(b) > max(.9, good_share(a))
        df, w = b["df_input"], b["weights"]
        assert w.sum() == pytest.approx(1, abs=1e-3)
        assert w.max() <= .12 + 1e-6
        assert np.dot(w, df["adj_ret"]) >= .069 - 1e-6
        # it does not buy quality with much more risk
        risk = [np.dot(r["weights"], r["df_input"]["adj_std"]) for r in (a, b)]
        assert risk[1] < risk[0] * 1.10


def test_off_leaves_the_universe_as_it_was(metrics):
    df = A.load_and_filter(str(metrics), 60)
    assert "risk_discount" not in df and (df["adj_quality"] == 2.4).all()
    risk = np.array([1.0] * len(df))
    assert A._counted_risk(df, risk) is risk


def test_the_best_fund_counts_ten_percent_less_risk_at_most(metrics):
    df = A.load_and_filter(str(metrics), 60, True)
    assert df["risk_discount"].between(.9, 1).all()
    assert (df.loc[df["Fund Type"].str.startswith("Equity"),
                   "adj_quality"] == .5).all()


def test_the_switch_reads_the_configuration(monkeypatch):
    seen = {}
    monkeypatch.setattr(type(A.config), "get",
                        lambda self, k, d=None: seen.get(k, d))
    assert A.use_category_quality() is False
    for value, want in ((True, True), ("true", True), (1, True), (False, False)):
        seen["category_quality"] = value
        assert A.use_category_quality() is want
    assert A.use_category_quality(False) is False


def test_percentiles_are_within_category_and_missing_is_last():
    cat = "Debt Scheme - Liquid Fund"
    rows = [{"Fund Type": cat, "Sharpe_5Y": s} for s in (4, 3, 2, 1, "")]
    rows += [{"Fund Type": "Debt Scheme - Gilt Fund", "Sharpe_5Y": s / 10}
             for s in (1, 2, 3, 4, 5)]
    rows += [{"Fund Type": "Equity Scheme - ELSS", "Sharpe_5Y": 9},
             {"Fund Type": None, "Sharpe_5Y": 9}]
    q = FS.sharpe_percentiles(rows)
    assert q[:5] == sorted(q[:5], reverse=True) and q[4] == 0
    assert q[9] == max(q[5:10]) > .8            # best gilt, though its Sharpe
    assert q[10:] == [.5, .5]                   # is below every liquid fund's


def test_comparison_script(metrics, tmp_path, capsys):
    p = pathlib.Path(__file__).parent.parent / "scripts" / "compare_quality.py"
    spec = importlib.util.spec_from_file_location("compare_quality", p)
    cq = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cq)
    params = tmp_path / "allocation_params.json"
    params.write_text(json.dumps(dict(total_money=200.0, chunks=CHUNKS,
                                      mode="coarse")))
    before = metrics.read_bytes(), params.read_bytes()
    assert cq.main(["--params", str(params), "--out",
                    str(tmp_path / "cmp")]) == 0
    out = capsys.readouterr().out
    assert "PuLP" in out and "money that moves" in out and "IN " in out
    assert (metrics.read_bytes(), params.read_bytes()) == before
