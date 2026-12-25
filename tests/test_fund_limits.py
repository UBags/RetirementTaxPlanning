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


LOOSE = dict(max_fund_std=0, max_fund_dd=0)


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


# ── Apply Substitutions ───────────────────────────────────────────────────────
BASE = [row(f"House{i} Steady", f"Debt Scheme - Kind {i}", .065, .008, .002)
        for i in range(10)]


STEADY = [r["Fund Name"] for r in BASE]


def better(tmp_path, rows, held=STEADY, plan=None, **limits):
    """What is advised for a portfolio of `held`, all in equal parts. `plan`
    holds returns the calculations see and the optimiser does not."""
    table = pd.DataFrame(rows)
    for name, ret in (plan or {}).items():
        table.loc[table["Fund Name"] == name, "Pctile_CAGR_3Y"] = ret
    path = tmp_path / "m.csv"
    table.to_csv(path, index=False)
    df = A.load_and_filter(path, 60)
    df["AMC"] = df["Fund Name"].str.split().str[0]
    chunk = period(1, 30, 6.0, max_per_type=100, max_per_amc=100, max_dd=90,
                   **LOOSE) | {"max_per_fund": 12} | limits
    a, = A._better_mixes([{
        "success": True, "chunk": chunk, "chunk_num": 1, "df_input": df,
        "weights": df["Fund Name"].isin(held).to_numpy() / len(held)}])
    if a["changes"]:
        was, now = a["current"], a["after"]
        assert now["ret"] >= was["ret"] - .001 and now["std"] <= was["std"] + .001
        assert now["dd"] <= was["dd"] - .049 or now["ret"] >= was["ret"] + .049
        assert abs(sum(x["now"] - x["was"] for x in a["changes"])) < .5
    return a


def bought(advice):
    return {x["name"] for x in advice["changes"] if x["now"] > x["was"]}


NEW = "Debt Scheme - New"


def test_a_better_mix_falls_less_and_earns_as_much(tmp_path):
    no = [row("New1 Shakier", NEW, .065, .02, .0),
          row("New2 Earns Less", NEW, .055, .008, .0)]
    a = better(tmp_path, BASE + no)
    assert not a["changes"] and "after" not in a
    a = better(tmp_path, BASE + no + [row("New3 Level", NEW, .065, .008, .0)])
    # As much of it as one fund may hold is too little to be worth a move ...
    assert not a["changes"]
    level = [row(f"Level{i} Fund", NEW, .065, .008, .0) for i in range(4)]
    a = better(tmp_path, BASE + no + level)
    assert bought(a) == {x["Fund Name"] for x in level}
    assert a["current"]["dd"] == .2 and a["after"]["dd"] < .13


def test_funds_are_chosen_together(tmp_path):
    """No fund here is better than one held: the calm ones earn less, the ones
    that earn more are shakier. Half of each beats what is held."""
    pairs = ([row(f"Calm{i} Fund", NEW, .060, .002, .0) for i in range(5)]
             + [row(f"Rich{i} Fund", NEW, .072, .012, .002) for i in range(5)])
    got = {x.split()[0][:4] for x in bought(better(tmp_path, BASE + pairs))}
    assert got == {"Calm", "Rich"}


def test_when_nothing_falls_less_it_may_still_earn_more(tmp_path):
    flat = [dict(r) for r in BASE]
    rich = [row(f"Rich{i} Fund", NEW, .070, .008, .002) for i in range(2)]
    a = better(tmp_path, flat + rich)
    assert bought(a) == {"Rich0 Fund", "Rich1 Fund"}
    assert a["after"]["dd"] <= a["current"]["dd"]


def test_it_earns_as_much_in_the_calculations_too(tmp_path):
    level = [row(f"Level{i} Fund", NEW, .067, .008, .0) for i in range(4)]
    old = {n: .065 for n in STEADY}
    for ret, any_better in ((.06, False), (.066, True)):
        a = better(tmp_path, BASE + level,
                   plan=old | {x["Fund Name"]: ret for x in level})
        assert bool(a["changes"]) == any_better


