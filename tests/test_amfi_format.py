"""The AMFI feed in both layouts, through every parser that reads it."""
import io

import pytest

from swp_planner.funddata import get_amfi_fund_schemes_names as G
from swp_planner.funddata import get_funds_data as D
from swp_planner.funddata.amfi_format import split_nav_line
from swp_planner.ingest import amfi_schemes as A

OLD = """Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Net Asset Value;Date

Open Ended Schemes(Debt Scheme - Banking and PSU Fund)

Franklin Templeton Mutual Fund

129008;INF090I01KR8;-;Franklin India Banking & PSU Debt Fund - Direct Plan - Growth;25.5220;21-Dec-2026
129006;INF090I01KO5;-;Franklin India Banking & PSU Debt Fund - Regular Plan - Growth;24.3257;21-Dec-2026
129009;INF090I01KS6;INF090I01KT4;Franklin India Banking & PSU Debt Fund - Direct Plan - IDCW;11.3739;21-Dec-2026
100123;INF204K01234;-;Nippon India Growth Fund - Direct Plan - Growth Option;3200.5;21-Dec-2026
100124;INF204K01242;-;Nippon India Growth Fund - Direct Plan - IDCW Option;900.1;21-Dec-2026
120001;INF109K01234;-;ICICI Prudential Regular Savings Fund - Direct Plan - Growth;70.1;21-Dec-2026
120002;INF109K01235;-;ICICI Prudential Regular Savings Fund - Regular Plan - Growth;65.1;21-Dec-2026
130001;INF663L01234;-;PGIM India Liquid Fund - Direct Plan - Direct Growth;350.1;21-Dec-2026
"""

NEW = """Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;Net Asset Value;Date

Open Ended Schemes(Debt Scheme - Banking and PSU Fund)

Franklin Templeton Mutual Fund

129008;INF090I01KR8;-;Franklin India Banking & PSU Debt Fund;Direct Plan;Growth;25.5220;21-Dec-2026
129006;INF090I01KO5;-;Franklin India Banking & PSU Debt Fund;Regular Plan;Growth;24.3257;21-Dec-2026
129009;INF090I01KS6;INF090I01KT4;Franklin India Banking & PSU Debt Fund;Direct Plan;IDCW;11.3739;21-Dec-2026
100123;INF204K01234;-;Nippon India Growth Fund;Direct Plan;Growth Option;3200.5;21-Dec-2026
100124;INF204K01242;-;Nippon India Growth Fund;Direct Plan;IDCW Option;900.1;21-Dec-2026
120001;INF109K01234;-;ICICI Prudential Regular Savings Fund;Direct Plan;Growth;70.1;21-Dec-2026
120002;INF109K01235;-;ICICI Prudential Regular Savings Fund;Regular Plan;Growth;65.1;21-Dec-2026
130001;INF663L01234;-;PGIM India Liquid Fund;Direct Plan;Direct Growth;350.1;21-Dec-2026
"""


def test_both_layouts_give_identical_rows():
    assert A.parse_nav_text(NEW) == A.parse_nav_text(OLD)
    assert len(A.parse_nav_text(NEW)) == 8


def test_nav_and_date_are_not_the_plan_and_option():
    row = split_nav_line(
        "129008;INF090I01KR8;-;Some Fund;Direct Plan;Growth;25.52;21-Dec-2026")
    assert row == ["129008", "INF090I01KR8", "-",
                   "Some Fund - Direct Plan - Growth", "25.52", "21-Dec-2026"]


@pytest.mark.parametrize("plan,option", [("", ""), ("-", "-")])
def test_blank_plan_and_option_leave_the_name_alone(plan, option):
    row = split_nav_line(f"1;X;-;Nifty 50 ETF;{plan};{option};10.0;21-Dec-2026")
    assert row[3] == "Nifty 50 ETF"


@pytest.mark.parametrize("line", [
    "", "HDFC Mutual Fund", NEW.splitlines()[0], "Open Ended Schemes(X)"])
def test_non_rows_are_none(line):
    assert split_nav_line(line) is None


@pytest.mark.parametrize("text", [OLD, NEW])
def test_direct_growth_selection(text):
    funds = {f["name"]: f["scheme_codes"]
             for f in A.fund_names(A.parse_nav_text(text))}
    assert funds == {
        "Franklin India Banking & PSU Debt Fund": [129008],
        "Nippon India Growth Fund": [100123],
        "ICICI Prudential Regular Savings Fund": [120001],
        "PGIM India Liquid Fund": [130001]}


def test_gui_fund_list_is_the_same_from_either_layout():
    assert G._parse_nav_text(NEW) == G._parse_nav_text(OLD)
    assert len(G._parse_nav_text(NEW)) == 4


def test_metrics_master_still_finds_direct_growth(monkeypatch):
    def master(text):
        monkeypatch.setattr(D, "_amfi_master", None)
        monkeypatch.setattr(D, "_get", lambda url: type("R", (), {"text": text}))
        return D._load_amfi_master()
    new = master(NEW)
    assert new.equals(master(OLD))
    assert set(new[new.is_direct & new.is_growth].scheme_code) == {
        129008, 100123, 120001, 130001}
    monkeypatch.setattr(D, "_amfi_master", None)


def _opener(text):
    return lambda url, timeout=None: io.BytesIO(text.encode())


def test_an_implausibly_small_universe_raises_rather_than_returning_empty():
    with pytest.raises(A.FeedFormatError, match="only 4 funds.*Plan;Option"):
        A.load(opener=_opener(NEW))


def test_the_floor_can_be_lowered_deliberately():
    assert len(A.load(opener=_opener(NEW), min_funds=1)) == 4
