"""Funds AMFI lists without a plan, renamed funds, and matured ones."""
import datetime as dt

import pytest

from swp_planner.fund_filters.maturity import has_matured, maturity
from swp_planner.ingest import amfi_schemes as A
from swp_planner.ingest import fund_store as F
from tests.test_fund_batch import FB, PAGE, _loader, _match

TODAY = dt.date(2026, 12, 23)
OCT, NOV = dt.date(2026, 10, 31), dt.date(2026, 11, 30)

FEED = """Scheme Code;ISIN;ISIN;Scheme Name;Plan;Option;Net Asset Value;Date

Open Ended Schemes(Equity Scheme - Mid Cap Fund)

Motilal Oswal Mutual Fund
127042;A;-;Motilal Oswal Midcap Fund;;;101.1;21-Dec-2026
127044;B;-;Motilal Oswal Midcap Fund;;;90.1;21-Dec-2026
147704;C;-;Motilal Oswal Large and Midcap Fund;Direct Plan;Growth;30.1;21-Dec-2026
152354;D;-;Motilal Oswal Large Cap Fund;;;14.1;21-Dec-2026
100001;E;-;Some Midcap ETF;;;55.0;21-Dec-2026

Open Ended Schemes(Debt Scheme - Credit Risk Fund)

Nippon India Mutual Fund
118780;F;-;Nippon India Credit Risk Fund (Existing Number of Segregated Portfolios - 1);Direct Plan;Growth Option;38.1;21-Dec-2026
"""


def _known(code, fund_id, name, latest=NOV):
    return {code: dict(fund_id=fund_id, label=name, amfi_name=name,
                       seo_web_url=f"/mutual-funds/x/{fund_id}",
                       match_score=97.0, latest=latest)}


def test_blank_plan_is_recovered_by_code_and_picks_the_right_row():
    rows = A.parse_nav_text(FEED)
    funds = A.fund_names(rows)
    assert [f["name"] for f in funds] == ["Motilal Oswal Large and Midcap Fund"]
    known = {**_known(127042, 7, "Motilal Oswal Midcap Fund"),
             **_known(118780, 8, "Nippon India Credit Risk Fund")}
    back = A.recover_known(rows, funds, known)
    assert [(f["name"], f["scheme_codes"], f["category"]) for f in back] == [
        ("Motilal Oswal Midcap Fund", [127042], "Equity Scheme - Mid Cap Fund"),
        ("Nippon India Credit Risk Fund", [118780],
         "Debt Scheme - Credit Risk Fund")]


def test_a_code_already_selected_is_not_added_twice():
    rows = A.parse_nav_text(FEED)
    funds = A.fund_names(rows)
    assert A.recover_known(
        rows, funds, _known(147704, 9, "Its Old Name Fund")) == []


def test_names_nobody_can_place_are_reported_without_the_etfs():
    rows = A.parse_nav_text(FEED)
    funds = A.fund_names(rows)
    funds += A.recover_known(
        rows, funds, _known(127042, 7, "Motilal Oswal Midcap Fund"))
    assert A.without_plan(rows, funds) == ["Motilal Oswal Large Cap Fund"]


@pytest.mark.parametrize("name,end", [
    ("HDFC Nifty SDL Oct 2026 Index Fund", dt.date(2026, 10, 31)),
    ("Axis Nifty SDL September 2026 Debt Index Fund", dt.date(2026, 9, 30)),
    ("BANDHAN CRISIL IBX 90:10 SDL PLUS GILT NOV 2026 INDEX FUND",
     dt.date(2026, 11, 30)),
    ("Tata Nifty G Sec Dec 2026 Index Fund", dt.date(2026, 12, 31)),
    ("Bandhan CRISIL IBX 10:90 Gilt Plus SDL Index Dec 2029 Fund",
     dt.date(2029, 12, 31)),
    ("X Gilt Feb 2028 Fund", dt.date(2028, 2, 29)),
    ("Kotak FMP Series 145 390 Days", None),
    ("Marathon 2030 Fund", None), ("HDFC Mid Cap Fund", None), (None, None)])
def test_maturity_is_read_from_the_name(name, end):
    assert maturity(name) == end


def test_a_fund_is_live_until_its_month_is_over():
    name = "Tata Nifty G Sec Dec 2026 Index Fund"
    assert not has_matured(name, dt.date(2026, 12, 31))
    assert has_matured(name, dt.date(2027, 1, 1))
    assert not has_matured("HDFC Mid Cap Fund", TODAY)


# ── against the database ─────────────────────────────────────────────────────

@pytest.fixture()
def conn(dsn):
    import psycopg2

    from swp_planner.ingest import store as S
    c = psycopg2.connect(dsn)
    with c.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS india CASCADE")
    c.commit()
    S.apply_schema(c)
    F.apply_schema(c)
    yield c
    c.close()


