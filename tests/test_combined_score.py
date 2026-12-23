"""The combined score: its pillars, its veto, and a backtest that cannot peek."""
import importlib.util
import os
import pathlib

import numpy as np
import pandas as pd
import pytest

_P = pathlib.Path(__file__).parent.parent / "scripts" / "combined_score.py"
_S = importlib.util.spec_from_file_location("combined_score", _P)
C = importlib.util.module_from_spec(_S)
_S.loader.exec_module(C)

MONTHS = pd.date_range("2006-01-31", "2026-11-30", freq="ME")
RF = pd.Series(0.004, index=MONTHS)
DSN = os.environ.get("RTP_TEST_DSN")


def navs(**funds):
    """name=(monthly mean, monthly std[, seed]) -> month-end NAVs."""
    out = {}
    for i, (k, v) in enumerate(funds.items()):
        rng = np.random.default_rng(i)
        r = rng.normal(0, 1, len(MONTHS))
        r = (r - r.mean()) / r.std() * v[1] + v[0]
        out[k] = 10 * np.cumprod(1 + r)
    return pd.DataFrame(out, index=MONTHS)


def test_measures_of_a_fund_with_a_known_history():
    nav = pd.DataFrame({"A": 10 * 1.08 ** (np.arange(len(MONTHS)) / 12)},
                       index=MONTHS)
    nav.iloc[-40:] *= 0.9                       # one 10% loss
    m = C.measures(nav, RF, MONTHS[-1]).loc["A"]
    drop = 0.9 * 1.08 ** (1 / 12) - 1
    assert m["max_dd"] == pytest.approx(drop)
    assert m["worst_24"] == pytest.approx(1.08 * 0.9 ** .5 - 1)
    assert m["calmar"] == pytest.approx((1.08 * 0.9 ** .1 - 1) / -drop)
    ex = nav["A"].pct_change().iloc[-120:] - 0.004
    assert m["sharpe"] == pytest.approx(ex.mean() / ex.std() * 12 ** .5)


def test_a_fund_with_a_gap_or_short_history_is_left_out():
    nav = navs(A=(.008, .01), B=(.008, .01), D=(.008, .01))
    nav.loc["2020-03-31", "B"] = np.nan
    nav.loc[:"2015-06-30", "D"] = np.nan
    assert list(C.measures(nav, RF, MONTHS[-1]).index) == ["A"]


def test_nothing_after_the_date_is_used():
    nav = navs(A=(.008, .01), B=(.007, .02))
    at = pd.Timestamp("2020-11-30")
    spoiled = nav.copy()
    spoiled.loc["2020-12-31":] = 1.0
    pd.testing.assert_frame_equal(C.measures(nav, RF, at),
                                  C.measures(spoiled, RF, at))


def _m(**kw):
    base = dict(sharpe=.8, sortino=1.2, calmar=.9, max_dd=-.2, excess_36=.05,
                std_36=.04, mean_24=.12, std_24=.1)
    return pd.DataFrame([dict(base, **kw)])


def test_score_is_the_formula():
    got = C.product(C.factors(_m())).iloc[0]
    stability = (.05 / .04 ** 2) * (.12 / .1)
    assert got == pytest.approx(.8 * 1.2 * .9 / .2 * stability)
    assert C.stability_part(_m()).iloc[0] == pytest.approx(stability)


def test_twelve_month_stability_matches_a_direct_calculation():
    nav = navs(A=(.008, .01), B=(.002, .01))        # B earns less than cash
    m = C.measures(nav, RF, MONTHS[-1])
    x = nav["A"].to_numpy()
    roll = pd.Series(x[12:] / x[:-12] - 1).iloc[-120:]
    want = (roll.mean() - (1.004 ** 12 - 1)) / roll.var() * (
        roll.mean() / roll.std())
    got = C.stability12(m)
    assert got["A"] == pytest.approx(want)
    assert got["B"] < 0
    # the score itself does not use it
    assert C.product(C.factors(m)).equals(C.product(C.factors(
        m.assign(std_12=9.0, mean_12=9.0, excess_12=9.0))))


