# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""The app end to end: every way of running a plan describes the same plan."""
import copy
import json

import pytest

pytest.importorskip("PySide6", reason="Qt not available")

from PySide6.QtWidgets import QFileDialog, QMessageBox  # noqa: E402

from swp_planner.config.configuration import config  # noqa: E402
from swp_planner.core.models import (  # noqa: E402
    AllocationChunk,
    HUFWithdrawalChunk,
    OtherIncome,
    WindfallEntry,
    default_state,
)
from swp_planner.gui import main as gui  # noqa: E402


def plan():
    """Two periods, a taxable income, and an HUF that inherits in FY5."""
    s = default_state()
    late = copy.deepcopy(s.funds)
    for i, f in enumerate(late):
        f.allocation *= 1.6 if i % 2 else 0.4
    s.allocation_chunks = [AllocationChunk(1, 15, copy.deepcopy(s.funds)),
                           AllocationChunk(16, 30, late)]
    total = sum(f.allocation for f in s.funds)
    for ac in s.allocation_chunks:
        size = sum(f.allocation for f in ac.funds)
        for f in ac.funds:
            f.allocation *= 350.0 / size
    assert total > 0
    s.annual_requirements = {1: 35.0, 11: 42.5, 21: 47.5}
    s.personal_income = OtherIncome(taxable_interest=6.0, tax_free_interest=9.0)
    s.windfalls = [WindfallEntry(5, 190.0, "huf")]
    s.huf_withdrawal_chunks = [HUFWithdrawalChunk(1, 30, 0.0)]
    return s


@pytest.fixture
def window(qtbot, tmp_path, monkeypatch):
    w = gui.MainWindow(output_dir=tmp_path, user_name="t")
    qtbot.addWidget(w)
    w.state = plan()
    w.said = []
    for kind in ("critical", "warning", "information"):
        monkeypatch.setattr(QMessageBox, kind,
                            lambda *a, k=kind: w.said.append((k, a[1], a[2])))
    return w


def tax(yearly):
    return sum(y.tax_personal + y.tax_huf for y in yearly)


def test_minimise_taxes_lowers_tax_and_still_pays_the_requirement(window):
    before = copy.deepcopy(window.state.annual_requirements)
    window._run_calculations()
    plain = window._last_yearly_rows
    window.chk_tax_optimise.setChecked(True)
    window._run_calculations()
    best = window._last_yearly_rows
    assert not window.said
    assert tax(best) < tax(plain) - 5
    for a, b in zip(plain, best):
        assert b.net_cash_total == pytest.approx(a.net_cash_total, abs=.03)
    # It used to rewrite the user's own requirement, which was then saved
    assert window.state.annual_requirements == before
    assert not window.state.huf_annual_requirements
    window.chk_tax_optimise.setChecked(False)
    window._run_calculations()
    assert tax(window._last_yearly_rows) == pytest.approx(tax(plain))


@pytest.mark.parametrize("minimise", [False, True])
def test_sensitivity_and_monte_carlo_start_from_the_same_plan(
        window, monkeypatch, minimise):
    window.chk_tax_optimise.setChecked(minimise)
    window._run_calculations()
    shown = window._last_yearly_rows

    alt = copy.deepcopy(window.state.return_chunks)
    for c in alt:
        c.annual_return -= .02

    class Sens:
        def __init__(self, *a): pass
        def exec(self): return True
        def get_scenarios(self): return [dict(name="low", return_chunks=alt)]

    class MC(Sens):
        def get_params(self): return 200, None, 2.5, 3.0, 1, False, 3
    monkeypatch.setattr(gui, "SensitivityDialog", Sens)
    monkeypatch.setattr(gui, "MonteCarloDialog", MC)
    window._run_sensitivity()
    base = window._last_sensitivity["Base Case"]
    assert [y.net_cash_total for y in base] == pytest.approx(
        [y.net_cash_total for y in shown])
    assert tax(base) == pytest.approx(tax(shown))

    def corpus(y):
        return sum(getattr(y, f"corpus_{k}_{w}") for w in ("personal", "huf")
                   for k in ("debt", "equity", "other"))
    assert corpus(window._last_sensitivity["low"][-1]) < corpus(base[-1])
    window._run_monte_carlo()
    assert window._last_mc.corpus_det[-1] == pytest.approx(corpus(shown[-1]))
    assert not window.said


def test_a_plan_that_falls_short_says_so_and_still_shows(window):
    window.state.annual_requirements = {1: 90.0}
    window._run_calculations()
    assert [(k, t) for k, t, _ in window.said] == [
        ("warning", "Plan Falls Short")]
    assert len(window._last_yearly_rows) == 30


def test_sensitivity_table_covers_the_whole_plan(window):
    rows = window._last_yearly_rows
    window._run_calculations()
    rows = window._last_yearly_rows
    for n in (12, 30):
        assert gui.build_sensitivity_table({"a": rows[:n]}).rowCount() == n


def test_save_and_open_give_the_same_plan(window, tmp_path, monkeypatch):
    window._run_calculations()
    want = [y.net_cash_total for y in window._last_yearly_rows]
    path = str(tmp_path / "p.swp.json")
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        lambda *a, **k: (path, ""))
    monkeypatch.setattr(QFileDialog, "getOpenFileName",
                        lambda *a, **k: (path, ""))
    window._save_project()
    # a project saved by the old 'Minimise taxes' carries draws like these
    data = json.load(open(path))
    data["scenarios"][0]["huf_annual_requirements"] = {"9": 50.0}
    json.dump(data, open(path, "w"))
    window._open_project()
    window._run_calculations()
    assert [y.net_cash_total for y in window._last_yearly_rows] == want
    assert not window.said


@pytest.mark.parametrize("amfi,want", [
    ("Hybrid Scheme - Equity Savings", "equity"),
    ("Hybrid Scheme - Conservative Hybrid Fund", "debt"),
    ("Hybrid Scheme - Dynamic Asset Allocation or Balanced Advantage", "other"),
    ("Hybrid Scheme - Arbitrage Fund", "equity"),
    ("Debt Scheme - Credit Risk Fund", "debt")])
def test_tax_treatment_by_category(amfi, want):
    assert gui._classify_fund_type(amfi) == want


def test_drawdown_is_a_fraction_everywhere(tmp_path):
    """The sticky optimiser used to divide it by 100 a second time."""
    from swp_planner.core.models import FundEntry
    from swp_planner.optimiser.allocate_funds import _fund_list_to_df
    f = copy.deepcopy(default_state().funds[0])
    assert isinstance(f, FundEntry) and f.max_dd == -.01
    assert _fund_list_to_df([f])["adj_dd"].tolist() == [-.01]


def test_the_march_trades_are_exported_when_the_harvest_is_on(
        window, tmp_path, monkeypatch):
    monkeypatch.setattr(gui.PrefixDialog, "exec", lambda self: True)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory",
                        lambda *a, **k: str(tmp_path))
    out = tmp_path / "t_Opt1_March_Trades.csv"
    window._run_calculations()
    window._save_all_csvs()
    assert not out.exists()
    monkeypatch.setitem(config._data, "yearly_harvest", True)
    window._run_calculations()
    window._save_all_csvs()
    rows = out.read_text(encoding="utf-8-sig").splitlines()
    assert rows[0] == "FY Year,Purse,Action,Fund Name,Amount (L),Gain (L)"
    assert {r.split(",")[1] for r in rows[1:]} == {"Personal", "HUF"}
    assert {r.split(",")[2] for r in rows[1:]} == {"Sell", "Buy"}
