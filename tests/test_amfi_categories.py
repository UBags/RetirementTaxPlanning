"""SEBI's 2026 category names, folded back onto the ones the code is written in."""
import importlib.util
import pathlib

import pytest

from swp_planner.funddata import build_nav_corpus as B
from swp_planner.funddata import get_amfi_fund_schemes_names as G
from swp_planner.funddata.amfi_format import canonical_category as C
from swp_planner.ingest import amfi_schemes as A
from swp_planner.simulation import percentile_metrics as PM

_p = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "fund_rank.py"
_spec = importlib.util.spec_from_file_location("fund_rank_cat", _p)
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)

D = "Income/Debt Oriented Schemes - "
PAIRS = [
    ("Equity Schemes - Mid Cap Fund", "Equity Scheme - Mid Cap Fund"),
    ("Equity Schemes - Large & Mid Cap Fund",
     "Equity Scheme - Large & Mid Cap Fund"),
    ("Equity Schemes - ELSS- Tax Saver Fund", "Equity Scheme - ELSS"),
    ("Equity Schemes - Sectoral Fund", "Equity Scheme - Sectoral/ Thematic"),
    ("Equity Schemes - Thematic Fund", "Equity Scheme - Sectoral/ Thematic"),
    ("Hybrid Schemes - Equity Savings Fund", "Hybrid Scheme - Equity Savings"),
    ("Hybrid Schemes - Multi Asset Allocation Fund",
     "Hybrid Scheme - Multi Asset Allocation"),
    ("Hybrid Schemes - Balanced Advantage Fund/ Dynamic Asset Allocation Fund",
     "Hybrid Scheme - Dynamic Asset Allocation or Balanced Advantage"),
    (D + "Liquid Fund", "Debt Scheme - Liquid Fund"),
    (D + "Short Term Fund", "Debt Scheme - Short Duration Fund"),
    (D + "Medium Term Fund", "Debt Scheme - Medium Duration Fund"),
    (D + "Medium to Long Term Fund", "Debt Scheme - Medium to Long Duration Fund"),
    (D + "Long Term Fund", "Debt Scheme - Long Duration Fund"),
    (D + "Ultra Short Term Fund", "Debt Scheme - Ultra Short Duration Fund"),
    (D + "Ultra Short to Short Term Fund", "Debt Scheme - Low Duration Fund"),
    (D + "Dynamic Term Fund", "Debt Scheme - Dynamic Bond"),
    (D + "Floating Interest Rates Fund", "Debt Scheme - Floater Fund"),
    (D + "Banking and PSU Debt Fund", "Debt Scheme - Banking and PSU Fund"),
    ("Solution Oriented Schemes ** - Retirement Fund",
     "Solution Oriented Scheme - Retirement Fund"),
    ("Index Funds - Equity Funds", "Other Scheme - Index Funds"),
    ("Index Funds - Debt Funds", "Other Scheme - Index Funds"),
    ("Fund of Funds Scheme (Domestic) - Fund of Funds Scheme (Domestic)",
     "Other Scheme - FoF Domestic"),
    ("Overseas Fund of Funds - Fund of Funds investing overseas",
     "Other Scheme - FoF Overseas"),
]


@pytest.mark.parametrize("new,old", PAIRS)
def test_new_name_maps_to_old_and_old_is_left_alone(new, old):
    assert C(new) == old
    assert C(old) == old


@pytest.mark.parametrize("name", [
    None, "", "Income", D.replace("Income/Debt Oriented", "Life Cycle") + "X",
    "Exchange Traded Funds (ETFs) - Silver ETF"])
def test_unknown_categories_pass_through(name):
    assert C(name) == name


def test_new_debt_sectoral_is_not_mistaken_for_the_equity_one():
    assert C(D + "Sectoral Fund") == "Debt Scheme - Sectoral Fund"


@pytest.mark.parametrize("new,old", PAIRS)
def test_every_reader_of_a_header_agrees(new, old):
    header = f"Open Ended Schemes({new})"
    row = "1;X;-;Some Good Fund;Direct Plan;Growth;10.0;21-Dec-2026"
    text = f"{header}\n\nHouse\n{row}\n"
    assert A.parse_nav_text(text)[0]["category"] == old
    assert G._parse_nav_text(text)[0][0] == old
    assert B._subcategory(header) == old.rsplit(" - ", 1)[-1]


def test_a_category_split_across_both_names_is_one_peer_group():
    funds = [dict(category=c) for c in
             ["Equity Scheme - Mid Cap Fund"] * 6
             + ["Equity Schemes - Mid Cap Fund"] * 6]
    groups = R.peer_groups(funds)
    assert {k: len(v) for k, v in groups.items()} == {
        "Equity Scheme - Mid Cap Fund": 12}


def test_low_duration_under_its_new_name_is_still_not_a_liquid_fund():
    assert not PM.is_liquid_fund(C(D + "Ultra Short to Short Term Fund"))
    assert PM.is_liquid_fund(C(D + "Liquid Fund"))