def test_no_drawdown_does_not_divide_by_zero():
    a, b = (C.product(C.factors(_m(max_dd=d))).iloc[0] for d in (0.0, -.001))
    assert np.isfinite(a) and a == pytest.approx(b)


def test_two_negatives_do_not_make_a_good_fund():
    m = pd.concat([_m(), _m(sharpe=-.2, sortino=-.3),
                   _m(sharpe=-.2, sortino=-.3, excess_36=-.01)])
    assert C.factors(m).prod(axis=1).iloc[1] > 0        # the trap
    s = C.product(C.factors(m)).to_numpy()
    assert s[0] > 0 > s[1] > s[2]


def test_credit_removes_a_fund_and_leaves_the_score_alone():
    nav = navs(**{f"f{i}": (.006 + i * 1e-4, .01) for i in range(5)})
    info = pd.DataFrame(dict(fund=nav.columns, category="Debt Scheme - X",
                             credit=[64.9, 65, 0, 0, 90],
                             debt=[1, 1, 1, .1, 1.0],
                             rated=[True, True, False, False, True]),
                        index=nav.columns)
    m = C.score_today(nav, RF, info)
    # f3 holds 10% debt: an equity fund's cash, not credit
    assert m["passed"].to_dict() == dict(f0=False, f1=True, f2=False, f3=True,
                                         f4=True)
    assert m["cat_rank"].dropna().sort_values().tolist() == [1, 2, 3]
    pd.testing.assert_series_equal(
        m["score"], C.score_today(nav, RF, info, 0)["score"][m.index])


def _info(columns):
    return pd.DataFrame({"fund": columns, "first": 0,
                         "amc": [f"H{i % 40}" for i in range(len(columns))],
                         "category": "Debt Scheme - X"}, index=columns)


def _noise(rng, n=80, mean=.006):
    e = rng.normal(0, .01, (len(MONTHS), n))
    return pd.DataFrame(10 * np.cumprod(1 + mean + e, axis=0), index=MONTHS,
                        columns=[f"n{i}" for i in range(n)])


def test_backtest_finds_skill_that_persists(capsys):
    skill = _noise(np.random.default_rng(1), 80, .003 + np.arange(80) * 1e-4)
    b = C.backtest(skill, RF, _info(skill.columns))
    # quarterly, the last with a full year after it
    dates = sorted(b["cohort"].unique())
    assert (str(dates[0]), str(dates[-1])) == ("2018-02-28", "2025-11-30")
    assert len(dates) == 32
    ic, boots = C.rank_correlations(b, ["type", "category"])["debt"]
    assert np.nanpercentile(boots[:, 0, 0], 5) > 0.1
    assert C.verdict(ic, boots).startswith("WORKS")
    C.show_backtest(b)
    out = capsys.readouterr().out
    assert "Only 8 of those periods do not overlap" in out
    assert "BY FIFTH" in out


def test_backtest_rarely_finds_skill_in_noise():
    found = 0
    for seed in range(20):
        nav = _noise(np.random.default_rng(seed))
        b = C.backtest(nav, RF, _info(nav.columns))
        ic, boots = C.rank_correlations(b, ["type"], boot=300)["debt"]
        found += C.verdict(ic, boots).startswith("WORKS")
    assert found <= 4                           # 1 expected of 20


def test_a_scheme_that_closed_earns_the_median_from_then_on():
    nav = pd.DataFrame({c: 10 * (1 + r) ** np.arange(len(MONTHS))
                        for c, r in dict(A=.01, B=.002, D=.01).items()},
                       index=MONTHS)
    at = pd.Timestamp("2020-11-30")
    nav.loc["2021-06-30":, "B"] = np.nan        # after six months
    o = C.outcome(nav, RF, at, pd.Series("debt", index=nav.columns))
    assert list(o["closed"]) == [False, True, False]
    free = 1.004 ** 12
    assert o["fwd_excess"]["A"] == pytest.approx(1.01 ** 12 - free)
    assert o["fwd_excess"]["B"] == pytest.approx(
        1.002 ** 6 * 1.01 ** 6 - free)


