"""
Phase 1.2 — network/cache isolation and RNG determinism for monte_carlo.

Three things are pinned here.

1. **The isolation actually isolates.** Outbound TCP raises; the debt history
   cache points at a tmpdir, not at the owner's.

2. **History needs no network.** The Nifty 50 used to come from an index fund,
   by a code that was not its own, and without a connection the simulation
   changed to log-normal. Both indices are part of the program now.

3. **The bootstrap path, against frozen history.** `mc_history.json` is a
   committed capture of both, by financial year, so that a figure added in
   April does not move the snapshots by itself. Generate it with
   `python scripts/capture_mc_history.py`.

The snapshot here is thin on purpose — percentiles and ruin probability, not
the full (n_sims, 30) array. It exists to catch "someone changed the clamp
order" or "someone reseeded", not to freeze float noise.
"""
from __future__ import annotations

import json
import warnings
from pathlib import Path

import numpy as np
import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "mc_history.json"
SNAPSHOT_DIR = Path(__file__).parent / "snapshots"
CAPTURE_HINT = (
    "tests/golden/fixtures/mc_history.json is absent. Generate it once with "
    "`python scripts/capture_mc_history.py` (that script is allowed to use "
    "the network; tests are not)."
)


# ── 1. the isolation isolates ────────────────────────────────────────────────

def test_outbound_tcp_is_blocked():
    import socket
    with pytest.raises(RuntimeError, match="Outbound TCP blocked"):
        socket.create_connection(("api.mfapi.in", 443), timeout=1)

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(RuntimeError, match="Outbound TCP blocked"):
            s.connect(("127.0.0.1", 9))
    finally:
        s.close()


def test_unix_sockets_are_not_blocked():
    """Headless Qt and DBus need AF_UNIX; the guard must not be a blunt
    instrument that breaks them."""
    import socket
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        with pytest.raises(OSError):        # nothing listening — but NOT RuntimeError
            s.connect("/tmp/definitely-not-a-real-socket-abc123")
    finally:
        s.close()


def test_the_mc_cache_points_outside_the_project(project_root):
    """
    A test run must neither read the owner's cache (results would depend on
    when it was last refreshed) nor overwrite it.
    """
    from swp_planner.simulation import monte_carlo as mc
    for name in ("_DEBT_CACHE_CSV",):
        p = Path(getattr(mc, name)).resolve()
        assert project_root.resolve() not in p.parents, (
            f"{name} still points inside the project at {p} — a test run can "
            "read or clobber the real one")


def test_history_needs_no_network():
    from swp_planner.simulation import monte_carlo as mc
    eq, dbt = mc.nifty_history(), mc.debt_history()
    assert len(eq) >= 26 and len(dbt) >= 25
    # What everyone knows of the Nifty: 2008-09, 2009-10 and the year to Covid
    assert eq.returns[2008] == pytest.approx(-.362, abs=.001)
    assert eq.returns[2009] == pytest.approx(.738, abs=.001)
    assert eq.returns[2019] == pytest.approx(-.260, abs=.001)
    assert all(-.05 < r < .2 for r in dbt.returns.values())
    assert mc.debt_history().returns == pytest.approx(dbt.returns)   # the cache


def test_a_financial_year_is_twelve_months():
    import pandas as pd

    from swp_planner.simulation import monte_carlo as mc
    ends = pd.date_range("2020-03-31", periods=25, freq="ME")
    h = mc._fy_returns(pd.Series(1.01 ** np.arange(25), ends), -1, 1)
    assert h.returns == pytest.approx({2020: 1.01 ** 12 - 1,
                                       2021: 1.01 ** 12 - 1})


def test_only_years_that_both_have_and_that_follow_each_other():
    from swp_planner.simulation import monte_carlo as mc
    a = mc.History(dict.fromkeys(range(2000, 2020), 0.0), .1)
    b = mc.History(dict.fromkeys([2001, *range(2003, 2025)], 0.0), .1)
    assert mc._joined(a, b) == list(range(2003, 2020))


