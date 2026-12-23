"""The rolling-return table and the ranking built on it."""
import datetime as dt
import importlib.util
import os
import pathlib

import numpy as np
import pandas as pd
import pytest

_P = pathlib.Path(__file__).parent.parent / "scripts" / "rolling_returns.py"
_S = importlib.util.spec_from_file_location("rolling_returns", _P)
R = importlib.util.module_from_spec(_S)
_S.loader.exec_module(R)

DSN = os.environ.get("RTP_TEST_DSN")
D = dt.date
E = {24: 120, 36: 84, 60: 60}      # month ends averaged, 10, 7 and 5 years


def test_ratio_is_excess_return_over_spread_and_needs_every_month():
    rows = [("Good", "Debt Scheme - X", 1, w, E[w], .08, .05, .01, .06, .1)
            for w in R.WINDOWS]
    rows += [("Bumpy", "Debt Scheme - X", 2, w, E[w], .08, .05, .03, 0, .2)
             for w in R.WINDOWS]
    rows += [("Young", "Debt Scheme - X", 3, w, E[w] - 1, .08, .05, .001, .07, .09)
             for w in R.WINDOWS]
    cols = ["fund", "category", "code", "window", "n", "mean", "rf", "std",
            "worst", "best"]
    df = R.rank(pd.DataFrame(rows, columns=cols))
    assert list(df["fund"]) == ["Good", "Bumpy"]
    assert df.iloc[0]["ratio_24"] == pytest.approx(3)
    assert df.iloc[1]["ratio_60"] == pytest.approx(1)
    assert df.iloc[1]["pervar_24"] == pytest.approx(3 / 3 ** 2)
    assert df.iloc[1]["retstd_24"] == pytest.approx(8 / 3)


def test_the_three_measures_can_disagree():
    """Swingy earns more per unit of std, Calm more per unit of variance, and
    Cash looks best only when the risk-free rate is ignored."""
    cols = ["fund", "category", "code", "window", "n", "mean", "rf", "std",
            "worst", "best"]
    rows = [(f, "X", c, w, E[w], m, .05, s, 0, 0) for w in R.WINDOWS
            for f, c, m, s in (("Swingy", 1, .25, .08), ("Calm", 2, .09, .02),
                               ("Cash", 3, .051, .005))]
    df = R.rank(pd.DataFrame(rows, columns=cols)).set_index("fund")
    assert df["rank_ratio"].idxmax() == "Swingy"
    assert df["rank_pervar"].idxmax() == "Calm"
    assert df["rank_retstd"].idxmax() == "Cash"


@pytest.mark.skipif(not DSN, reason="set RTP_TEST_DSN to a PostgreSQL database")
def test_table_and_ranking_from_navs(tmp_path, capsys, monkeypatch):
    import psycopg2
    from test_credit_db import _worker_dsn

    from swp_planner.ingest import fund_store, nav_store
    dsn = _worker_dsn(DSN)
    conn = psycopg2.connect(dsn)
    with conn, conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS india CASCADE")
    fund_store.apply_schema(conn)
    nav_store.apply_schema(conn)

    days = pd.bdate_range("2014-01-01", "2026-12-10")
    t = np.asarray((days - days[0]).days) / 365.25
    navs = {1: 10 * 1.07 ** t,                              # steady
            2: 10 * np.exp(np.log(1.07) * t + .1 * np.sin(2 * t)),
            3: 10 * 1.09 ** t}                              # IDCW: left out
    kinds = {1: "direct", 2: "direct", 3: "idcw"}
    with conn, conn.cursor() as cur:
        nav_store._copy(cur, "india.nav_adjusted",
                        "scheme_code, nav_date, nav, kind",
                        ((c, d.date(), f"{n:.8f}", kinds[c])
                         for c, v in navs.items() for d, n in zip(days, v)))
        # a hole: no NAV in June 2020, so no window may start or end there
        cur.execute("DELETE FROM india.nav_adjusted WHERE scheme_code = 2 AND "
                    "nav_date BETWEEN '2020-06-01' AND '2020-06-30'")
        for c in navs:
            cur.execute("INSERT INTO india.fund (fund_id, label, category, "
                        "amfi_scheme_code, first_seen_date, last_fetched_date)"
                        " VALUES (%s, %s, 'Debt Scheme - X', %s, now(), now())",
                        (c, f"F{c}", c))
        cur.execute("INSERT INTO india.nav_load (from_date, to_date, "
                    "rows_received, rows_changed, rows_unreadable) "
                    "VALUES ('2014-01-01', '2026-12-10', 1, 1, 0)")
    rf = pd.Series(1.05 ** (1 / 12) - 1,
                   index=pd.date_range("2000-01-31", "2026-12-31", freq="ME"))
    monkeypatch.setattr("swp_planner.funddata.get_funds_data.get_rf_monthly",
                        lambda: rf)
    # main() sets this; registered here so that it is undone afterwards
    monkeypatch.setattr("swp_planner.funddata.get_funds_data._nav_db", None)
    out = tmp_path / "o.csv"
    assert R.main(["--dsn", dsn, "--out", str(out)]) == 0

    with conn, conn.cursor() as cur:
        cur.execute("SELECT window_months, min(month_end), max(month_end), "
                    "count(*), min(ret), max(ret), min(rf), max(rf) FROM "
                    "india.fund_rolling_return WHERE scheme_code = 1 "
                    "GROUP BY 1 ORDER BY 1")
        for w, lo, hi, n, a, b, r1, r2 in cur.fetchall():
            assert hi == D(2026, 11, 30)            # December is unfinished
            assert (lo.year, lo.month) == (2014 + w // 12, 1)
            assert n == 155 - w
            assert (a, b) == pytest.approx((.07, .07), abs=2e-3)
            assert (r1, r2) == pytest.approx((.05, .05))
        cur.execute("SELECT DISTINCT scheme_code FROM "
                    "india.fund_rolling_return ORDER BY 1")
        assert cur.fetchall() == [(1,), (2,)]
        cur.execute("SELECT count(*) FROM india.fund_rolling_return WHERE "
                    "scheme_code = 2 AND window_months = 24 AND month_end IN "
                    "('2020-06-30', '2022-06-30')")
        assert cur.fetchone()[0] == 0
    # 24-month returns over 10 years, 36 over 7, 60 over 5
    stats = R.read(conn).set_index(["code", "window"])
    assert {w: stats.loc[(1, w), "n"] for w in R.WINDOWS} == E
    assert stats.loc[(2, 24), "n"] == 118       # the hole costs two
    one = R.read(conn, (5, 5, 5)).set_index(["code", "window"])
    assert one.loc[(1, 24), "n"] == 60
    # fund 2 lacks a month end within the common period, so only fund 1 ranks
    assert list(pd.read_csv(out)["fund"]) == ["F1"]
    assert "BEST 25 BY ROLLING SHARPE" in capsys.readouterr().out
    conn.close()
