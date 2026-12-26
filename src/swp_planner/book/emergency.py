# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""emergency.py -- which units to sell for cash beyond the planned income.

Two ways, for the user to choose between:

* least tax: the units with the least gain in them, whichever fund, as the
  plan does for the monthly income. Equity past its yearly exemption, or held
  for under a year, comes last.
* keep the mix: from the funds that are furthest over their share.

The tax is what the sale adds to that on the sales made so far this tax year.
Exit loads are not known to the app: units held for under a year are pointed
out, as those are the ones that may have one.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Dict, List

from swp_planner.book import ledger
from swp_planner.book.ledger import LedgerError
from swp_planner.book.replan import LAKH, Start
from swp_planner.book.store import Order
from swp_planner.core.engine import (
    Engine,
    Holdings,
    _month_trades,
    compute_ltcg_huf,
    compute_ltcg_individual,
    compute_ltcg_other_huf,
    compute_ltcg_other_individual,
    compute_slab_tax,
    set_off,
)
from swp_planner.core.models import AppState
from swp_planner.core.transition_plan import normalise

#: Rs lakh. Nobody would place a sale of less than this
SMALLEST = 0.01


@dataclass
class Way:
    name: str
    orders: List[Order]
    gain: float                         # Rs lakh
    tax: float                          # Rs lakh, more than without this sale
    young: float                        # Rs lakh, of units held under a year
    after: Holdings                     # what is held then


def tax_on(state: AppState, purse: str, fy: int, gains: Dict[str, float]
           ) -> float:
    """Tax of a purse in a plan year in which it makes these gains."""
    entity = "huf" if purse == "huf" else "individual"
    slab = state.get_debt_tax_chunk(fy, entity)
    equity = state.get_equity_tax_chunk(fy, entity)
    other = state.get_other_tax_chunk(fy, entity)
    gains, _ = set_off({f"gain_{k}": gains.get(k, 0.0) for k in "deo"})
    income = state.other_income(purse, fy).assessable + gains["d"]
    out = compute_slab_tax(income, slab, entity) if slab else 0.0
    if purse == "huf":
        if equity and slab:
            out += compute_ltcg_huf(gains["e"], equity, income, slab)
        if other and slab:
            out += compute_ltcg_other_huf(gains["o"], other, income,
                                          slab)
        return out
    if equity:
        out += compute_ltcg_individual(gains["e"], equity)
    return out + compute_ltcg_other_individual(gains["o"], other)


def _worth_placing(sales: Dict[str, float], values: Dict[str, float]
                   ) -> Dict[str, float]:
    """The sales, with odd rupees added to the largest that has room."""
    out = {n: v for n, v in sales.items() if v >= SMALLEST}
    odd = sum(sales.values()) - sum(out.values())
    for n in sorted(out, key=out.get, reverse=True):
        if out[n] + odd <= values[n]:
            out[n] += odd
            return out
    return sales


def ways(start: Start, purse: str, amount: float, day: dt.date) -> List[Way]:
    """How to raise `amount` (Rs lakh) from a purse today."""
    held, state, fy = start.holdings, start.state, start.year
    values = {n: sum(x.units for lots in accounts.values() for x in lots)
              for n, accounts in (held.lots[purse] if held else {}).items()}
    total = sum(values.values())
    if amount <= 0:
        raise LedgerError("Enter an amount.")
    if amount > total + 1e-9:
        raise LedgerError(
            f"This purse holds ₹{total:,.2f} L, which is less than that.")
    funds = {f.name: f for f in held.funds}
    funds.update({f.name: f for c in state.allocation_chunks for f in c.funds})
    kinds = {n: funds[n].fund_type for n in values}
    before = held.gains[purse]
    engine = Engine(state)
    navs = dict.fromkeys(values, 1.0)
    room = engine._equity_room("huf" if purse == "huf" else "individual", fy,
                               {f"gain_{k}": v for k, v in before.items()})
    least = engine._least_gain_withdrawal(
        amount, held.buckets(purse), navs, kinds, room, held.month)

    mix = normalise({f.name: f.allocation
                     for f in state.get_funds_for_year(fy)})
    over = {n: max(0.0, v - mix.get(n, 0.0) * (total - amount))
            for n, v in values.items()}
    scale = amount / sum(over.values())
    keep = {n: v * scale for n, v in over.items()}

    out = []
    for name, sales in (("Least tax", least), ("Keep the mix", keep)):
        buckets = held.buckets(purse)
        gains, young = dict(before), 0.0
        for n, v in _worth_placing(sales, values).items():
            if v <= 1e-9:
                continue
            lots = sorted((x for b in buckets[n].folios.values()
                           for x in b.lots), key=lambda x: x.purchase_month)
            old = sum(x.units for x in lots
                      if held.month - x.purchase_month > 12)
            young += max(0.0, v - old)
            _, gain = buckets[n].redeem(v, 1.0)
            gains[kinds[n][0]] += gain
        trades = _month_trades(purse, buckets, funds)
        orders = [Order(day.replace(day=1), purse,
                        start.real.get(t.account, t.account), "emergency",
                        t.fund_name, ledger.paisa(Decimal(repr(t.value)) * LAKH),
                        start.codes.get(t.fund_name)) for t in trades]
        after = replace(
            held, gains={**held.gains, purse: gains},
            lots={**held.lots, purse: {
                n: lots for n, bk in buckets.items() if (lots := {
                    a: list(b.lots) for a, b in bk.folios.items() if b.lots})}})
        out.append(Way(name, [o for o in orders if o.amount > 0],
                       sum(gains.values()) - sum(before.values()),
                       tax_on(state, purse, fy, gains)
                       - tax_on(state, purse, fy, before), young, after))
    return out
