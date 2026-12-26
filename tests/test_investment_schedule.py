# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Money that goes in after the plan starts, and what it buys."""
import dataclasses
import os
from collections import defaultdict
from datetime import date

import pytest

from swp_planner.core.engine import Engine
from swp_planner.core.inflow_allocator import MIN_BUY, Limits, allocate_inflow
from swp_planner.core.models import (
    AppState,
    FundEntry,
    IncomeChange,
    OtherIncome,
    WindfallEntry,
    YearIncome,
    empty_state,
)
from tests.test_independent_audit import plan


def fund(name, kind="Debt Scheme - A", **k):
    return FundEntry(name, k.pop("type", "debt"), 0.0, amfi_fund_type=kind,
                     pctile_cagr_3=k.pop("ret", 7.0), **k)


# ── What to buy ───────────────────────────────────────────────────────────────

def test_with_nothing_held_it_buys_the_target():
    t = {"P one": .5, "Q two": .3, "R three": .2}
    got = allocate_inflow({}, 40.0, t, {n: fund(n) for n in t})
    assert got == pytest.approx({"P one": 20.0, "Q two": 12.0, "R three": 8.0})


def test_holdings_count_and_the_fund_furthest_behind_comes_first():
    t = {"P one": .5, "Q two": .3, "R three": .2}
    funds = {n: fund(n) for n in [*t, "Old fund"]}
    held = {"P one": 60.0, "Q two": 20.0, "Old fund": 10.0}
    got = allocate_inflow(held, 10.0, t, funds)
    assert got == pytest.approx({"R three": 10.0})       # 20 short; Q 10
    got = allocate_inflow(held, 100.0, t, funds)
    assert sum(got.values()) == pytest.approx(100.0)
    assert "Old fund" not in got
    short = {n: 1 - (held.get(n, 0) + got.get(n, 0)) / (t[n] * 190) for n in t}
    assert max(short.values()) == pytest.approx(10 / 190, abs=1e-3)


def test_limits_hold_for_what_is_held_and_bought_together():
    funds = {"Aa x": fund("Aa x", "K1"), "Aa y": fund("Aa y", "K2"),
             "Bb x": fund("Bb x", "K1"), "Cc z": fund("Cc z", "K3"),
             "Dd w": fund("Dd w", "K4")}
    t = dict.fromkeys(funds, .2)
    # House Aa is at 45 of 100, past its cap of 42, and so gets nothing more
    held = {"Aa x": 25.0, "Aa y": 20.0, "Bb x": 5.0, "Cc z": 20.0}
    got = allocate_inflow(held, 30.0, t, funds,
                          Limits(per_fund=25, per_type=45, per_amc=42))
    after = {n: held.get(n, 0) + got.get(n, 0) for n in funds}
    assert "Aa x" not in got and "Aa y" not in got
    assert max(after["Bb x"], after["Cc z"], after["Dd w"]) <= 25 + 1e-6
    assert after["Aa x"] + after["Bb x"] <= 45 + 1e-6
    assert sum(got.values()) == pytest.approx(30.0)


def test_return_is_brought_back_to_the_limit():
    funds = {"Hi one": fund("Hi one", ret=9.0), "Lo two": fund("Lo two", ret=5.0),
             "Lo three": fund("Lo three", ret=5.0)}
    t = {"Hi one": .5, "Lo two": .25, "Lo three": .25}          # 7.0
    held = {"Lo two": 25.0, "Hi one": 45.0}
    free = allocate_inflow(held, 30.0, t, funds)
    kept = allocate_inflow(held, 30.0, t, funds, Limits(min_return=7.0))
    ret = lambda b: sum(funds[n].expected_return() * (  # noqa: E731
        held.get(n, 0) + b.get(n, 0)) for n in funds) / 100
    assert ret(kept) >= 6.95 - 1e-6
    assert ret(kept) >= ret(free) - 1e-9


def test_no_purchase_is_too_small_and_a_little_money_still_goes_in():
    t = {f"F{i} x": .1 for i in range(10)}
    funds = {n: fund(n) for n in t}
    got = allocate_inflow(dict.fromkeys(t, 10.0), 0.12, t, funds,
                          Limits(per_fund=11))
    assert sum(got.values()) == pytest.approx(0.12)
    assert min(got.values()) >= MIN_BUY - 1e-9
    assert allocate_inflow({}, 0.01, t, funds) and not allocate_inflow(
        {}, 0.0, t, funds)


# ── When it goes in ───────────────────────────────────────────────────────────

def scheduled():
    s = plan()
    s.schedule_only = True
    s.investment_date = date(2026, 12, 23)
    s.windfalls = [
        WindfallEntry(2026, 275.0, "personal", 12),
        *(WindfallEntry(2027, 25.0, "personal", m) for m in (2, 5, 8)),
        WindfallEntry(2029, 100.0, "personal", 9),
        WindfallEntry(2031, 120.0, "huf", 7)]
    s.income_changes = [IncomeChange(2027, 8, OtherIncome(
        taxable_interest=1.2, pension=1.4, rental=3.4, rental_growth=3.0))]
    return s


