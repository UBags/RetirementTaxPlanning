"""AMFI's NAV history report into the raw and adjusted tables."""
import datetime as dt
import os
import sys

import pandas as pd
import pytest

from swp_planner.funddata import get_funds_data as G
from swp_planner.ingest import nav_store as N

HEAD = ("Scheme Code;Scheme Name;Plan;Option;ISIN Div Payout/ISIN Growth;"
        "ISIN Div Reinvestment;Net Asset Value;Date")
D = dt.date


def report(rows, section="Debt Scheme - Credit Risk Fund"):
    """rows: (code, name, plan, option, nav, date)"""
    return "\n".join([HEAD, "", f"Open Ended Schemes ( {section} )", "",
                      "Some Mutual Fund"] + [
        f"{c};{n};{p};{o};INF1;;{v};{d:%d-%b-%Y}" for c, n, p, o, v, d in rows])


# ── reading the report ──────────────────────────────────────────────────────

def test_real_lines_are_read_and_junk_navs_counted():
    text = "\n".join([
        HEAD, "", "Open Ended Schemes ( Equity Scheme - Multi Cap Fund )", "",
        "Aditya Birla Sun Life Mutual Fund",
        "148921;Aditya Birla Sun Life Multi-Cap Fund;Direct Plan;GROWTH;"
        "INF209KB1Y49;;23.42;21-Dec-2026",
        "103063;ICICI Prudential Blended Plan B;;;INF109K01AS1;;#DIV/0!;"
        "03-Apr-2006",
        "101884;Liquid Benchmark Exchange Traded Scheme (Liquid BeES);;;;;"
        "1000(Div0.1817645);03-Apr-2006",
        "102649;ABN AMRO  Short Term Income Fund;;;;;0;03-Apr-2006"])
    schemes, navs, bad = N.parse_report(text)
    assert navs == {(148921, D(2026, 12, 21)): "23.42",
                    (102649, D(2006, 4, 3)): "0"}
    assert bad == 2
    s = schemes[148921]
    assert (s["plan"], s["option"]) == ("Direct Plan", "GROWTH")
    assert s["category"] == "Equity Scheme - Multi Cap Fund"
    assert s["amc"] == "Aditya Birla Sun Life Mutual Fund"
    assert schemes[102649]["plan"] is None


def test_columns_are_found_by_heading_not_position():
    text = ("Scheme Code;Scheme Name;ISIN Div Payout/ISIN Growth;"
            "ISIN Div Reinvestment;Net Asset Value;Repurchase Price;"
            "Sale Price;Date\n7;X Direct Growth;;;12.5;;;01-Jan-2020")
    assert N.parse_report(text)[1] == {(7, D(2020, 1, 1)): "12.5"}


def test_an_error_page_is_refused():
    with pytest.raises(N.NavError):
        N.parse_report("<html>Server busy</html>")


def test_a_report_that_stops_short_is_refused():
    a, b, today = D(2020, 1, 1), D(2020, 1, 30), D(2026, 1, 1)
    N.check_complete({(1, a): 1, (1, b): 1}, a, b, today)
    with pytest.raises(N.NavError):
        N.check_complete({(1, a): 1, (1, D(2020, 1, 15)): 1}, a, b, today)


@pytest.mark.parametrize("args, kind", [
    (("X Fund", "Direct Plan", "Growth"), "direct"),
    (("X Fund", "Direct Plan", "IDCW Payout"), "idcw"),
    (("X Fund", "Regular Plan", "GROWTH"), "regular"),
    (("X Dividend Yield Fund", "Direct Plan", "Growth"), "direct"),
    (("X Fund", None, None, "X Fund-Institutional Plan-Growth Option"),
     "regular"),
    (("X Fund", None, None, "X Fund-Regular Plan-Daily Dividend Option"),
     "idcw"),
    (("X Gold ETF", None, None), "regular"),
    (("X Fund", None, None), None)])
def test_direct_regular_or_idcw(args, kind):
    assert N.classify(*args) == kind


def test_windows_cover_every_day_once_and_never_end_in_a_stub():
    for n in range(1, 130):
        w = N.windows(D(2020, 1, 1), D(2020, 1, 1) + dt.timedelta(days=n))
        days = [a + dt.timedelta(days=i) for a, b in w
                for i in range((b - a).days + 1)]
        assert len(days) == len(set(days)) == n + 1
        assert max((b - a).days for a, b in w) < 90