def _store(conn, fund_id, name, code, latest):
    F.upsert_fund(conn, fund_id, name, amfi_name=name, match_score=97.0,
                  seo_web_url=f"/mutual-funds/x/{fund_id}",
                  amfi_scheme_code=code)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO india.fund_holding (fund_id, as_on,"
                    " company_id, instrument_code, line_no, company,"
                    " asset_class, percent, last_updated_date)"
                    " VALUES (%s,%s,5,'3',0,'REC Ltd.','debt',5,%s)",
                    (fund_id, latest, latest))
    conn.commit()


NO_MATCH = lambda n, exclude_ids=(): _match(  # noqa: E731
    found=False, reason="best score 81.4 below 88.0")


def test_known_schemes_prefers_the_id_with_the_newest_month(conn):
    _store(conn, 1, "ICICI SDL Old", 555, OCT)
    _store(conn, 42684, "ICICI SDL New", 555, NOV)
    k = F.known_schemes(conn)[555]
    assert (k["fund_id"], k["latest"]) == (42684, NOV)


def test_a_renamed_fund_falls_back_to_its_stored_match(conn):
    _store(conn, 7, "HSBC Short Duration Fund", 151, OCT)
    urls = []
    row = FB.do_one(
        conn, "HSBC Short Term Fund", None, _loader(), today=TODAY,
        fetch=lambda u: urls.append(u) or PAGE, resolve=NO_MATCH,
        scheme=dict(scheme_codes=[151]), stored=F.known_schemes(conn)[151])
    assert (row["status"], row["fund_id"]) == ("ok", 7)
    assert urls[-1].endswith("/mutual-funds/x/portfolio-details/7")
    assert F.known_schemes(conn)[151]["amfi_name"] == "HSBC Short Term Fund"


def test_a_recovered_fund_does_not_search_at_all(conn):
    _store(conn, 7, "Motilal Oswal Midcap Fund", 127042, OCT)

    def never(*a, **k):
        raise AssertionError("searched")
    row = FB.do_one(
        conn, "Motilal Oswal Midcap Fund", None, _loader(), today=TODAY,
        fetch=lambda u: PAGE, resolve=never,
        scheme=dict(scheme_codes=[127042], recovered=True),
        stored=F.known_schemes(conn)[127042])
    assert (row["status"], row["fund_id"]) == ("ok", 7)


def test_an_unknown_fund_is_still_no_match(conn):
    row = FB.do_one(conn, "New Fund", None, _loader(), today=TODAY,
                    fetch=lambda u: PAGE, resolve=NO_MATCH,
                    scheme=dict(scheme_codes=[9]), stored=None)
    assert row["status"] == "no_match"


def test_a_stored_id_taken_by_another_scheme_is_a_conflict_not_a_loop(conn):
    _store(conn, 7, "Old Name Fund", 151, OCT)
    F.log_attempt(conn, "Someone Else Fund", "ok", on=TODAY, fund_id=7)
    row = FB.do_one(conn, "New Name Fund", None, _loader(), today=TODAY,
                    fetch=lambda u: PAGE, resolve=NO_MATCH,
                    scheme=dict(scheme_codes=[151]),
                    stored=F.known_schemes(conn)[151])
    assert row["status"] in ("conflict", "no_match")


def test_behind_attempts_only_the_late_ones(conn, dsn, monkeypatch, capsys):
    _store(conn, 7, "Motilal Oswal Midcap Fund", 127042, OCT)
    _store(conn, 9, "Motilal Oswal Large and Midcap Fund", 147704, NOV)
    real = A.load
    monkeypatch.setattr(FB.A, "fetch_nav_text", lambda *a, **k: FEED)
    monkeypatch.setattr(FB.A, "load",
                        lambda **k: real(min_funds=1, **k))
    tried = []
    monkeypatch.setattr(FB, "do_one", lambda c, name, *a, **k: tried.append(
        (name, k["stored"]["fund_id"])) or dict(status="ok", fund_id=1))
    assert FB.main(["--dsn", dsn, "--behind", "--delay", "0"]) == 0
    assert tried == [("Motilal Oswal Midcap Fund", 7)]
    out = capsys.readouterr().out
    assert "1 stored funds are behind 2026-11-30" in out
    assert "Motilal Oswal Large Cap Fund" in out


def test_a_dead_side_pocket_does_not_take_the_funds_place():
    """Real lines, AMFI file of 22 December 2026."""
    rows = A.parse_nav_text("""
Open Ended Schemes(Debt Scheme - Ultra Short Duration Fund)

Nippon India Mutual Fund
147675;-;INF204KB10H2;Nippon India Ultra Short Term Fund;Direct Plan;Growth Option;0.0000;10-Mar-2022
143494;INF204K01YH3;-;Nippon India Ultra Short Term Fund;Direct Plan;Growth Option;4899.6032;22-Dec-2026
""")
    fund, = A.fund_names(A.live_rows(rows))
    assert fund["scheme_codes"] == [143494]


def test_rows_without_a_date_are_kept():
    rows = [dict(scheme_code=1, nav_date=None),
            dict(scheme_code=2, nav_date=TODAY),
            dict(scheme_code=3, nav_date=dt.date(2024, 1, 1))]
    assert [r["scheme_code"] for r in A.live_rows(rows)] == [1, 2]