def test_each_amount_is_bought_in_its_month():
    s = scheduled()
    p, _, h, _ = Engine(s).run()
    bought = {k: {r.month_idx: sum(t.value for t in r.trades
                                   if t.action == "Buy")
                  for r in rows if any(t.action == "Buy" for t in r.trades)}
              for k, rows in (("p", p), ("h", h))}
    assert bought["p"] == pytest.approx(
        {0: 275.0, 2: 25.0, 5: 25.0, 8: 25.0, 33: 100.0})
    assert bought["h"] == pytest.approx({55: 120.0})
    # Money in, growth and money out account for the corpus of each month
    end = None
    for r in p:
        start = r.corpus_debt_start + r.corpus_equity_start
        if end is not None:
            assert 0 <= start - r.windfall_personal - end < .012 * (end + 1)
        end = r.corpus_debt_end + r.corpus_equity_end


def test_other_income_changes_within_a_year():
    s = scheduled()
    old, new = s.personal_income, s.income_changes[0].personal
    y1, y2, y3 = (s.other_income("personal", fy) for fy in (1, 2, 3))
    assert y1.taxable == pytest.approx(old.taxable(1, 4))
    # April to July as before; the new figures from August
    assert y2.taxable == pytest.approx(old.taxable(1, 4) + new.taxable(1, 8))
    assert y2.non_taxable == pytest.approx(old.non_taxable(2, 4))
    pension = 1.4
    assert y2.assessable == pytest.approx(
        pension - .75 + .7 * (3.25 * 4 + 3.4 * 8) / 12
        + (3.75 * 4 + 1.2 * 8) / 12)
    # Four more months at the same figures, and a rise in August
    assert y3.taxable == pytest.approx(new.taxable(1, 4) + new.taxable(2, 8))
    assert s.other_income("huf", 2).taxable == 0.0


def test_growth_comes_every_12_months_from_the_entry():
    """Rent from January 2027 goes up each January, whatever else changes."""
    from swp_planner.core.models import income_in_month
    rent = dict(rental=3.25, rental_growth=5.0)
    tables = [(0, OtherIncome()),
              (1, OtherIncome(taxable_interest=21.0, **rent)),
              (25, OtherIncome(taxable_interest=7.0, rental=3.58,
                               rental_growth=5.0)),
              (31, OtherIncome(taxable_interest=3.0, rental=3.58,
                               rental_growth=5.0))]
    at = lambda m: income_in_month(tables, m)  # noqa: E731
    assert [round(at(m).rental, 2) for m in (0, 1, 12, 13, 25, 31, 36, 37, 49)
            ] == [0.0, 3.25, 3.25, 3.41, 3.58, 3.58, 3.58, 3.76, 3.95]
    assert at(30).taxable_interest == 7.0 and at(31).taxable_interest == 3.0
    # A new amount, or a new rate, starts its own 12 months
    tables.append((34, OtherIncome(rental=4.0, rental_growth=5.0)))
    assert [round(at(m).rental, 2) for m in (37, 45, 46)] == [4.0, 4.0, 4.2]


def test_the_deposit_is_counted_from_the_month_it_is_invested():
    s = scheduled()
    s.personal_income, s.income_changes = OtherIncome(), []
    s.individual_debt_chunks[0].slabs = [
        dataclasses.replace(s.individual_debt_chunks[0].slabs[0], lower=0.0,
                            upper=1e9, rate=.1)]
    for c in s.individual_debt_chunks:
        c.exempt_limit = 0.0
    months = 350 * 12 - 75 * 12 + 25 * (11 + 8) + 25 * 12       # Feb came in FY1
    assert Engine(s)._fd_tax("personal", 2) == pytest.approx(
        months / 12 * s.get_fd_rate(2) * .1 * 1.04)


def test_an_older_plan_turned_into_a_schedule_gives_the_same():
    old, new = plan(), plan()
    for s in (old, new):
        s.investment_date = date(2027, 4, 1)
    new.to_schedule()
    assert new.windfalls[0] == WindfallEntry(2027, 350.0, "personal", 4)
    assert new.personal_income == new.huf_income == OtherIncome()
    for a, b in zip(Engine(old).run()[:3], Engine(new).run()[:3]):
        for x, y in zip(a, b, strict=True):
            x, y = dataclasses.asdict(x), dataclasses.asdict(y)
            for r in (x, y):            # now shown as invested that month
                r.pop("windfall_personal", None)
            assert x == pytest.approx(y) if not any(
                isinstance(v, (list, dict)) for v in x.values()) else all(
                y[k] == (pytest.approx(v) if isinstance(v, float) else y[k])
                for k, v in x.items())


