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
    s.to_schedule()                     # as the app does on opening a file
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
        def get_params(self): return 200, None, 2.5, 3.0, 1, False, 3, 0, 0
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
    assert gui.tax_category(amfi) == want


@pytest.mark.parametrize("name,want", [
    ("SBI Nifty 50 Index Fund", "equity"),
    ("Bandhan CRISIL IBX Gilt April 2028 Index Fund", "debt"),
    ("Kotak Nifty SDL Apr 2032 Top 12 Equal Weight Index Fund", "debt"),
    ("Axis Silver Index Fund", "other")])
def test_index_funds_are_taxed_by_what_they_hold(name, want):
    from swp_planner.funddata.fund_kind import true_type
    from swp_planner.optimiser.allocate_funds import _is_equity
    amfi = "Other Scheme - Index Funds"
    assert gui.tax_category(amfi, name) == want
    assert gui.tax_category(true_type(amfi, name)) == want
    assert _is_equity(true_type(amfi, name)) == (want == "equity")


def test_a_crash_while_saving_leaves_the_project(window, monkeypatch, tmp_path):
    path = str(tmp_path / "t.swp.json")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (path, ""))
    window._save_project()
    before = open(path).read()
    monkeypatch.setattr(gui.os, "fsync", lambda _: 1 / 0)
    window._save_project()
    assert open(path).read() == before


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


# ── while it calculates, and afterwards ──────────────────────────────────────
def test_the_window_waits_and_says_so(window, monkeypatch):
    seen, real = {}, gui._calculate

    def slow(state, minimise):
        gui.QThread.msleep(1300)
        return real(state, minimise)
    monkeypatch.setattr(gui, "_calculate", slow)

    def look():
        seen.setdefault("text", window.lbl_busy.text())
        seen.setdefault("shades", set()).add(window.lbl_busy.styleSheet())
        seen["button"] = window.btn_run.isEnabled()
        seen["menus"] = window.menuBar().isEnabled()
        window._run_calculations()                  # does not start another
        window.close()                              # waits for the end
        seen["open"] = window.isVisible()
    window.show()
    for ms in (200, 700, 1200):
        gui.QTimer.singleShot(ms, look)
    window._run_calculations()
    assert seen["text"] == "Calculating the 30-year cash flow"
    assert len(seen["shades"]) == 2                 # it flashes
    assert not seen["button"] and not seen["menus"] and seen["open"]
    assert window.btn_run.isEnabled() and window.menuBar().isEnabled()
    assert window.lbl_busy.text().startswith("Calculated ")
    assert "again" not in window.lbl_busy.text() and window._last_yearly_rows


def test_an_error_in_the_calculation_is_shown(window, monkeypatch):
    def broken(*a):
        raise ValueError("no such fund")
    monkeypatch.setattr(gui, "_calculate", broken)
    window._run_calculations()
    assert "no such fund" in window.said[0][2] and window.btn_run.isEnabled()


def save_as(window, monkeypatch, path):
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        lambda *a, **k: (str(path), ""))
    window._save_project()


def test_cash_flows_come_back_with_the_project(window, qtbot, tmp_path, monkeypatch):
    window._run_calculations()
    results = window._last_results
    path = tmp_path / "t_project.swp.json"
    save_as(window, monkeypatch, path)
    again = gui.MainWindow(output_dir=tmp_path, user_name="t")
    qtbot.addWidget(again)
    again.load_project(path)
    assert again._last_results == results
    assert again._scenario_results[1] is None
    assert "Run Calculations" not in again.lbl_busy.text()
    assert again.tab_pm_l.itemAt(1).widget().rowCount() >= len(results[0])

    # A later run is kept without saving the project again
    again.chk_tax_optimise.setChecked(True)
    again._run_calculations()
    third = gui.MainWindow(output_dir=tmp_path, user_name="t")
    qtbot.addWidget(third)
    third.load_project(path)
    assert third._last_results == again._last_results
    assert third._scenario_huf_draws == again._scenario_huf_draws
    assert third.chk_tax_optimise.isChecked()

    # The plan was changed after the run: shown, but not as up to date
    third.state.annual_requirements = {1: 30.0}
    save_as(third, monkeypatch, path)
    again.load_project(path)
    assert again._last_results == third._last_results
    assert "Run Calculations again" in again.lbl_busy.text()

    # A project without cash flows does not keep the ones on show
    save_as(window, monkeypatch, tmp_path / "other.swp.json")
    for p in tmp_path.glob("other.option*"):
        p.unlink()
    again.load_project(tmp_path / "other.swp.json")
    assert again._last_results is None and again.tab_pm_l.count() == 1


