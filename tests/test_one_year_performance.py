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


def test_top_third_needs_all_three_periods_and_enough_peers():
    rows = [["C", f"F{i}", i / 100, i / 100, i / 100] for i in range(1, 10)]
    rows[8][4] = None                       # best on 1Y and 5Y, no 7Y history
    rows[7][2] = 0.0                        # poor over 5Y
    rows += [["Small", f"S{i}", i / 100, i / 100, i / 100] for i in range(1, 6)]
    df = M.compare(pd.DataFrame(rows, columns=METRICS.columns))
    df = df.set_index("Fund Name")
    assert df.loc["F9", "5Y_rank"] == pytest.approx(100)
    assert set(df.index[df["top_third_all"]]) == {"F7"}
    assert "vs_peers5" in df.columns


def test_jump_free_ranking_drops_a_fund_that_lived_on_one_recovery(
        tmp_path, capsys):
    cols = [*METRICS.columns, *M.CLEAN]
    rows = [["Debt Scheme - C", f"F{i}", *[i / 100] * 6] for i in range(1, 10)]
    rows[8][5:] = [.001] * 3                # best only because of its jumps
    df = M.compare(pd.DataFrame(rows, columns=cols)).set_index("Fund Name")
    assert df.loc["F9", "top_third_all"]
    assert not df.loc["F9", "top_third_no_jumps"]
    assert df.loc["F8", "top_third_no_jumps"]

    src, out = tmp_path / "m.csv", tmp_path / "o.csv"
    pd.DataFrame(rows, columns=cols).to_csv(src, index=False)
    assert M.main(["--metrics", str(src), "--out", str(out)]) == 0
    text = capsys.readouterr().out
    assert "F9" in text.split("ONLY BECAUSE OF JUMPS")[1]


def test_a_fund_that_only_qualifies_with_its_losses_left_out_does_not():
    cols = [*METRICS.columns, *M.CLEAN]
    rows = [["Debt Scheme - C", f"F{i}", *[i / 100] * 6] for i in range(1, 10)]
    rows[0][5:] = [.5] * 3                  # worst fund, best without its loss
    df = M.compare(pd.DataFrame(rows, columns=cols)).set_index("Fund Name")
    assert df.loc["F1", "7Y_clean_rank"] == 100
    assert not df.loc["F1", "top_third_no_jumps"]