def test_no_more_money_is_taxed_as_debt(tmp_path):
    kind = "Hybrid Scheme - Arbitrage Fund"
    arb = [row(f"Arb{i} Held", kind, .060, .008, .02) for i in range(3)]
    debt = [row(f"Level{i} Fund", NEW, .060, .007, .02) for i in range(3)]
    held = STEADY[:7] + [x["Fund Name"] for x in arb]
    calm = row("Calm Debt", NEW, .061, .007, .0)
    a = better(tmp_path, BASE[:7] + arb + debt + [calm], held)
    sold = sum(x["was"] - x["now"] for x in a["changes"] if x["name"][:3] == "Arb")
    assert sold <= .11
    calm = row("Arb9 Calm", kind, .061, .007, .0)
    assert "Arb9 Calm" in bought(
        better(tmp_path, BASE[:7] + arb + debt + [calm], held))


@pytest.mark.parametrize("limit", [
    {"max_fund_std": .75}, {"max_per_amc": 11}, {"max_per_type": 11}])
def test_a_better_mix_keeps_the_limits(tmp_path, limit):
    level = [row(f"House0 Level{i}", "Debt Scheme - Kind 0", .065, .0078, .0)
             for i in range(4)]
    assert better(tmp_path, BASE + level)["changes"]
    assert not better(tmp_path, BASE + level, **limit)["changes"]


def test_the_ticked_box_leaves_nothing_better(metrics, tmp_path):
    chunks = [period(1, 15, 6.9), period(16, 30, 6.6)]
    res = A.allocate_chunks(str(metrics), chunks, 100.0, str(tmp_path / "o"),
                            pulp_commonality=True, category_quality=False,
                            min_credit=0, auto_risk=True)
    assert all(r["success"] for r in res)
    assert not any(a["changes"] for a in A._better_mixes(res))


@pytest.mark.parametrize("found", [True, False])
def test_the_button_shows_the_better_mix_or_that_there_is_none(
        qtbot, tmp_path, monkeypatch, found):
    import json

    from swp_planner.gui import main as gui
    level = [row(f"Level{i} Fund", NEW, .065, .008, .0) for i in range(4)]
    advice = better(tmp_path, BASE + level * found)
    (tmp_path / "portfolio_viz.html").write_text(
        "const SUB = " + json.dumps([advice]) + ";", encoding="utf-8")
    shown = []
    monkeypatch.setattr(gui.QMessageBox, "question",
                        lambda *a: shown.append(a[1:3]) or gui.QMessageBox.No)
    monkeypatch.setattr(gui.QMessageBox, "information",
                        lambda *a: shown.append(a[1:3]))
    dialog(qtbot, tmp_path, None)._apply_substitutions()
    (heading, text), = shown
    assert heading.startswith("Apply" if found else "No Substitutions")
    assert ("worst fall 0.20% → 0.1" in text) == found


# ── the whole portfolio ──────────────────────────────────────────────────────
def risk(r):
    std, dd = A._latest_risk(r["df_input"])
    return (100 * float((r["weights"] * std).sum()),
            100 * float((r["weights"] * dd).sum()))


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


# ── The limits worked out from the return ─────────────────────────────────────

def auto(metrics, tmp_path, *chunks):
    return A.allocate_chunks(str(metrics), list(chunks), 100.0,
                             str(tmp_path / "out"), pulp_commonality=True,
                             category_quality=False, min_credit=0,
                             auto_risk=True)


def risks(r):
    std, dd = A._latest_risk(r["df_input"])
    w, held = r["weights"], r["weights"] > 1e-4
    return (w @ std * 100, w @ dd * 100, std[held].max() * 100,
            dd[held].max() * 100)