@pytest.mark.slow
def test_bootstrap_runs_offline(scenario):
    from swp_planner.simulation.monte_carlo import run_monte_carlo
    label, state = scenario
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        res = run_monte_carlo(state, n_sims=80, seed=3, use_bootstrap=True)
    assert res.method_used == "block_bootstrap", label
    assert res.history.startswith("2000-01 to ")


# ── 2. RNG determinism ───────────────────────────────────────────────────────

@pytest.mark.slow
def test_same_seed_same_everything(scenario):
    from swp_planner.simulation.monte_carlo import run_monte_carlo
    label, state = scenario
    a = run_monte_carlo(state, n_sims=120, seed=7, use_bootstrap=False)
    b = run_monte_carlo(state, n_sims=120, seed=7, use_bootstrap=False)
    assert np.array_equal(a.corpus_raw, b.corpus_raw), label
    assert a.ruin_probability == b.ruin_probability, label


@pytest.mark.slow
def test_different_seed_different_paths(scenario):
    """Guards the opposite failure: a seed that is accepted and ignored."""
    from swp_planner.simulation.monte_carlo import run_monte_carlo
    label, state = scenario
    a = run_monte_carlo(state, n_sims=120, seed=7, use_bootstrap=False)
    b = run_monte_carlo(state, n_sims=120, seed=8, use_bootstrap=False)
    assert not np.array_equal(a.corpus_raw, b.corpus_raw), (
        f"{label}: changing the seed changed nothing — seeding is not wired "
        "through to the generators")


# ── 3. the bootstrap path, against frozen history ────────────────────────────

@pytest.fixture(scope="session")
def mc_history():
    if not FIXTURE.exists():
        pytest.skip(CAPTURE_HINT)
    from swp_planner.simulation.monte_carlo import History
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return tuple(History({int(y): r for y, r in data[k]["returns"].items()},
                         data[k]["sigma"]) for k in ("equity", "debt"))


@pytest.fixture
def frozen_bootstrap(mc_history, monkeypatch):
    """Feed the committed history to run_monte_carlo in place of the fetchers."""
    from swp_planner.simulation import monte_carlo as mc
    eq, dbt = mc_history
    monkeypatch.setattr(mc, "nifty_history", lambda: eq)
    monkeypatch.setattr(mc, "debt_history", lambda: dbt)
    return eq, dbt


@pytest.mark.slow
def test_bootstrap_runs_against_frozen_history(frozen_bootstrap, scenario):
    from swp_planner.simulation.monte_carlo import run_monte_carlo
    label, state = scenario
    res = run_monte_carlo(state, n_sims=200, seed=42, use_bootstrap=True)
    assert res.method_used == "block_bootstrap", (
        f"{label}: fell back to log-normal despite frozen history being supplied")
    assert res.n_equity_years == len(frozen_bootstrap[0])
    # the §2.2 band must hold on this path too, not just the log-normal one
    assert np.isfinite(res.corpus_p50).all()
    assert (res.caps > res.floors).all()