def test_an_empty_plan_has_nothing_and_the_huf_can_start_too():
    s = empty_state()
    assert s.opening_money("personal") == s.opening_money("huf") == 0
    assert s.other_income("personal", 1) == YearIncome(0.0, 0.0, 0.0)
    s = scheduled()
    s.windfalls = [WindfallEntry(2026, 100.0, "huf", 12)]
    p, _, h, _ = Engine(s).run()
    assert p[0].corpus_debt_start == 0.0 and h[0].windfall_huf == 100.0
    assert 100 < h[0].corpus_debt_start < 101
    assert sum(t.value for t in h[0].trades if t.action == "Buy"
               ) == pytest.approx(100.0)
    s.windfalls[0].target = "personal"
    assert Engine(s).run()[0][0].corpus_debt_start == pytest.approx(
        h[0].corpus_debt_start)


def test_a_file_with_a_later_part_of_the_starting_corpus():
    d = plan().to_dict()
    del d["schedule_only"]
    d["windfalls"] = [dict(year=2027, month=2, amount=50.0, target="personal",
                           source="corpus")]
    s = AppState.from_dict(d)
    assert s.schedule_only
    assert [w.amount for w in s.windfalls] == [300.0, 50.0]


def test_a_project_without_months_is_as_it_was():
    s = plan()
    assert [s.inflow_month(w) for w in s.windfalls] == [
        s._first_month(4), s._first_month(6)]
    p, *_ = Engine(s).run()
    r = next(r for r in p if r.windfall_personal)
    mix = {f.name: f.allocation / 350 for f in s.get_funds_for_year(4)
           if f.allocation}
    got = defaultdict(float)
    for t in r.trades:
        if t.action == "Buy":
            got[t.fund_name] += t.value
    assert got == pytest.approx({n: 100 * w for n, w in mix.items()})
    again = AppState.from_dict(scheduled().to_dict())
    assert again.windfalls == scheduled().windfalls
    assert again.income_changes == scheduled().income_changes


# ── The windows ───────────────────────────────────────────────────────────────

@pytest.fixture
def app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_rows_and_the_income_from_each(app, monkeypatch):
    from swp_planner.gui import schedule_dialog as sd
    s = empty_state()
    s.investment_date = date(2026, 12, 23)
    dlg = sd.InvestmentScheduleDialog(s)
    dlg._add()                                  # the first is the first month
    assert [r.date for r in dlg.rows] == [(2026, 12)]
    dlg.table.cellWidget(0, 2).setValue(100.0)
    dlg._repeat(3, 2)
    assert [r.date for r in dlg.rows] == [
        (2026, 12), (2027, 2), (2027, 4), (2027, 6)]
    dlg.table.cellWidget(1, 2).setValue(40.0)
    dlg.table.cellWidget(2, 0).setCurrentIndex(4)               # May
    dlg.table.cellWidget(3, 3).setCurrentIndex(1)               # HUF

    shown = []

    def enter(row, **values):
        def answer(self):
            shown.append(self._shown)
            if values:
                self.income = (OtherIncome(**values), shown[-1][1])
            return 1
        monkeypatch.setattr(sd.IncomeFromDialog, "exec", answer)
        dlg.table.cellWidget(row, 4).click()

    text = lambda: [dlg.table.cellWidget(i, 4).text().split(": ")[1]  # noqa: E731
                    for i in range(4)]
    assert text() == ["none"] * 4
    enter(0, pension=2.0, pension_growth=10.0)
    enter(2)                                    # looked at, not changed
    assert text() == ["changed here"] + ["as before"] * 3
    enter(3, pension=1.0)
    assert [x[0].pension for x in shown] == [0.0, 2.0, 2.0]
    dlg._add()
    dlg.rows[-1].entry.year = 2040              # no money and no income: gone
    dlg._save()
    assert [(w.year, w.month, w.amount, w.target) for w in s.windfalls] == [
        (2026, 12, 100.0, "personal"), (2027, 2, 40.0, "personal"),
        (2027, 5, 100.0, "personal"), (2027, 6, 100.0, "huf")]
    assert [(c.year, c.month, c.personal.pension) for c in s.income_changes
            ] == [(2026, 12, 2.0), (2027, 6, 1.0)]
    # An amount that a later row leaves alone follows a change before it
    dlg = sd.InvestmentScheduleDialog(s)
    enter(1, pension=2.0, pension_growth=10.0, rental=5.0)
    assert dlg.rows[3].income[0] == OtherIncome(pension=1.0, rental=5.0)
    # The same again, and back to the row before
    dlg = sd.InvestmentScheduleDialog(s)
    monkeypatch.setattr(sd.IncomeFromDialog, "exec",
                        lambda self: self.AS_ABOVE)
    dlg.table.cellWidget(3, 4).click()
    dlg._save()
    assert len(s.income_changes) == 1 and len(s.windfalls) == 4


