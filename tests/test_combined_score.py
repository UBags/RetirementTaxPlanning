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


def test_one_terrible_pillar_is_not_bought_off():
    p = pd.DataFrame({"return": [100, 65], "stability": [90, 65],
                      "ratio": [95, 65], "loss": [2, 65]}, index=["x", "y"])
    w = pd.DataFrame(1.0, p.index, p.columns)
    assert p.mean(axis=1)["x"] > p.mean(axis=1)["y"]
    s = C.combine(p, w)
    assert s["x"] < s["y"] == pytest.approx(65)


def test_credit_weighs_as_much_as_the_debt_held():
    nav = navs(**{f"f{i}": (.006 + i * 1e-4, .01) for i in range(12)})
    info = pd.DataFrame(dict(fund=nav.columns, category="Hybrid Scheme - X",
                             credit=90.0, debt=1.0, rated=True),
                        index=nav.columns)
    full = C.score_today(nav, RF, info)["score"]
    bad = info.copy()
    bad.loc["f5", "credit"] = 0.0
    assert C.score_today(nav, RF, bad)["score"]["f5"] < 0.75 * full["f5"]
    bad.loc["f5", "debt"] = 0.0
    a, b = (C.score_today(nav, RF, i.assign(debt=i["debt"].where(
        i.index != "f5", 0.0)))["score"]["f5"] for i in (info, bad))
    assert a == pytest.approx(b)


def test_a_fund_that_dominates_is_first_under_any_weights():
    nav = navs(best=(.012, .002),
               **{f"f{i}": (.006, .01 + i / 1000) for i in range(19)})
    info = pd.DataFrame(dict(fund=nav.columns, category="Debt Scheme - X",
                             credit=100.0, debt=1.0, rated=True),
                        index=nav.columns)
    top = C.score_today(nav, RF, info).iloc[0]
    assert (top["fund"], top["rank"], top["top%"]) == ("best", 1, 100)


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


def test_worst_return_counts_for_equity_but_not_debt():
    nav = navs(**{f"f{i}": (.006, .01) for i in range(12)})
    m = C.measures(nav, RF, MONTHS[-1])
    hit = m.copy()
    hit.loc["f3", [f"worst_{w}" for w in C.WINDOWS]] = -.5
    for kind, same in (("debt", True), ("equity", False)):
        a, b = (C.pillars(x.assign(type=kind), pd.Series(kind, x.index))
                ["stability"]["f3"] for x in (m, hit))
        assert (a == pytest.approx(b)) == same


def test_stability_has_the_highest_weight():
    assert all(C.WEIGHTS["stability"] > w for k, w in C.WEIGHTS.items()
               if k != "stability")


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
    logs = np.log(got.loc[12, C.NAV_PILLARS].astype(float).clip(C.FLOOR))
    four = np.exp((logs.sum() + logs["stability"]) / 5)
    assert got.loc[12, "score"] == pytest.approx(
        four ** (5 / 6) * C.FLOOR ** (1 / 6), rel=1e-3)

    assert C.main(["--dsn", dsn, "--backtest", "--out", str(out)]) == 0
    b = pd.read_csv(out)
    assert sorted(b["code"].unique()) == list(range(101, 113))
    # November is the last full month; a year must follow each date
    assert (b["cohort"].iloc[0], b["cohort"].iloc[-1]) == (
        "2018-02-28", "2025-11-30")
    assert "RANK CORRELATION" in capsys.readouterr().out
