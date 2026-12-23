"""min_credit_score: funds with weak or unchecked debt stay out of the plan."""
import os

import pandas as pd
import pytest

from swp_planner.ingest import fund_credit as K
from swp_planner.optimiser import allocate_funds as A

DSN = os.environ.get("RTP_TEST_DSN")
DEBT, HYB, EQ = ("Debt Scheme - Credit Risk Fund",
                 "Hybrid Scheme - Conservative Hybrid Fund",
                 "Equity Scheme - Large Cap Fund")


def row(fund, credit=100.0, debt=1.0, rated=True):
    return dict(as_on="2026-11-30", fund=fund, category=DEBT, credit=credit,
                debt=debt, rated=rated)


CREDIT = {"1": row("Strong"), "2": row("Weak", 43.7), "3": row("Edge", 64.96),
          "4": row("Unrated", 0.0, rated=False), "5": row("Shares", 0, .1, False),
          "6": row("Renamed Fund", 43.7)}


def test_what_fails():
    funds = [("Strong", 1, DEBT), ("Weak", "2", DEBT), ("Edge", 3.0, DEBT),
             ("Unrated", 4, DEBT), ("Shares", 5, EQ),
             ("renamed fund", None, DEBT),      # found by name
             ("Unknown", 99, DEBT), ("Unknown", "", HYB), ("Unknown", 99, EQ)]
    out = dict(K.failing(*zip(*funds), CREDIT, 65))
    assert out == {1: "credit 43.7", 3: "debt not rated", 5: "credit 43.7",
                   6: "no holdings stored", 7: "no holdings stored"}
    assert 2 in dict(K.failing(*zip(*funds), CREDIT, 65.1))


@pytest.fixture
def metrics(tmp_path):
    rows = [dict({"Fund Name": n, "AMFI Code": c, "Fund Type": DEBT,
                  "History_Months": 130},
                 **{f"{k}_{w}": v for w in ("3Y", "5Y", "10Y")
                    for k, v in dict(
                        Avg_CAGR=.07, Max_Std_Dev=.01, Worst_Max_DD=-.01,
                        Combined_Ratio=2.0, Sharpe=1.0).items()})
            for n, c in (("Strong", 1), ("Weak", 2), ("Edge", 3))]
    path = tmp_path / "Fund_Metrics_Output.csv"
    pd.DataFrame(rows).to_csv(path, index=False)
    return str(path)


def test_off_never_touches_the_database(metrics, monkeypatch):
    monkeypatch.setattr(A, "drop_weak_credit",
                        lambda *a: pytest.fail("credit was read"))
    assert len(A.load_and_filter(metrics, 60)) == 3


def test_on_without_a_database_stops(metrics, monkeypatch):
    monkeypatch.setenv("RTP_DSN", "host=127.0.0.1 port=1 dbname=none")
    with pytest.raises(RuntimeError, match="could not be read"):
        A.load_and_filter(metrics, 60, min_credit=65)


def test_the_setting(monkeypatch):
    seen = {}
    monkeypatch.setattr(type(A.config), "get",
                        lambda self, k, d=None: seen.get(k, d))
    assert A.min_credit_score() == 0
    seen["min_credit_score"] = 65
    assert A.min_credit_score() == 65 and A.min_credit_score(0) == 0
    seen["min_credit_score"] = 650
    with pytest.raises(ValueError):
        A.min_credit_score()


@pytest.mark.skipif(not DSN, reason="set RTP_TEST_DSN to a PostgreSQL database")
def test_from_the_database(metrics, monkeypatch, capsys):
    import psycopg2
    from test_credit_db import _worker_dsn

    from swp_planner.ingest import fund_store
    dsn = _worker_dsn(DSN)
    monkeypatch.setenv("RTP_DSN", dsn)
    conn = psycopg2.connect(dsn)
    with conn, conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS india CASCADE")
    fund_store.apply_schema(conn)
    with pytest.raises(RuntimeError, match="no fund holdings"):
        A.load_and_filter(metrics, 60, min_credit=65)
    with conn, conn.cursor() as cur:
        for c, band in ((1, "AAA"), (2, "Other"), (3, "AA")):
            cur.execute("INSERT INTO india.fund (fund_id, label, category, "
                        "amfi_scheme_code, first_seen_date, last_fetched_date)"
                        " VALUES (%s, %s, %s, %s, now(), now())",
                        (c, f"F{c}", DEBT, c))
            cur.execute("INSERT INTO india.fund_holding (fund_id, as_on, "
                        "company_id, instrument_code, line_no, asset_class, "
                        "last_updated_date) VALUES (%s, '2026-11-30', 1, 1, 1,"
                        " 'debt', now())", (c,))
            cur.execute("INSERT INTO india.fund_rating_allocation VALUES "
                        "(%s, '2026-11-30', 'derived', %s, 100, now())",
                        (c, band))
    conn.close()
    df = A.load_and_filter(metrics, 60, min_credit=65)
    assert sorted(df["Fund Name"]) == ["Edge", "Strong"]
    assert "left out 1 of 3" in capsys.readouterr().out