# ── in the database ─────────────────────────────────────────────────────────

DSN = os.environ.get("RTP_TEST_DSN")
needs_db = pytest.mark.skipif(
    not DSN, reason="set RTP_TEST_DSN to a PostgreSQL database to run these")


@pytest.fixture
def conn():
    import psycopg2
    from test_credit_db import _worker_dsn
    c = psycopg2.connect(_worker_dsn(DSN))
    with c, c.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS india CASCADE")
    yield c
    c.close()


class Amfi:
    """Every business day of each fund, a unit change or loss included."""
    def __init__(self):
        self.funds = {
            1: ("Plain Fund", "Direct Plan", "Growth", []),
            2: ("Plain Fund", "Regular Plan", "Growth", []),
            3: ("Plain Fund", "Direct Plan", "IDCW", [(D(2020, 2, 3), .3)]),
            4: ("Merged Units Fund", "Direct Plan", "Growth",
                [(D(2020, 2, 3), 100)]),
            5: ("Default Fund", "Direct Plan", "Growth",
                [(D(2020, 2, 3), .3)]),
            6: ("Old Fund", "", "", [])}
        self.asked, self.revise = [], {}

    def nav(self, code, day):
        v = 10 + (day - D(2020, 1, 1)).days / 1000
        for when, f in self.funds[code][3]:
            v *= f if day >= when else 1
        return self.revise.get((code, day), round(v, 4))

    def __call__(self, a, b):
        self.asked.append((a, b))
        days = [d.date() for d in pd.bdate_range(a, b)]
        return report([(c, *f[:3], self.nav(c, d), d)
                       for c, f in self.funds.items() for d in days])


class Names:
    def get(self, url, timeout=None):
        return self

    def raise_for_status(self):
        pass

    def json(self):
        return [{"schemeCode": 6, "schemeName": "Old Fund-Growth Plan"}]


def run(conn, amfi, end, **kw):
    N.update(conn, fetch=amfi, end=end, today=end, say=lambda *_: None,
             names_session=Names(), **kw)


def table(conn, name, code):
    with conn.cursor() as cur:
        cur.execute(f"SELECT nav_date, nav::float FROM india.{name} "
                    "WHERE scheme_code = %s ORDER BY 1", (code,))
        return dict(cur.fetchall())


@needs_db
def test_first_load_then_fill_forward(conn):
    amfi = Amfi()
    run(conn, amfi, D(2020, 3, 31), start=D(2020, 1, 1))
    raw = {c: table(conn, "nav_raw", c) for c in amfi.funds}

    # each kind in its own table, and an old scheme sorted by mfapi's name
    for code, name in ((1, "direct"), (2, "regular"), (3, "idcw"),
                       (6, "regular")):
        assert table(conn, f"nav_adjusted_{name}", code) == raw[code]
        for other in {"direct", "regular", "idcw"} - {name}:
            assert not table(conn, f"nav_adjusted_{other}", code)

    # a consolidation comes out of the adjusted series and stays in the raw
    adj = table(conn, "nav_adjusted_direct", 4)
    assert raw[4][D(2020, 1, 31)] == pytest.approx(10.03)
    assert adj[D(2020, 1, 31)] == pytest.approx(1003)
    assert adj[D(2020, 2, 3)] == raw[4][D(2020, 2, 3)]
    # a debt fund's 70% loss is a loss
    assert table(conn, "nav_adjusted_direct", 5) == raw[5]

    # the next run asks only for what is new, plus the overlap
    amfi.asked.clear()
    run(conn, amfi, D(2020, 4, 10))
    assert amfi.asked == [(D(2020, 3, 24), D(2020, 4, 10))]
    for c in amfi.funds:
        assert len(table(conn, "nav_raw", c)) == len(raw[c]) + 8
        assert len(table(conn, "nav_adjusted", c)) == len(raw[c]) + 8
    assert table(conn, "nav_adjusted", 4)[D(2020, 1, 31)] == (
        pytest.approx(1003))

    # nothing new: nothing rewritten
    run(conn, amfi, D(2020, 4, 10))
    with conn.cursor() as cur:
        cur.execute("SELECT rows_changed FROM india.nav_load "
                    "ORDER BY load_id DESC LIMIT 1")
        assert cur.fetchone()[0] == 0