def test_a_damaged_results_file_is_ignored(window, tmp_path, monkeypatch):
    window._run_calculations()
    path = tmp_path / "t_project.swp.json"
    save_as(window, monkeypatch, path)
    (tmp_path / "t_project.option1.results.json.gz").write_bytes(b"\x1f\x8bnot")
    window.load_project(path)
    assert window._last_results is None and not window.said


def test_a_new_project_has_no_money_until_the_schedule_does(qtbot, tmp_path, monkeypatch):
    w = gui.MainWindow(output_dir=tmp_path, user_name="t")
    qtbot.addWidget(w)
    said = []
    monkeypatch.setattr(QMessageBox, "information",
                        lambda *a: said.append(a[2]))
    w._run_calculations()
    assert "Investment Schedule" in said[0] and w._last_results is None
    d = w.state.investment_date
    for s in w.scenarios:
        s.windfalls = [WindfallEntry(d.year, 300.0, "personal", d.month)]
    w._run_calculations()
    first = w._last_results[0][0]
    assert first.windfall_personal == 300.0
    assert first.corpus_debt_start + first.corpus_equity_start == pytest.approx(
        300, rel=.02)


def test_an_older_file_opens_with_its_money_in_a_row(window, tmp_path):
    old = plan()
    old.schedule_only, old.windfalls = False, []
    d = old.to_dict()
    del d["schedule_only"]
    path = tmp_path / "old.swp.json"
    path.write_text(json.dumps(d))
    window.load_project(path)
    assert all(s.schedule_only and [w.amount for w in s.windfalls]
               == [pytest.approx(350.0)] for s in window.scenarios)


def test_capital_is_allocated_only_after_the_schedule(window, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(window, "_offer_newer_metrics",
                        lambda path: opened.append(path))
    rows = window.state.windfalls
    window.state.windfalls = []
    window._run_capital_allocation()
    assert not opened and window.said[-1][1] == "Allocate Capital"
    assert "Investment Schedule" in window.said[-1][2]
    window.state.windfalls = rows
    window._run_capital_allocation()
    assert opened

    # The amount to divide is the money in the schedule, whatever was saved
    csv = tmp_path / "m.csv"
    csv.write_text("Scheme Name\n")
    window.state.allocation_params = {"total_money": 12.0}
    dlg = gui.AllocateCapitalDialog(csv, tmp_path, window.state)
    assert dlg._total_money() == pytest.approx(350 + 190)
    dlg.deleteLater()


def test_amounts_of_the_funds_follow_the_schedule(window, monkeypatch):
    class Dialog:
        def __init__(self, state, parent):
            state.windfalls = [WindfallEntry(2030, 500.0, "personal", 1),
                               WindfallEntry(2032, 75.0, "huf", 1)]

        def exec(self):
            return 1
    monkeypatch.setattr(gui, "InvestmentScheduleDialog", Dialog)
    window.scenarios[1] = plan()
    shares = [f.allocation / 350 for f in window.state.allocation_chunks[1].funds]
    window._open_schedule()
    for s in window.scenarios[:2]:
        assert s.total_allocation() == pytest.approx(575)
        assert [f.allocation / 575 for f in s.allocation_chunks[1].funds
                ] == pytest.approx(shares)
