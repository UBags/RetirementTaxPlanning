# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""The simulation starts from the plan, and says when income is not met."""
import numpy as np
import pytest
from test_investment_schedule import scheduled

from swp_planner.core.net_income_plan import project_plan
from swp_planner.simulation import monte_carlo as mc


def run(state, **kw):
    *_, sol = project_plan(state)
    return mc.run_monte_carlo(state, **{
        "n_sims": 400, "gross_schedule": sol.gross,
        "transition_plan": sol.transition_plan, **kw})


def plan(income, **kw):
    s = scheduled()
    s.income_changes = []
    s.annual_requirements = {1: income}
    s.huf_withdrawal_chunks = []
    for k, v in kw.items():
        setattr(s, k, v)
    return s


@pytest.mark.parametrize("income", [0.0, 40.0])
def test_without_volatility_it_is_the_plan(income):
    """With a short first year, money that comes in later, and two purses."""
    r = run(plan(income), sigma_override=0.0, use_bootstrap=False)
    assert r.corpus_p5 == pytest.approx(r.corpus_det, abs=.01)
    assert r.corpus_p95 == pytest.approx(r.corpus_det, abs=.01)
    assert r.cash_p50 == pytest.approx(r.cash_det, abs=.01)


def test_nothing_invested_yet_is_not_a_failure():
    r = run(plan(0.0), use_bootstrap=False)
    assert r.ruin_probability == 0 and r.depleted_by_fy[-1] == 0


def test_income_that_the_plan_does_not_meet_is_not_met_by_any_path():
    s = plan(500.0)
    *_, sol = project_plan(s)
    first = min(sol.shortfalls)
    r = run(s)
    assert r.ruin_by_fy[first - 1] == 1.0


def test_running_empty_stops_the_income():
    s = plan(40.0)
    *_, sol = project_plan(s)
    lost = run(s, credit_chance=1.0, credit_loss=.9)
    assert lost.ruin_probability == 1.0
    assert lost.depleted_by_fy[-1] == 1.0
    assert lost.cash_p50[-1] < lost.cash_det[-1]
    assert (np.diff(lost.ruin_by_fy) >= 0).all()


def test_a_credit_crisis_spares_gilt_and_overnight():
    s = plan(0.0)
    held = mc._held(s, mc_years(s))
    assert (held["credit"] <= held["debt"] + 1e-12).all()
    calm = run(s, seed=3)
    crisis = run(s, seed=3, credit_chance=.1, credit_loss=.1)
    assert crisis.median_final_corpus < calm.median_final_corpus
    for c in s.allocation_chunks:
        for f in c.funds:
            if f.fund_type == "debt":
                f.amfi_fund_type = "Debt Scheme - Gilt Fund"
    for f in s.funds:
        if f.fund_type == "debt":
            f.amfi_fund_type = "Debt Scheme - Overnight Fund"
    assert not mc._held(s, mc_years(s))["credit"].any()


def mc_years(state):
    from swp_planner.core.engine import Engine
    return Engine(state).run()[1]


def test_each_year_moves_with_what_it_holds():
    """The mix of the first period used to be that of all thirty years."""
    s = plan(0.0)
    held = mc._held(s, mc_years(s))
    assert (held["equity"] + held["debt"]) == pytest.approx(np.ones(30))