@pytest.mark.slow
def test_bootstrap_percentiles_snapshot(frozen_bootstrap, scenario, request):
    """
    The point of Phase 1.2: MC output becomes comparable run-to-run.

    Regenerate deliberately, as with the engine snapshots:
        pytest tests/golden/test_mc_isolation.py --regen-golden -q
    and review the diff. A snapshot regenerated without review is worth
    nothing.

    THE SCHEDULE IS SOLVED FIRST, as the application does. Since Phase B
    state.annual_requirements is a NET target, and run_monte_carlo() called
    without a gross_schedule falls back to reading it as a GROSS withdrawal
    -- the pre-Phase-B meaning. A snapshot taken that way pins behaviour
    nothing runs, which is the objection that moved the engine snapshots onto
    project_plan. Monte Carlo stress-tests the plan the deterministic solve
    chose; it does not re-plan per path.

    KNOWN COVERAGE LIMIT. Every fixture scenario is 100% debt, so this
    snapshot is sensitive to the DEBT series and completely insensitive to
    the equity one — perturbing a Nifty year moves it by exactly zero. See
    test_equity_history_is_dead_weight_for_all_debt_portfolios below. It
    still catches band changes, clamp-order changes and reseeding, which is
    what §2.2 needed and did not have.
    """
    from swp_planner.core.net_income_plan import project_plan
    from swp_planner.simulation.monte_carlo import run_monte_carlo
    label, state = scenario
    _, _, _, _, solution = project_plan(state)
    res = run_monte_carlo(state, n_sims=500, seed=42, use_bootstrap=True,
                          gross_schedule=solution.gross,
                          transition_plan=solution.transition_plan)

    rows = ["fy,corpus_p5,corpus_p50,corpus_p95,ruin_by_fy"]
    for i in range(30):
        rows.append(f"{i + 1},{res.corpus_p5[i]:.6f},{res.corpus_p50[i]:.6f},"
                    f"{res.corpus_p95[i]:.6f},{res.ruin_by_fy[i]:.6f}")
    rows.append(f"# ruin_probability={res.ruin_probability:.6f}")
    rows.append(f"# band_fy1=[{res.floors[0]:.6f},{res.caps[0]:.6f}] "
                f"sigma_fy1={res.sigmas[0]:.6f}")
    rows.append(f"# method={res.method_used} n_eq={res.n_equity_years} "
                f"n_dbt={res.n_debt_years} block={res.block_length}")
    body = "\n".join(rows) + "\n"

    snap = SNAPSHOT_DIR / f"mc_{label}_bootstrap.csv"
    if request.config.getoption("--regen-golden"):
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        snap.write_text(body, encoding="utf-8")
        pytest.skip(f"regenerated {snap.name}")

    if not snap.exists():
        pytest.skip(f"{snap.name} absent — create it with --regen-golden")

    expected = snap.read_text(encoding="utf-8")
    if expected == body:
        return

    diffs = [f"  {e} -> {g}"
             for e, g in zip(expected.splitlines(), body.splitlines()) if e != g]
    pytest.fail(
        f"{label}: Monte Carlo bootstrap output moved.\n"
        f"{len(diffs)} line(s) differ, first few:\n" + "\n".join(diffs[:8]) +
        "\n\nIf this was intended (a §2.2-style band change, a new financial "
        "year captured into mc_history.json), regenerate with --regen-golden "
        "as a separate reviewed commit."
    )


# ── 4. what the bootstrap path actually depends on ───────────────────────────

def test_the_nifty_does_not_matter_to_a_plan_without_equity(
        frozen_bootstrap, scenario, monkeypatch):
    from swp_planner.simulation import monte_carlo as mc
    label, state = scenario
    if any(f.fund_type != "debt" for fy in range(1, 31)
           for f in state.get_funds_for_year(fy)):
        pytest.skip(f"{label} holds equity or other funds")
    eq, _ = frozen_bootstrap
    base = mc.run_monte_carlo(state, n_sims=300, seed=42)
    monkeypatch.setattr(mc, "nifty_history", lambda: mc.History(
        {y: r * 3 for y, r in eq.returns.items()}, eq.sigma))
    after = mc.run_monte_carlo(state, n_sims=300, seed=42)
    assert np.array_equal(base.corpus_p50, after.corpus_p50), label


@pytest.mark.slow
def test_without_debt_history_it_says_so_and_uses_log_normal(
        frozen_bootstrap, scenario, monkeypatch):
    from swp_planner.simulation import monte_carlo as mc
    label, state = scenario
    monkeypatch.setattr(mc, "debt_history", lambda: None)
    with pytest.warns(RuntimeWarning, match="log-normal"):
        res = mc.run_monte_carlo(state, n_sims=80, seed=5)
    assert res.method_used == "log_normal", label


@pytest.mark.slow
def test_the_band_hardly_cuts_the_bootstrap(frozen_bootstrap, scenario):
    """A third of the draws used to lie on an edge: the index moves more than
    the funds held, and its deviations were taken as they were."""
    from swp_planner.simulation.monte_carlo import run_monte_carlo
    label, state = scenario
    assert run_monte_carlo(state, n_sims=1500).clamped < .1, label
