# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""The plan's own trade list, worked through again by other code.

Everything the tables show is rebuilt from the trades: units held in each
account, first in first out; the gain in each sale; the corpus by type; the
tax on the year; and the cash in hand. Nothing here calls the engine's
arithmetic, so a mistake there cannot hide behind itself.
"""
import math
from collections import defaultdict, deque

import pytest

from swp_planner.config.configuration import config
from swp_planner.core.models import (
    AllocationChunk,
    FundEntry,
    HUFWithdrawalChunk,
    OtherIncome,
    WindfallEntry,
    default_state,
)
from swp_planner.core.net_income_plan import PLAN_TOL, project_plan

CESS = 1.04
near = lambda x: pytest.approx(x, abs=1e-6)  # noqa: E731


def plan():
    """Debt on four different curves, and an arbitrage fund that comes late."""
    s = default_state()

    def debt(name, low, high, now, half, amount, nav):
        return FundEntry(name, "debt", amount, forward_model="cycle",
                         cycle_low=low, cycle_high=high, now_cagr_3=now,
                         half_cycle_months=half, pctile_cagr_3=7.0, nav=nav)

    def funds(*amounts):
        return [debt("A", 5.5, 8.6, 7.1, 18, amounts[0], 27.4),
                debt("B", 6.8, 9.3, 8.7, 27, amounts[1], 39.2),
                debt("C", 4.7, 7.6, 6.8, 23, amounts[2], 4346.2),
                debt("D", 5.1, 9.0, 6.5, 40, amounts[3], 80.8),
                FundEntry("Arb", "equity", amounts[4], pctile_cagr_3=6.0,
                          nav=38.1)]
    s.allocation_chunks = [AllocationChunk(1, 12, funds(120, 90, 90, 50, 0)),
                           AllocationChunk(13, 30, funds(60, 110, 60, 50, 70))]
    s.annual_requirements = {1: 36.0, 6: 40.0, 11: 45.0, 21: 52.0}
    s.personal_income = OtherIncome(
        taxable_interest=3.75, pension=1.4, rental=3.25, rental_growth=3.0,
        tax_free_interest=7.1, other_non_taxable=3.25)
    s.windfalls = [WindfallEntry(4, 100.0, "personal"),
                   WindfallEntry(6, 120.0, "huf")]
    s.huf_withdrawal_chunks = [HUFWithdrawalChunk(1, 10, 0.0),
                               HUFWithdrawalChunk(11, 30, 11.0)]
    return s


def of_year(chunks, year):
    return next(c for c in chunks if c.year_from <= year <= c.year_to)


def slab_tax(income, chunk, person, elsewhere=0.0):
    tax = sum(max(0.0, min(income, x.upper) - x.lower) * x.rate
              for x in chunk.slabs)
    if person:              # the rebate, with its marginal relief: the limit
        # is on the whole income, also what is taxed at a rate of its own
        tax = min(tax, max(0.0, income + elsewhere - chunk.exempt_limit))
    return tax * CESS


@pytest.fixture(params=[(3, False), (1, False), (1, True)],
                ids=["three accounts", "one account", "money with a date"])
def done(request, monkeypatch):
    config.get("cess_rate")
    monkeypatch.setitem(config._data, "yearly_harvest", True)
    s = plan()
    s.accounts_per_fund, dated = request.param
    if dated:           # the same months, but the plan chooses what to buy
        start = s.investment_date
        for w in s.windfalls:
            at = start.year * 12 + start.month - 1 + s.inflow_month(w)
            w.year, w.month = at // 12, at % 12 + 1
    personal, yearly, huf, *_ = project_plan(s)
    return s, dict(personal=personal, huf=huf), yearly


def test_everything_follows_from_the_trades(done):
    s, months, yearly = done
    kind = {f.name: f.fund_type for c in s.allocation_chunks for f in c.funds}
    gains = {p: defaultdict(lambda: defaultdict(float)) for p in months}
    paid = {p: defaultdict(float) for p in months}
    length = defaultdict(int)
    for purse, rows in months.items():
        held, price = defaultdict(deque), {}
        for r in rows:
            length[r.fy_year] += purse == "personal"
            by_fund, out = defaultdict(float), 0.0
            for action in ("Buy", "Sell", "Reinvest"):
                for t in (t for t in r.trades if t.action == action):
                    lots = held[t.fund_name, t.account]
                    price[t.fund_name] = at = t.value * 1e5 / t.units
                    if action != "Sell":
                        lots.append([t.units, at, r.month_idx])
                        out -= t.value * (action == "Reinvest")
                        continue
                    out += t.value
                    left = t.units
                    while left > 1e-6:
                        assert lots, "more sold than the account holds"
                        used = min(left, lots[0][0])
                        by_fund[t.fund_name] += used * (at - lots[0][1]) / 1e5
                        if kind[t.fund_name] == "equity":
                            assert r.month_idx - lots[0][2] >= 12
                        lots[0][0] -= used
                        left -= used
                        if lots[0][0] < 1e-7:
                            lots.popleft()
            for x in r.sales:
                assert by_fund[x.fund_name] == near(x.gain)
                gains[purse][r.fy_year][x.fund_type] += x.gain
            withdrawn = r.wd_debt + r.wd_equity + r.wd_other
            assert out == near(withdrawn)
            paid[purse][r.fy_year] += withdrawn
            if r.calendar_month == 3 and r.trades:
                # Every fund still held has a price of this month or none did
                worth = defaultdict(float)
                traded = {t.fund_name for t in r.trades}
                for (name, _), lots in held.items():
                    units = sum(x[0] for x in lots)
                    if units > 1e-3 and name in traded:
                        worth[kind[name]] += units * price[name] / 1e5
                    elif units > 1e-3:
                        worth[kind[name]] = math.nan
                for k, end in (("debt", r.corpus_debt_end),
                               ("equity", r.corpus_equity_end)):
                    assert math.isnan(worth[k]) or worth[k] == near(end)

    moved = 0.0
    for y in yearly:
        n, year = length[y.year], y.year
        i = s.personal_income
        rent = i.rental * 1.03 ** (year - 1) * n / 12
        pension, interest = i.pension * n / 12, i.taxable_interest * n / 12
        free = (i.tax_free_interest + i.other_non_taxable) * n / 12
        taxed = max(0.0, pension - .75) + .7 * rent + interest
        # The tax year of the first months is on twelve of them. What came
        # before the plan counts for the rate; the tax on it is not the plan's
        whole = max(0.0, i.pension - .75) + .7 * rent * 12 / n \
            + i.taxable_interest
        early = whole - taxed
        net = {}
        for purse, person, base in (("personal", True, whole), ("huf", False, 0.0)):
            who = "individual" if person else "huf"
            g = gains[purse][year]
            slabs = of_year(getattr(s, f"{who}_debt_chunks"), year)
            equity = of_year(getattr(s, f"{who}_equity_chunks"), year)
            paid_early = slab_tax(early, slabs, person) if person else 0.0
            unused = 0.0 if person else max(
                0.0, slabs.slabs[0].upper - base - g["debt"])
            tax = (slab_tax(base + g["debt"], slabs, person, g["equity"])
                   + max(0.0, g["equity"] - equity.exempt_limit - unused)
                   * equity.tax_rate * CESS) - paid_early
            assert getattr(y, f"tax_{purse}") == near(tax)
            net[purse] = paid[purse][year] - tax
            # In deposits: what each purse was given, from the year it came
            deposit = ((350.0 + 100.0 * (year >= 4)) if person
                       else 120.0 * (year >= 6))
            fd = slab_tax(base + deposit * s.get_fd_rate(year) * n / 12, slabs,
                          person) - paid_early
            assert (y.fd_tax_benchmark if person else y.fd_tax_huf) == near(fd)
            assert (y.tax_saved if person else y.tax_saved_huf) == near(
                max(0.0, fd - tax))
        net["personal"] += rent + pension + interest + free
        assert y.net_cash_personal == near(net["personal"])
        assert y.net_cash_huf == near(net["huf"])
        assert sum(net.values()) == pytest.approx(
            s.get_requirement(year) * n / 12, abs=PLAN_TOL)
        # The HUF pays what it was asked to, and nothing for the other purse
        assert paid["huf"][year] == near((11.0 if year > 10 else 0.0) * n / 12)
        moved += y.topup_from_huf
    assert moved == 0.0
    assert yearly[4].fd_tax_huf == 0.0 < yearly[5].fd_tax_huf


def test_navs_in_the_trades_grow_along_the_curve(done):
    s, months, _ = done
    f = {f.name: f for f in s.allocation_chunks[0].funds}["A"]
    low, high, half = f.cycle_low, f.cycle_high, f.half_cycle_months
    start = math.acos(1 - 2 * (high - f.now_cagr_3) / (high - low))
    nav, navs = f.nav, []
    for m in range(len(months["personal"])):
        x = start + math.pi * (m + .5) / half
        rate = (high - (high - low) * (1 - math.cos(x)) / 2 if x < math.pi else
                low + 5 / 6 * (high - low) * (1 - math.cos(x - math.pi)) / 2)
        nav *= (1 + rate / 100) ** (1 / 12)
        navs.append(nav)
    seen = 0
    for r in months["personal"]:
        for t in r.trades:
            if t.fund_name == "A" and t.action != "Buy":
                assert t.value * 1e5 / t.units == pytest.approx(
                    navs[r.month_idx], rel=1e-9)
                seen += 1
    assert seen > 10
