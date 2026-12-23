# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Neither a fund nor the portfolio goes over the volatility and worst-fall
limits of a period."""
import pandas as pd
import pytest

from swp_planner.config.chunk_defaults import MAX_FUND_DD_PCT, MAX_FUND_STD_PCT
from swp_planner.optimiser import allocate_funds as A

TYPES = ["Debt Scheme - Liquid Fund", "Debt Scheme - Money Market Fund",
         "Debt Scheme - Short Duration Fund", "Hybrid Scheme - Arbitrage Fund"]


def row(name, kind, ret, std, dd, rolling=1.5):
    """`rolling` is how much worse the worst rolling window was."""
    r = {"Fund Name": name, "Fund Type": kind, "History_Months": 130,
         "Worst_Exp_Ret_%": ret}
    for w in ("3Y", "5Y", "7Y", "10Y"):
        r |= {f"Avg_CAGR_{w}": ret, f"{w}_CAGR": ret,
              f"Std_Dev_{w}": std, f"Max_Std_Dev_{w}": std * rolling,
              f"Max_DD_{w}": -dd, f"Worst_Max_DD_{w}": -dd * rolling,
              f"Sharpe_{w}": 1.0, f"Sortino_{w}": 2.0, f"Calmar_{w}": 3.0,
              f"Combined_Ratio_{w}": 2.4}
    return r


@pytest.fixture
def metrics(tmp_path):
    rows = [row(f"Amc{4 * t + i} Steady {t}{i}", kind, .064 + .001 * i,
                .006 + .001 * i, .002)
            for t, kind in enumerate(TYPES) for i in range(6)]
    rows += [row("Shaky One", "Debt Scheme - Credit Risk Fund", .085, .0205, .01),
             row("Faller One", "Debt Scheme - Dynamic Bond", .085, .012, .023),
             row("Edge One", "Debt Scheme - Medium Duration Fund",
                 .085, .02, .0225)]
    path = tmp_path / "Fund_Metrics_Output.csv"
    pd.DataFrame(rows).to_csv(path, index=False)
    return path


def period(a, b, ret, **over):
    return dict(year_from=a, year_to=b, min_return=ret, max_std_dev=3,
                max_dd=5, max_per_fund=12, min_per_fund=2, max_per_type=45,
                min_history=5, max_per_amc=30) | over


def allocate(metrics, tmp_path, *chunks):
    return A.allocate_chunks(str(metrics), list(chunks), 100.0,
                             str(tmp_path / "out"), pulp_commonality=True,
                             pulp_max_portfolios=3, category_quality=False,
                             min_credit=0)


def picked(r):
    assert r["success"], r["error"]
    return set(r["df_input"]["Fund Name"][r["weights"] > 1e-4])


def test_the_defaults():
    assert (MAX_FUND_STD_PCT, MAX_FUND_DD_PCT) == (2.0, 2.25)


def test_funds_over_a_limit_are_left_out_and_one_on_it_is_not(metrics, tmp_path):
    # 7.0% needs a high-return fund: only the one exactly on both limits is left.
    one, = allocate(metrics, tmp_path, period(1, 30, 7.0))
    assert "Edge One" in picked(one)
    assert not picked(one) & {"Shaky One", "Faller One"}


def test_zero_means_no_limit_and_each_period_has_its_own(metrics, tmp_path):
    a, b = allocate(metrics, tmp_path,
                    period(1, 15, 7.2, max_fund_std=0, max_fund_dd=0),
                    period(16, 30, 6.6, max_fund_std=1.0, max_fund_dd=1.0))
    assert picked(a) & {"Shaky One", "Faller One"}
    assert not picked(b) & {"Shaky One", "Faller One", "Edge One"}


def test_an_impossible_target_says_how_far_the_limits_reach(metrics, tmp_path):
    r, = allocate(metrics, tmp_path, period(1, 30, 7.5))
    assert not r["success"]
    assert "Years 1-30" in r["error"] and "7.50% was asked for" in r["error"]
    best = float(r["error"].split("at most ")[1].split("%")[0])
    ok, = allocate(metrics, tmp_path, period(1, 30, best - .02))
    assert ok["success"]


def test_a_period_with_no_funds_left_says_so(metrics, tmp_path):
    r, = allocate(metrics, tmp_path, period(1, 30, 6.5, max_fund_std=.1))
    assert not r["success"] and "only 0 funds" in r["error"]


def test_a_suggested_swap_keeps_to_the_limits(metrics, tmp_path):
    r, = allocate(metrics, tmp_path, period(1, 30, 7.0, max_fund_std=0,
                                            max_fund_dd=0))
    # Same portfolio, now judged as if the period had the usual limits.
    r["chunk"].update(max_fund_std=1.0, max_fund_dd=1.0)
    for a in A._substitution_advisor([r], 100.0):
        for s in a["substitutions"]:
            if s["candidate"]:
                assert "Steady" in s["candidate"]["name"]


def shares(r, col, swaps=()):
    """Weight per fund type or fund house, once the swaps are made."""
    df = r["df_input"].set_index("Fund Name")
    w = {n: x for n, x in zip(r["df_input"]["Fund Name"], r["weights"]) if x > 0}
    for s in swaps:
        w[s["candidate"]["name"]] = w.pop(s["outlier_name"])
    return pd.Series(w).groupby(df[col]).sum()


@pytest.mark.parametrize("col, limit", [("AMC", "max_per_amc"),
                                        ("Fund Type", "max_per_type")])
def test_swaps_leave_house_and_type_limits_kept(tmp_path, col, limit):
    """The best replacement belongs to a house (or type) that is already full."""
    kinds = [f"Debt Scheme - Kind {k}" for k in "ABCDEFGHIJKLMN"]
    full_type = col == "Fund Type"
    rows = [row(f"House{i} Steady", kinds[i], .065, .008, .002)
            for i in range(10)]
    rows += [row("House0 Second", kinds[0] if full_type else kinds[10],
                 .065, .008, .002),
             # the tempting ones: same house or same type as the pair above
             row("House20 Best" if full_type else "House0 Best",
                 kinds[0] if full_type else kinds[11], .069, .009, .002),
             row("House20 Next" if full_type else "House0 Next",
                 kinds[0] if full_type else kinds[12], .068, .009, .002),
             row("House21 Other", "Debt Scheme - Other One", .067, .009, .002),
             row("House22 Other", "Debt Scheme - Other Two", .066, .009, .002),
             row("House30 Shaky", "Debt Scheme - Credit Risk", .07, .022, .02),
             row("House31 Shaky", "Debt Scheme - Dynamic Bond", .07, .022, .02)]
    path = tmp_path / "m.csv"
    pd.DataFrame(rows).to_csv(path, index=False)
    r, = allocate(path, tmp_path, period(1, 30, 6.4, max_per_type=100,
                                         max_per_amc=100, **LOOSE))
    held = [f"House{i} Steady" for i in range(10)] + ["House0 Second",
            "House30 Shaky", "House31 Shaky"]
    r["weights"] = r["df_input"]["Fund Name"].map(
        lambda n: 1 / len(held) if n in held else 0.0).to_numpy()
    r["chunk"].update({"max_per_type": 100, "max_per_amc": 100, limit: 16})
    assert shares(r, col).max() <= .16
    swaps = [s for a in A._substitution_advisor([r], 100.0)
             for s in a["substitutions"] if s["candidate"]]
    assert {s["outlier_name"] for s in swaps} == {"House30 Shaky", "House31 Shaky"}
    assert shares(r, col, swaps).max() <= .16


# ── the whole portfolio ──────────────────────────────────────────────────────
def risk(r):
    std, dd = A._latest_risk(r["df_input"])
    return (100 * float((r["weights"] * std).sum()),
            100 * float((r["weights"] * dd).sum()))


LOOSE = dict(max_fund_std=0, max_fund_dd=0)


def test_the_portfolio_limits_hold_in_every_period(metrics, tmp_path):
    free, = allocate(metrics, tmp_path, period(1, 30, 7.0, **LOOSE))
    std, dd = risk(free)
    a, b = allocate(metrics, tmp_path,
                    period(1, 15, 7.0, max_std_dev=std + .01, max_dd=dd + .01,
                           **LOOSE),
                    period(16, 30, 6.6, max_std_dev=.80, max_dd=.21, **LOOSE))
    for r, s, d in ((a, std + .01, dd + .01), (b, .80, .21)):
        assert r["success"], r["error"]
        assert risk(r)[0] <= s + 1e-4 and risk(r)[1] <= d + 1e-4


@pytest.mark.parametrize("tight", [{"max_std_dev": .84}, {"max_dd": .25}])
def test_a_target_over_the_portfolio_limits_is_refused_with_real_numbers(
        metrics, tmp_path, tight):
    r, = allocate(metrics, tmp_path, period(1, 30, 7.0, **LOOSE | tight))
    assert not r["success"] and "7.00% was asked for" in r["error"]
    # the return it names can be had within the limits, and barely more cannot
    best = float(r["error"].split("lower Min Ret% to ")[1].split("%")[0])
    ok, = allocate(metrics, tmp_path, period(1, 30, best, **LOOSE | tight))
    assert ok["success"], ok["error"]
    over, = allocate(metrics, tmp_path, period(1, 30, best + .02, **LOOSE | tight))
    assert not over["success"]
    # and so can the target, within the limits it names
    std, dd = (float(x.split("%")[0])
               for x in r["error"].split("of at least ")[1:])
    ok, = allocate(metrics, tmp_path,
                   period(1, 30, 7.0, max_std_dev=std, max_dd=dd, **LOOSE))
    assert ok["success"], ok["error"]


def test_limits_no_mix_can_meet_say_so(metrics, tmp_path):
    r, = allocate(metrics, tmp_path, period(1, 30, 6.0, max_std_dev=.1))
    assert not r["success"] and "no mix" in r["error"]


# ── The Allocate Capital window ──────────────────────────────────────────────
def dialog(qtbot, tmp_path, params):
    metrics_file = tmp_path / "m.csv"
    metrics_file.write_text("Fund Name,History_Months\nA,120\n")
    pytest.importorskip("PySide6", reason="Qt not available")
    from swp_planner.core.models import default_state
    from swp_planner.gui import main as gui
    s = default_state()
    s.allocation_params = params
    cls = next(c for c in vars(gui).values()
               if isinstance(c, type) and c.__name__ == "AllocateCapitalDialog")
    d = cls(metrics_file, tmp_path, s)
    qtbot.addWidget(d)
    return d


def limits(d):
    return [(c["max_fund_std"], c["max_fund_dd"]) for c in d.chunk_table.get_data()]


OLD = period(1, 30, 7.0, max_fund_std=1.5, max_fund_dd=1.5)


def test_an_old_coarse_plan_takes_the_new_defaults(qtbot, tmp_path):
    d = dialog(qtbot, tmp_path, {"mode": "coarse", "chunks": [OLD]})
    assert limits(d) == [(2.0, 2.25)]
    assert {"max_fund_std", "max_fund_dd", "max_std_dev", "max_dd"} <= {c[0] for c in d._COLUMNS}


def test_limits_someone_chose_are_kept(qtbot, tmp_path):
    for saved in ({"mode": "coarse", "fund_limits_set": True}, {"mode": "fine"}):
        d = dialog(qtbot, tmp_path, saved | {"chunks": [OLD]})
        assert limits(d) == [(1.5, 1.5)]


def test_the_window_shows_why_a_period_failed(qtbot, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    said = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a: said.append(a[2]))
    d = dialog(qtbot, tmp_path, None)
    d._log("  ✗  Years 1-15: from an earlier run")
    d._log_start = len(d.log_area.toPlainText())
    d._log("  ✗  Years 16-30: funds can return at most 7.10% a year")
    d._on_finished(1, "")
    assert said == ["Years 16-30: funds can return at most 7.10% a year"]


def test_a_plan_saved_with_the_old_settings_runs_the_one_way_there_is(
        qtbot, tmp_path, monkeypatch):
    from swp_planner.gui import main as gui
    ran = []
    monkeypatch.setattr(gui._SubprocessWorker, "start",
                        lambda self: ran.append(self._cmd))
    d = dialog(qtbot, tmp_path, {"mode": "fine", "commonality_bonus": .01,
                                 "total_money": 300.0, "chunks": [OLD]})
    d._run()
    cmd, = ran
    assert cmd[cmd.index("--mode") + 1] == "coarse"
    assert "--pulp-commonality" in cmd and "--commonality-bonus" not in cmd
    assert "commonality_bonus" not in d.state.allocation_params
    # the optimiser accepts every option the window gives it
    from swp_planner.optimiser import allocate_funds as opt
    text = open(opt.__file__, encoding="utf-8").read()
    assert all(f'"{x}"' in text for x in cmd if x.startswith("--"))