def test_the_limits_found_are_as_tight_as_they_can_be(metrics, tmp_path):
    chunk = period(1, 30, 7.1, max_std_dev=.01, max_dd=.01, **LOOSE)
    r, = auto(metrics, tmp_path, chunk)     # what was in the four is not read
    assert r["success"], r["error"]
    found = [chunk[k] for k in ("max_std_dev", "max_dd", "max_fund_std",
                                "max_fund_dd")]
    for limit, has in zip(found, risks(r), strict=True):
        assert has <= limit + 1e-9 and limit - has < .0101
    w, d = r["weights"], r["df_input"]
    assert w.sum() == pytest.approx(1) and w @ d["adj_ret"] >= .071 - 1e-6
    assert w.max() <= .12 + 1e-6 and w[w > 1e-4].min() >= .02 - 1e-6
    assert d.assign(w=w).groupby("Fund Type")["w"].sum().max() <= .45 + 1e-6
    # They can be set by hand and met; no mix has less of both
    again, = allocate(metrics, tmp_path, dict(chunk))
    assert again["success"], again["error"]
    less, = allocate(metrics, tmp_path, dict(
        chunk, max_std_dev=found[0] - .03, max_dd=found[1] - .03))
    assert not less["success"]


def test_periods_are_chosen_together(metrics, tmp_path):
    chunks = [period(1, 10, 7.1), period(11, 20, 6.9), period(21, 30, 6.7)]
    one = [auto(metrics, tmp_path, dict(c))[0] for c in chunks]
    all3 = auto(metrics, tmp_path, *chunks)
    assert [r["success"] for r in all3] == [True] * 3

    def moved(rs):
        ws = [r["weights"] for r in rs]
        return sum((b - a).clip(0).sum() for a, b in zip(ws, ws[1:]))
    assert moved(all3) <= moved(one) + 1e-6
    for a, b in zip(one, all3, strict=True):        # and at no more risk
        assert all(y <= x + .011 for x, y in zip(risks(a), risks(b), strict=True))


def test_a_return_out_of_reach_leaves_the_other_periods_alone(
        metrics, tmp_path, capsys):
    a, b = auto(metrics, tmp_path, period(1, 15, 9.0), period(16, 30, 6.6))
    assert "at most" in a["error"] and "9.00%" in a["error"] and b["success"]
    said = capsys.readouterr().out
    assert "What a higher or lower return costs" in said
    assert "6.60" in said and "<- Years 16-30" in said


def test_an_equity_floor_is_kept(metrics, tmp_path):
    r, = auto(metrics, tmp_path, period(1, 30, 6.6, min_equity_frac=30))
    d = r["df_input"]
    assert r["weights"][d["Fund Type"].str.contains("Arbitrage")].sum() >= .3 - 1e-6


# ── The two rules that need no figures ────────────────────────────────────────

def universe(risks, scale=1.0):
    """Funds of five kinds; risks: {kind: (return, volatility, fall)}."""
    from swp_planner.optimiser import best_mix as B
    rows = [dict(row(f"{k}{i} Fund", k, (r + .02 * i) / 100,
                     v * scale * (1 + .01 * i) / 100, d * scale / 100),
                 adj_ret=(r + .02 * i) / 100, adj_std=v * scale / 100,
                 adj_dd=-d * scale / 100)
            for k, (r, v, d) in risks.items() for i in range(6)]
    return B, B._Universe(pd.DataFrame(rows), A._is_equity)


KINDS = {"Cash": (6.0, .6, .1), "Bond": (6.6, 1.2, .5), "Credit": (7.0, 1.6, .9),
         "Equity": (10.8, 17.0, 35.0), "Coin": (25.0, 60.0, 75.0)}


def shares_of_risk(u, x):
    of = {i: w * (u.std[i] + u.fall[i]) for i, w in x.items()}
    return [v / sum(of.values()) for v in of.values()]


def test_no_fund_carries_more_than_its_share_of_the_risk():
    B, u = universe(KINDS)
    c = A._ChunkProxy(period(1, 30, 7.2, max_per_fund=8, max_per_amc=100))
    x, _ = B.least_risk(u, c, 7.2)
    assert max(shares_of_risk(u, x)) <= .16 + 1e-6
    assert not any("Coin" in u.names[i] for i in x)
    # The rule is what does it
    at_most, B.SHARE = B.SHARE, 100.0
    try:
        free, _ = B.least_risk(u, c, 7.2)
    finally:
        B.SHARE = at_most
    assert max(shares_of_risk(u, free)) > .16


