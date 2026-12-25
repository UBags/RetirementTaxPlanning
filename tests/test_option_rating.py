# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""What an option earns for the risk it takes."""
from types import SimpleNamespace as NS

import pytest

from swp_planner.core.option_rating import rate


def option(*periods):
    """periods: (first year, last year, volatility %, worst fall %)"""
    return NS(allocation_chunks=[
        NS(year_from=a, year_to=b,
           funds=[NS(allocation=60.0, std_dev=s, max_dd=-d / 100),
                  NS(allocation=40.0, std_dev=s, max_dd=-d / 100)])
        for a, b, s, d in periods])


def months(years, put_in, draw, growth, purse="personal"):
    """100 at the start, `draw` a month, growing at `growth` a year."""
    rows, corpus = [], 0.0
    for m in range(12 * years):
        paid = put_in if m == 0 else 0.0
        corpus = corpus * (1 + growth) ** (1 / 12) + paid
        row = dict(month_idx=m, fy_year=m // 12 + 1, windfall_personal=0.0,
                   windfall_huf=0.0, wd_debt=draw, wd_equity=0.0, wd_other=0.0,
                   corpus_debt_start=corpus, corpus_equity_start=0.0,
                   corpus_other_start=0.0, corpus_equity_end=0.0,
                   corpus_other_end=0.0)
        row[f"windfall_{purse}"] = paid
        corpus -= draw
        rows.append(NS(**row, corpus_debt_end=corpus))
    return rows


@pytest.mark.parametrize("draw", [0.0, 0.5])
def test_cagr_counts_withdrawals(draw):
    r = rate(option((1, 10, 2, 1)), months(10, 100, draw, .07),
             months(10, 50, 0, .07, "huf"), .055)
    assert r.cagr == pytest.approx(7.0, abs=1e-6)
    assert (r.std, r.fall, r.risk) == pytest.approx((2, 1, 1.5))
    assert r.reward == pytest.approx(1.0)


def test_an_early_loss_counts_with_the_growth_it_loses():
    """Nothing put in or drawn: each month's money comes to the same at the
    end, so risk counts the same whenever it is taken."""
    rows = months(10, 100, 0, .10)
    early = rate(option((1, 5, 4, 4), (6, 10, 1, 1)), rows, [], .05)
    late = rate(option((1, 5, 1, 1), (6, 10, 4, 4)), rows, [], .05)
    assert early.risk == pytest.approx(late.risk)
    assert early.risk == pytest.approx(((16 + 1) / 2) ** .5)   # not 2.5
    assert early.fall_cost == pytest.approx(.04 * early.left)
    assert (early.worst_years, late.worst_years) == ("1–5", "6–10")
    # Money added later makes late risk count for more
    added = months(10, 100, 0, .10)
    for r in added[60:]:
        r.corpus_debt_start += 300 * 1.1 ** ((r.month_idx - 60) / 12)
        r.corpus_debt_end = r.corpus_debt_start
    added[60].windfall_personal = 300.0
    early = rate(option((1, 5, 4, 4), (6, 10, 1, 1)), added, [], .05)
    late = rate(option((1, 5, 1, 1), (6, 10, 4, 4)), added, [], .05)
    assert early.risk < late.risk and early.cagr == pytest.approx(10)


def test_the_spread_is_that_of_simulated_returns():
    import numpy as np
    rows = months(10, 100, 0.4, .07)
    r = rate(option((1, 4, 6, 1), (5, 10, 2, 1)), rows, [], .05)
    rng, corpus = np.random.default_rng(1), np.full(20000, 100.0)
    for m in range(120):
        if m:
            corpus = corpus * 1.07 ** (1 / 12)
        yearly = 6 if m < 48 else 2
        corpus = corpus * (1 + yearly / 100 / 12 ** .5
                           * rng.standard_normal(20000)) - 0.4
    assert corpus.mean() == pytest.approx(r.left, rel=.01)
    assert corpus.std() == pytest.approx(r.spread, rel=.03)


def test_options_too_close_to_tell_apart_share_first_place():
    from swp_planner.core.option_rating import ranks
    assert ranks([.79, .71, None, .75]) == ["1=", "1=", None, "1="]
    assert ranks([1.0, .5, .8]) == ["1", "3", "2"]
    assert ranks([1.0, .9, .5]) == ["1=", "1=", "3"]
    assert ranks([None]) == [None]


def test_nothing_to_rate():
    assert rate(option(), months(2, 100, 0, .07), [], .05) is None
    assert rate(option((1, 2, 1, 1)), months(2, 0, 0, .07), [], .05) is None


def test_the_table_ranks_the_options(qtbot):
    from swp_planner.gui.compare_dialog import CompareOptionsDialog
    rows = months(10, 100, 0, .07)
    d = CompareOptionsDialog([
        (option((1, 10, 3, 3)), (rows, [], [], []), False),
        (option((1, 10, 1, 1)), (rows, [], [], []), True),
        (option((1, 10, 2, 2)), (rows, [], [], []), False),
        (option(), None, False)])
    qtbot.addWidget(d)
    assert [d.table.item(i, 1).text() for i in range(4)] == ["3", "1", "2", "–"]
    assert d.table.item(1, 0).text() == "Option 2 *"