def test_a_shorter_lookback_starts_judging_earlier():
    assert C.spans() == (144, {12: 120, 24: 120, 36: 84, 60: 60}, 120)
    assert C.spans(7) == (84, {12: 72, 24: 60, 36: 48, 60: 24}, 60)
    nav = _noise(np.random.default_rng(2), 20)
    b = C.backtest(nav, RF, _info(nav.columns), lookback=7)
    assert str(b["cohort"].iloc[0]) == "2013-02-28"
    # nothing older than seven years is used
    spoiled = nav.copy()
    spoiled.loc[:"2019-10-31"] = np.nan
    assert len(C.measures(spoiled, RF, MONTHS[-1], 7)) == 20
    assert C.measures(spoiled, RF, MONTHS[-1]).empty


def test_market_split_sees_through_a_rising_market():
    """Calm funds lag when prices rise and lead when they fall."""
    beta = np.linspace(.5, 1.5, 40)
    rng = np.random.default_rng(4)
    up = np.where(np.arange(len(MONTHS)) // 36 % 2, .02, -.012)
    r = (.004 + up[:, None] * beta + rng.normal(0, .03, len(MONTHS))[:, None]
         * beta + rng.normal(0, .004, (len(MONTHS), 40)))
    nav = pd.DataFrame(10 * np.cumprod(1 + r, axis=0), index=MONTHS,
                       columns=[f"b{i}" for i in range(40)])
    info = _info(nav.columns).assign(category="Equity Scheme - X")
    t = C.by_market(C.backtest(nav, RF, info))["Max_DD"]
    assert t[("equity", "rose")] < -.5 and t[("equity", "fell")] > .5


def test_ratio_windows_use_only_their_own_months():
    nav = navs(A=(.008, .01), B=(.006, .02))
    m = C.measures(nav, RF, MONTHS[-1])
    r = nav.pct_change().iloc[-24:] - RF.iloc[-24:].to_numpy()[:, None]
    assert m["sharpe_24"].to_numpy() == pytest.approx(
        (r.mean() / r.std() * 12 ** .5).to_numpy())
    # the usual Sharpe is one of them when the look-back is seven years
    m7 = C.measures(nav, RF, MONTHS[-1], 7)
    assert m7["sharpe"].equals(m7["sharpe_60"].rename("sharpe"))


def test_app_score_is_what_fund_rank_computes():
    from swp_planner.fund_filters import fund_score as FS
    nav = navs(**{f"f{i}": (.004 + i * 4e-4, .01 + (i * 7 % 5) / 500)
                  for i in range(12)})
    m = C.measures(nav, RF, MONTHS[-1]).assign(type="debt", category="X")
    theirs = {f["code"]: f["base_score"] for f in FS.score_category([
        dict(code=c, sortino=r.sortino, calmar=r.calmar, volatility=r.vol,
             history_years=12) for c, r in m.iterrows()])}
    ours = C.app_score(m).rank()
    assert ours.equals(pd.Series(theirs)[ours.index].rank())


def test_trying_twelve_windows_on_noise_finds_nothing():
    found = 0
    for seed in range(8):
        nav = _noise(np.random.default_rng(100 + seed), 60)
        t = C.windows_table(C.backtest(nav, RF, _info(nav.columns)))["debt"]
        found += (t[""] == "BETTER").any()
    assert len(t) == 13 and found <= 2


def test_plans_of_one_scheme_count_once():
    ret = _noise(np.random.default_rng(0), 3).pct_change().iloc[1:]
    ret["n1"] = ret["n0"] + 5e-4                # same paper, lower fee
    info = _info(ret.columns).assign(amc="H", first=[2, 1, 3])
    assert C.one_per_scheme(ret, info) == ["n1", "n2"]
    info["amc"] = ["H", "J", "J"]               # different houses: both stay
    assert len(C.one_per_scheme(ret, info)) == 3
    info["fund"] = ["a", "B Fund", "b fund"]    # one scheme, whatever it did
    assert C.one_per_scheme(ret, info) == ["n0", "n1"]


def test_one_absurd_return_does_not_move_the_fifths():
    n = 50
    b = pd.DataFrame(dict(cohort=1, type="debt", category="X", fund="f",
                          combined=range(n), fwd_excess=.01, fwd_std=.01,
                          fwd_max_dd=-.01))
    b.loc[0, "fwd_excess"] = 2.0
    assert (C.fifths(b, "combined")["return"] == 1).all()


@pytest.mark.skipif(not DSN, reason="set RTP_TEST_DSN to a PostgreSQL database")
def test_both_modes_from_the_database(tmp_path, capsys, monkeypatch):
    import psycopg2
    from test_credit_db import _worker_dsn

    from swp_planner.ingest import fund_store, nav_store
    dsn = _worker_dsn(DSN)
    conn = psycopg2.connect(dsn)
    with conn, conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS india CASCADE")
    fund_store.apply_schema(conn)
    nav_store.apply_schema(conn)
    days = pd.bdate_range("2006-01-02", "2026-12-10")
    rng = np.random.default_rng(0)
    # 1-12 direct growth, 101-112 regular growth, 113 a regular bonus plan
    codes = [(c, "direct", "Growth") for c in range(1, 13)]
    codes += [(c, "regular", "Growth") for c in range(101, 113)]
    codes += [(113, "regular", "Bonus")]
    with conn, conn.cursor() as cur:
        for c, kind, option in codes:
            v = 10 * np.cumprod(1 + rng.normal(.0002 + c % 100 * 1e-5, .001,
                                               len(days)))
            nav_store._copy(cur, "india.nav_adjusted",
                            "scheme_code, nav_date, nav, kind",
                            ((c, d.date(), f"{n:.8f}", kind)
                             for d, n in zip(days, v)))
            cur.execute("INSERT INTO india.nav_scheme (scheme_code, name, "
                        "option, category, kind, first_date, last_date) VALUES"
                        " (%s, %s, %s, 'Debt Scheme - X', %s, %s, %s)",
                        (c, f"S{c}", option, kind, days[0].date(),
                         days[-1].date()))
        for c in range(1, 13):
            cur.execute("INSERT INTO india.fund (fund_id, label, category, "
                        "amfi_scheme_code, first_seen_date, last_fetched_date)"
                        " VALUES (%s, %s, %s, %s, now(), now())",
                        (c, f"F{c}", None if c == 1 else "Debt Scheme - X", c))
            cur.execute("INSERT INTO india.fund_holding (fund_id, as_on, "
                        "company_id, instrument_code, line_no, asset_class, "
                        "last_updated_date) VALUES (%s, '2026-11-30', 1, 1, 1,"
                        " 'debt', now())", (c,))
            cur.execute("INSERT INTO india.fund_asset_allocation VALUES "
                        "(%s, '2026-11-30', 0, 100, 0, 'debt', now())", (c,))
            if c != 12:                         # nobody has rated 12's paper
                cur.execute("INSERT INTO india.fund_rating_allocation VALUES "
                            "(%s, '2026-11-30', 'derived', 'AAA', 100, now())",
                            (c,))
        cur.execute("INSERT INTO india.nav_load (from_date, to_date, "
                    "rows_received, rows_changed, rows_unreadable) "
                    "VALUES ('2006-01-02', '2026-12-10', 1, 1, 0)")
    conn.close()
    monkeypatch.setattr("swp_planner.funddata.get_funds_data.get_rf_monthly",
                        lambda: RF)
    monkeypatch.setattr("swp_planner.funddata.get_funds_data._nav_db", None)
    out = tmp_path / "o.csv"
    assert C.main(["--dsn", dsn, "--out", str(out)]) == 0
    got = pd.read_csv(out).set_index("code")
    assert sorted(got.index) == list(range(1, 13))
    assert got.loc[11, "credit"] == 100 and got.loc[12, "credit"] == 0
    assert got.loc[11, "passed"] and not got.loc[12, "passed"]
    assert pd.isna(got.loc[12, "cat_rank"])

    assert C.main(["--dsn", dsn, "--backtest", "--out", str(out)]) == 0
    b = pd.read_csv(out)
    assert sorted(b["code"].unique()) == list(range(101, 113))
    # November is the last full month; a year must follow each date
    assert (b["cohort"].iloc[0], b["cohort"].iloc[-1]) == (
        "2018-02-28", "2025-11-30")
    out = capsys.readouterr().out
    assert "RANK CORRELATION" in out and "stability, 12m" in out
    assert "WHICH WINDOW" in out and "Calmar 36m" in out