@pytest.mark.parametrize("scale", [10.0, 40.0])
def test_the_rule_is_the_same_for_calm_and_for_wild_funds(scale):
    debt = {k: KINDS[k] for k in ("Cash", "Bond", "Credit")}
    c = A._ChunkProxy(period(1, 30, 6.7, max_per_fund=8, max_per_amc=100))
    B, u = universe(debt)
    x, _ = B.least_risk(u, c, 6.7)
    _, wild = universe(debt, scale)
    y, _ = B.least_risk(wild, c, 6.7)
    assert B._at(y, wild.std) == pytest.approx(scale * B._at(x, u.std), rel=.01)


def test_a_mix_of_risky_funds_alone_is_not_refused():
    B, u = universe({"Equity": (10.8, 17.0, 35.0), "Gold": (9.0, 15.0, 20.0),
                     "Coin": (25.0, 60.0, 75.0)})
    c = A._ChunkProxy(period(1, 30, 12.0, max_per_fund=8, max_per_amc=100))
    x, _ = B.least_risk(u, c, 12.0)
    assert max(shares_of_risk(u, x)) <= .16 + 1e-6
    assert any("Coin" in u.names[i] for i in x)


def test_a_fund_is_judged_against_its_own_kind():
    from swp_planner.optimiser.best_mix import good_of_its_kind
    df = pd.DataFrame({"Sharpe_10Y": [.6, .4, -.1, None], "Sharpe_5Y": .5,
                       "Fund Type": "Equity",
                       "adj_std": .17, "adj_dd": -.35})
    # An equity fund's .4 passes; the third earned less than the risk-free rate
    assert good_of_its_kind(df).tolist() == [True, True, False, True]


@pytest.mark.parametrize("odd_ret, kept", [(13.5, False), (19.0, True)])
def test_a_wild_fund_stays_only_if_the_mix_gains_enough(odd_ret, kept):
    """2% in a fund that can fall by 19% may save a little overall. It has to
    save more than a hundredth of the mix's risk for each tenth it is wilder."""
    from types import SimpleNamespace

    from swp_planner.optimiser import best_mix as B
    calm, rich = range(12), range(12, 24)
    u = object.__new__(B._Universe)
    u.names = {i: str(i) for i in range(25)}
    u.ret = {i: 6.0 for i in calm} | {i: 7.0 for i in rich} | {24: odd_ret}
    u.std = {i: 1.0 for i in calm} | {i: 2.0 for i in rich} | {24: 8.0}
    u.fall = {i: 0.5 for i in calm} | {i: 1.5 for i in rich} | {24: 7.0}
    u.counted, u.types, u.houses, u.equity = u.std, [], [], []
    u.ahead = {}
    c = SimpleNamespace(max_per_fund=.12, min_per_fund=.02, max_per_type=1,
                        max_per_amc=1, min_equity_frac=0, year_from=1, year_to=30)
    x, need = B.least_risk(u, c, 6.5)
    plain, _ = B._least_risk(u, c, 6.5)
    assert 24 in plain and (24 in x) == kept
    assert B._at(x, u.ret) >= 6.5 - 1e-6
    assert need["fund_std"] < (9 if kept else 3)


@pytest.mark.parametrize("scale", [1, 10, 60])
def test_an_odd_one_in_its_category_is_left_out(scale):
    from swp_planner.optimiser.best_mix import good_of_its_kind
    df = pd.DataFrame({
        "Sharpe_10Y": 1.0, "Fund Type": "Any",
        "adj_std": [scale * x / 1000 for x in (6, 6, 7, 7, 8, 8, 9, 25, 7)],
        "adj_dd": [scale * x / -1000 for x in (0, 0, 0, 0, 0, 1, 9, 0, 30)]})
    assert good_of_its_kind(df).tolist() == [True] * 7 + [False, False]


