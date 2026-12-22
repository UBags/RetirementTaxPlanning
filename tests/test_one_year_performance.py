"""1-year return against the 5- and 7-year CAGR."""
import importlib.util
import pathlib

import pandas as pd
import pytest

_p = (pathlib.Path(__file__).resolve().parent.parent / "scripts"
      / "find_funds_with_relatively_good_1_yr_performance.py")
_spec = importlib.util.spec_from_file_location("one_year", _p)
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

L = "Equity Scheme - Large Cap Fund"
METRICS = pd.DataFrame(
    [[L, "Up on both Fund", .20, .15, .14],
     [L, "Down on both Fund", .05, .18, .16],
     [L, "Up on 5 down on 7 Fund", .15, .14, .17],
     [L, "No seven years Fund", .16, .12, None],
     [L, "Too young Fund", .30, None, None],
     ["Debt", "Gilt Jun 2027 Index Fund", .07, .06, .06]],
    columns=["Fund Type", "Fund Name", "1Y_CAGR", "5Y_CAGR", "7Y_CAGR"])


def test_who_is_keeping_up_and_who_is_left_out():
    df = M.compare(METRICS).set_index("Fund Name")
    assert df["keeping_up"].to_dict() == {
        "Up on both Fund": True, "No seven years Fund": True,
        "Down on both Fund": False, "Up on 5 down on 7 Fund": False}


def test_gaps_are_in_percent_and_measured_against_the_category():
    df = M.compare(METRICS).set_index("Fund Name")
    assert df.loc["Up on both Fund", "gap5"] == pytest.approx(5.0)
    # gaps 5, -13, 1, 4: median 2.5
    assert df.loc["Up on both Fund", "vs_peers5"] == pytest.approx(2.5)
    assert not df.loc["No seven years Fund", "good_long_run"]


def test_it_runs_end_to_end(tmp_path, capsys):
    src, out = tmp_path / "m.csv", tmp_path / "o.csv"
    METRICS.to_csv(src, index=False)
    assert M.main(["--metrics", str(src), "--out", str(out)]) == 0
    assert len(pd.read_csv(out)) == 4
    text = capsys.readouterr().out
    assert "2 of 4 are keeping up" in text
    assert "Up on both Fund" in text and "Down on both Fund" not in text
