# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""The report, the allocation file and the fund window show the same figures."""
import json

import pandas as pd
import pytest

from swp_planner.core.models import AllocationChunk, FundEntry, empty_state
from swp_planner.optimiser import allocate_funds as A
from tests.test_fund_limits import LOOSE, metrics, period  # noqa: F401


@pytest.fixture
def past(metrics):  # noqa: F811
    """Metrics with a worse past, and with averages above what is ahead."""
    df = pd.read_csv(metrics)
    for w in (3, 5, 7, 10):
        df[f"Max_Std_Dev_{w}Y"] = df["Std_Dev_5Y"] * 2
        df[f"Worst_Max_DD_{w}Y"] = -.05
    low = df["Avg_CAGR_3Y"] - .02
    df = df.assign(Forward_Model="cycle", Cycle_Low_3Y=low,
                   Cycle_High_3Y=low + .03, Now_CAGR_3Y=low + .01,
                   Half_Cycle_Months=24.0, Long_Term_CAGR=df["Avg_CAGR_3Y"],
                   Latest_NAV=10.0)
    df.to_csv(metrics, index=False)
    return metrics


def test_one_set_of_figures(past, tmp_path):
    out = tmp_path / "out"
    r, = A.allocate_chunks(str(past), [period(1, 30, 5.9, **LOOSE)], 100.0,
                           str(out), pulp_commonality=True, min_credit=0,
                           category_quality=False, auto_risk=True)
    assert r["success"], r["error"]
    d, w = r["df_input"], r["weights"]
    s = empty_state()
    c = AllocationChunk(1, 30, [FundEntry(n, "debt", x * 100)
                                for n, x in zip(d["Fund Name"], w) if x > 1e-4])
    s.allocation_chunks = [c]
    s.import_fund_metrics(str(past))
    window = {f.name: (f.return_over(1, 30), f.std_dev, abs(f.max_dd) * 100)
              for f in c.funds}

    html = next(out.glob("*.html")).read_text(encoding="utf-8")
    shown = json.JSONDecoder().raw_decode(
        html[html.index("const C = ") + len("const C = "):])[0][0]
    assert len(shown["funds"]) == len(window)
    for f in shown["funds"]:
        assert (f["ret"], f["std"], f["dd"]) == pytest.approx(
            window[f["name"]], abs=.006)
        assert f["ever_std"] > f["std"] and f["ever_dd"] == 5.0
    mean = [sum(f.allocation * window[f.name][k] for f in c.funds) / 100
            for k in range(3)]
    assert (shown["achieved_ret"], shown["wtd_std"], shown["wtd_dd"]
            ) == pytest.approx(mean, abs=.002)
    assert c.portfolio_yield() * 100 == pytest.approx(mean[0], abs=.002)

    total = pd.read_csv(next(out.glob("allocation_chunk*.csv"))).iloc[-1]
    assert (total["Worst_Exp_Ret_%"], total["Std_Dev_used"],
            -total["Max_DD_used"]) == pytest.approx(mean, abs=.002)