@pytest.mark.parametrize("ret, late_ones", [(6.5, True), (7.5, False)])
def test_a_short_period_earns_its_return_in_its_own_years(ret, late_ones):
    """Half the funds earn 8% on average, but little in the first five years."""
    from types import SimpleNamespace

    from swp_planner.optimiser import best_mix as B
    late = range(12)
    u = object.__new__(B._Universe)
    u.names = {i: str(i) for i in range(24)}
    u.ahead = {i: (5.0,) * 5 + (8.6,) * 55 for i in late}
    u.ret = {i: 8.0 if i in late else 7.6 for i in u.names}
    u.std = {i: 1.0 if i in late else 3.0 for i in u.names}
    u.fall = u.counted = u.std
    u.types, u.houses, u.equity = [], [], []
    c = SimpleNamespace(max_per_fund=.12, min_per_fund=.02, max_per_type=1,
                        max_per_amc=1, min_equity_frac=0, year_from=1, year_to=5)
    x, _ = B.least_risk(u, c, ret)
    own = B._at(x, B._in_years(u.ret, u.ahead, c))
    assert own >= .9925 * ret - 1e-6 and B.earns(x, u, c) >= ret - 1e-6
    assert (sum(v for i, v in x.items() if i in late) > .3) == late_ones
    c.year_from, c.year_to = 6, 30          # later they earn it with ease
    x, _ = B.least_risk(u, c, ret)
    assert all(i in late for i in x)
    c.year_from, c.year_to = 1, 5
    most = B._find(u, c, "return")
    assert B.earns(most, u, c) < 7.7 and B.least_risk(u, c, 7.7) is None


# ── The window ────────────────────────────────────────────────────────────────

def years(d, *pairs):
    d.chunk_table.set_data([period(a, b, 7.0) for a, b in pairs])
    d.chunk_table.chunks_changed.emit()


def test_run_needs_the_years_covered_once(qtbot, tmp_path):
    d = dialog(qtbot, tmp_path, None)
    assert d.btn_run.isEnabled() and not d.lbl_years.text()
    for pairs, says in (([(1, 10), (13, 30)], "Years 11-12 are not covered"),
                        ([(1, 10), (11, 25)], "Years 26-30 are not covered"),
                        ([(2, 30)], "Year 1 is not covered"),
                        ([(1, 10), (10, 30)], "Year 10 is in more than one"),
                        ([(1, 40)], "the plan has years 1-30"),
                        ([(16, 30), (1, 15)], "out of order"),
                        ([(20, 1)], "after Year To"),
                        ([], "at least one period"),
                        ([(k, k + 4) for k in range(1, 30, 5)], "At most 5")):
        years(d, *pairs)
        assert says in d.lbl_years.text() and not d.btn_run.isEnabled()
        assert d._flash.isActive()
    before = d.lbl_years.styleSheet()
    d._blink()
    assert d.lbl_years.styleSheet() != before
    years(d, (1, 12), (13, 30))
    assert d.btn_run.isEnabled() and not d.lbl_years.text()
    assert not d._flash.isActive()


def test_every_cell_of_a_copied_plan_can_be_edited(qtbot, tmp_path):
    from PySide6.QtCore import Qt

    from swp_planner.core.models import default_state
    from swp_planner.gui import main as gui
    source, mine = default_state(), default_state()
    source.allocation_params = {
        "fund_limits_set": True, "auto_risk": False,
        "chunks": [period(1, 15, 7.2), period(16, 30, 6.8)]}
    path = tmp_path / "m.csv"
    path.write_text("Fund Name\n")
    d = gui.AllocateCapitalDialog(path, tmp_path, mine,
                                  all_scenarios=[source, mine],
                                  active_scenario_idx=1)
    qtbot.addWidget(d)
    d._cmb_copy.setCurrentIndex(1)
    t = d.chunk_table.table
    can = lambda r, c: bool(  # noqa: E731
        t.item(r, c).flags() & Qt.ItemFlag.ItemIsEditable)
    assert t.rowCount() == 2 and not d.chk_auto.isChecked()
    assert all(can(r, c) for r in range(2) for c in range(t.columnCount()))
    t.item(0, 1).setText("10")
    assert "Years 11-15 are not covered" in d.lbl_years.text()
    assert not d.btn_run.isEnabled()
    t.item(1, 0).setText("eleven")                  # not a number: no change
    assert t.item(1, 0).text() == "16"
    t.item(1, 0).setText("11")
    assert d.btn_run.isEnabled()
    assert source.allocation_params["chunks"][0]["year_to"] == 15
    # Ticked, only the four that are worked out are greyed
    d.chk_auto.setChecked(True)
    grey = {t.horizontalHeaderItem(c).text() for c in range(t.columnCount())
            if not can(0, c)}
    assert grey == {"Vol%≤", "Fall%≤", "FStd%≤", "FDD%≤"}