@needs_db
def test_a_later_split_and_a_revised_nav_reach_the_adjusted_table(conn):
    amfi = Amfi()
    run(conn, amfi, D(2020, 3, 31), start=D(2020, 1, 1))
    amfi.funds[1][3].append((D(2020, 4, 6), 100))
    amfi.revise[2, D(2020, 3, 30)] = 11.5
    amfi.revise[2, D(2020, 3, 31)] = 0
    run(conn, amfi, D(2020, 4, 10))
    assert table(conn, "nav_adjusted", 1)[D(2020, 1, 1)] == pytest.approx(1000)
    assert table(conn, "nav_raw", 1)[D(2020, 1, 1)] == pytest.approx(10)
    two = table(conn, "nav_adjusted", 2)
    assert two[D(2020, 3, 30)] == 11.5 and D(2020, 3, 31) not in two
    assert table(conn, "nav_raw", 2)[D(2020, 3, 31)] == 0


@needs_db
def test_an_interrupted_load_carries_on(conn):
    amfi = Amfi()

    def breaks(a, b):
        if a > D(2020, 1, 31):
            raise KeyboardInterrupt
        return amfi(a, b)
    with pytest.raises(KeyboardInterrupt):
        run(conn, breaks, D(2020, 3, 31), start=D(2020, 1, 1))
    conn.rollback()
    dsn = conn.get_dsn_parameters()
    reader = N.NavReader(DSN.replace(DSN.split("dbname=")[1].split()[0],
                                     dsn["dbname"]))
    assert reader.loaded_to() is None           # half a load is not a load
    run(conn, amfi, D(2020, 3, 31))
    assert reader.loaded_to() == D(2020, 3, 31)
    assert len(table(conn, "nav_adjusted", 1)) == len(
        pd.bdate_range("2020-01-01", "2020-03-31"))
    rows, changes = reader.adjusted(4)
    assert len(rows) == 65 and changes == [(D(2020, 2, 3), 100.0)]


@needs_db
def test_the_database_and_a_download_give_the_same_metrics(conn, monkeypatch):
    amfi = Amfi()
    run(conn, amfi, D(2022, 6, 30), start=D(2020, 1, 1))
    flat = pd.Series(.004, index=pd.date_range("2000-01-31", "2026-12-31",
                                               freq="ME"))
    monkeypatch.setattr(G, "get_rf_monthly", lambda: flat)
    monkeypatch.setattr(G, "get_debt_benchmark_monthly", lambda s: flat)

    def web(url):
        code = int(url.rsplit("/", 1)[1])
        return {"data": [{"date": f"{d:%d-%m-%Y}", "nav": str(v)} for d, v in
                         reversed(table(conn, "nav_raw", code).items())]}
    monkeypatch.setattr(G, "_get_json", web)
    name = conn.get_dsn_parameters()["dbname"]
    reader = N.NavReader(DSN.replace(DSN.split("dbname=")[1].split()[0], name))
    for code in (1, 4, 5):
        row = {"Fund Type": "Debt Scheme - Credit Risk Fund", "Fund Name": "X",
               "AMFI Code": str(code)}
        monkeypatch.setattr(G, "_nav_db", None)
        a, err_a = G.process_fund(row, {})
        monkeypatch.setattr(G, "_nav_db", reader)
        b, err_b = G.process_fund(row, {})
        assert err_a is None and err_b is None
        a.pop("_rolling_series"), b.pop("_rolling_series")
        pd.testing.assert_series_equal(pd.Series(a), pd.Series(b))
    assert "unit change x100" in G.process_fund(
        dict(row, **{"AMFI Code": "4"}), {})[0]["NAV_Flags"]
    assert G.process_fund(dict(row, **{"AMFI Code": "99"}), {})[1].startswith(
        G.NETWORK_ERROR)


def test_without_a_database_it_downloads_and_db_only_stops(monkeypatch):
    dsn = "host=127.0.0.1 port=1 dbname=none"
    assert G._open_nav_db("auto", dsn) is None
    assert G._open_nav_db("download", dsn) is None
    with pytest.raises(SystemExit):
        G._open_nav_db("db", dsn)
    assert "psycopg2" in sys.modules