def test_rows_outside_the_plan_are_refused(app, monkeypatch):
    from swp_planner.gui import schedule_dialog as sd
    said = []
    monkeypatch.setattr(sd.QMessageBox, "warning",
                        lambda *a: said.append(a[2]))
    s = scheduled()
    dlg = sd.InvestmentScheduleDialog(s)
    dlg.rows[0].entry.month = 3
    dlg._save()
    assert not dlg.result() and "Mar 2026" in said[0]
    assert s.windfalls == scheduled().windfalls


def test_funds_are_grouped_by_sub_category(app):
    from swp_planner.gui.fund_dialog import FundAllocationDialog
    s = plan()
    s.allocation_chunks = []
    s.funds = [
        FundEntry(n, "debt", a, amfi_fund_type=f"Debt Scheme - {k}",
                  combined_ratio=c)
        for n, k, a, c in (("a", "X", 5, .9), ("b", "Y", 9, .8),
                           ("c", "X", 7, .3), ("d", "Y", 20, .7),
                           ("e", "Z", 1, .99))]
    dlg = FundAllocationDialog(s)
    first = [dlg.table.item(r, 0).text() for r in range(dlg.table.rowCount())]
    assert [t.split("   ")[0] for t in first] == [
        "Z", "e", "Y", "d", "b", "X", "c", "a"]
    assert "0.750" in first[2] and "29.00 L (69.0%)" in first[2]
    dlg.table.item(3, 3).setText("21")              # the amount of fund d
    assert dlg.funds[3].allocation == 21.0
    dlg._on_cell_entered(2, 0)                      # a heading has no chart
    dlg.combo_sort.setCurrentIndex(1)               # and a plain list no heading
    assert dlg.table.rowCount() == 5


def test_the_simulation_gets_the_personal_money_too():
    from swp_planner.simulation.monte_carlo import run_monte_carlo
    s = scheduled()
    s.income_changes = []
    s.annual_requirements = {1: 0.0}
    s.huf_withdrawal_chunks = []
    r = run_monte_carlo(s, n_sims=2000, use_bootstrap=False)
    # Before and after each amount, and at the end of the short first year
    for fy in (1, 2, 4, 8):
        assert r.corpus_p50[fy - 1] == pytest.approx(r.corpus_det[fy - 1],
                                                     rel=.03)


def test_a_fund_house_counts_in_both_purses():
    """A quarter at most with one house: the other purse has its share
    already, so this one buys less of it."""
    funds = {n: fund(n, f"Kind {i}") for i, n in enumerate(
        ["Axis one", "Birla two", "Canara three", "DSP four", "Edel five"])}
    t = dict.fromkeys(funds, .2)
    limits = Limits(per_type=100, per_amc=25)
    alone = allocate_inflow({}, 100.0, t, funds, limits)
    assert alone["Axis one"] == pytest.approx(20)
    both = allocate_inflow({}, 100.0, t, funds, limits, {
        "Axis one": 40.0, "Birla two": 60.0})
    assert both.get("Axis one", 0) == pytest.approx(10, abs=.1)
    assert both.get("Birla two", 0) == pytest.approx(0, abs=.1)
    assert sum(both.values()) == pytest.approx(100)


def test_a_sub_category_counts_in_both_purses():
    funds = {"Axis one": fund("Axis one", "A"), "Birla two": fund("Birla two", "A"),
             "Canara three": fund("Canara three", "B"),
             "DSP four": fund("DSP four", "C")}
    t = {"Axis one": .3, "Canara three": .35, "DSP four": .35}
    got = allocate_inflow({}, 100.0, t, funds, Limits(per_type=40, per_amc=100),
                          {"Birla two": 70.0, "DSP four": 30.0})
    assert got["Axis one"] == pytest.approx(200 * .4 - 70, abs=.1)
    assert got["DSP four"] <= 200 * .4 - 30 + .1


def test_the_other_purse_never_keeps_money_from_going_in():
    funds = {"Axis one": fund("Axis one")}
    assert allocate_inflow({}, 5.0, {"Axis one": 1.0}, funds, Limits(per_amc=10),
                           {"Axis one": 500.0}) == {"Axis one": 5.0}


def test_confidence_is_kept_and_older_projects_are_certain():
    s = empty_state()
    s.windfalls = [WindfallEntry(2028, 50.0, "huf", 4, confidence=60.0)]
    w, = AppState.from_dict(s.to_dict()).windfalls
    assert w.confidence == 60 and not w.certain
    d = s.to_dict()
    del d["windfalls"][0]["confidence"]
    assert AppState.from_dict(d).windfalls[0].certain