def mix(tmp_path, *funds):
    """What a run saves for Years 1-30: funds of (amount, volatility, fall)."""
    rows = [f"debt,F{i},{a},7,{s},{-f}" for i, (a, s, f) in enumerate(funds)]
    (tmp_path / "allocation_chunk_1_yr1-30.csv").write_text("\n".join(
        ["Fund Type,Fund Name,Allocation_L,Worst_Exp_Ret_%,Std_Dev_used,"
         "Max_DD_used", *rows, "PORTFOLIO TOTAL,,100,7,99,-99"]))
    (tmp_path / "allocation_summary.csv").write_text("x\n")


@pytest.mark.parametrize("ticked", [True, False])
def test_the_table_shows_the_mix_found(qtbot, tmp_path, monkeypatch, ticked):
    import json

    from PySide6.QtWidgets import QMessageBox

    from swp_planner.gui import main as gui
    for name in ("critical", "information"):
        monkeypatch.setattr(QMessageBox, name, lambda *a: None)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.Yes)
    monkeypatch.setattr("webbrowser.open", lambda *a: None)
    ran = []
    monkeypatch.setattr(gui._SubprocessWorker, "start",
                        lambda self: ran.append(self._cmd))
    d = dialog(qtbot, tmp_path, {"mode": "coarse", "auto_risk": ticked,
                                 "chunks": [OLD]})

    def shown():
        c = d.chunk_table.get_data()[0]
        assert c["min_return"] == OLD["min_return"]
        return [c[k] for k in ("max_std_dev", "max_dd", "max_fund_std",
                               "max_fund_dd")]
    before = shown()
    d._run()
    assert ("--auto-risk" in ran[0]) == ticked
    assert not d.btn_run.isEnabled() and not d.chunk_table.isEnabled()
    d._on_finished(1, "it failed")
    assert shown() == before
    mix(tmp_path, (75, 1.0, 0.5), (25, 5.001, 6.5))
    d._run()
    d._on_finished(0, "")
    assert shown() == [2.01, 2.0, 5.01, 6.5]        # rounded up
    assert d.chunk_table.isEnabled() and d.btn_run.isEnabled()
    assert ("FStd%" in d.log_area.toPlainText()) != ticked   # your own limits
    # Then the better mix that the run saved takes its place
    held = tmp_path / "allocation_chunk_1_yr1-30.csv"
    was = held.read_text()
    mix(tmp_path, (75, 1.0, 0.5), (25, 3.0, 2.5))
    held.rename(tmp_path / "better_mix_1.csv")
    held.write_text(was)
    f = dict(ret=7, std=2.0, dd=2.0)
    (tmp_path / "portfolio_viz.html").write_text("const SUB = " + json.dumps([{
        "chunk_label": "C1", "chunk_num": 1, "current": f, "after": f,
        "changes": [dict(f, name="F1", was=25, now=0)],
        "file": "better_mix_1.csv"}]) + ";")
    d._apply_substitutions()
    assert shown() == [1.5, 1.0, 3.0, 2.5]
    assert d.chunk_table.get_data() == d.state.allocation_params["chunks"]
