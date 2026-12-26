# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""receipts.py -- income that nobody planned for, such as a consulting fee.

It comes on top of the plan's other income, or of what was entered for the tax
year. Each receipt is taxed in the tax year in which it came. What is not
invested is lived on, month by month from the month it came, so that much less
is redeemed; it can run into the next tax year.

The cash is counted before tax deducted at source, as the tax it is set
against is counted in full.
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, Iterable, List, Optional, Tuple

from swp_planner.book import ledger
from swp_planner.book.ledger import LedgerError
from swp_planner.core.models import AppState, YearIncome

LAKH = 100000
PROFESSION, BUSINESS, OTHER, UNTAXED = (
    "profession", "business", "other", "untaxed")
KINDS = {PROFESSION: "Consulting or professional fee",
         BUSINESS: "Other business income",
         OTHER: "Other, taxable",
         UNTAXED: "Other, not taxable"}
#: s.58 of the Income-tax Act 2025 (44ADA before): half of the fees is taken
#: for profit. Up to this much in a year, or 75 lakh if almost none is in cash
PRESUMED = Decimal("0.5")
PRESUMED_UP_TO = 50 * LAKH


@dataclass(frozen=True)
class Receipt:
    """Rupees."""
    on: dt.date
    purse: str
    kind: str
    amount: Decimal                     # before tax deducted at source
    expenses: Decimal = Decimal(0)      # spent to earn it
    presumed: bool = False              # taxed on half, whatever was spent
    tds: Decimal = Decimal(0)
    invest: Decimal = Decimal(0)        # goes into funds, not into living
    months: int = 1                     # over which the rest is lived on
    note: str = ""
    reverses: Optional[int] = None
    id: Optional[int] = None
    posted: Optional[dt.datetime] = field(default=None, compare=False)

    @property
    def taxed(self) -> Decimal:
        if self.kind == UNTAXED:
            return Decimal(0)
        if self.presumed:
            return self.amount * PRESUMED
        return self.amount - self.expenses

    @property
    def living(self) -> Decimal:
        return self.amount - self.expenses - self.invest


def check(r: Receipt) -> None:
    """LedgerError if it cannot be right."""
    if r.amount <= 0:
        raise LedgerError("Enter the amount received.")
    if min(r.expenses, r.tds, r.invest) < 0 or r.months < 1:
        raise LedgerError("Amounts cannot be less than 0.")
    if r.expenses + r.tds + r.invest > r.amount:
        raise LedgerError("Expenses, TDS and what is invested come to more than "
                          "the amount received.")
    if r.presumed and (r.kind != PROFESSION or r.purse != "personal"):
        raise LedgerError("Only an individual's professional fees can be taxed "
                          "on half.")


def in_force(rows: Iterable[Receipt]) -> List[Receipt]:
    rows = list(rows)
    gone = {r.reverses for r in rows if r.reverses}
    return sorted((r for r in rows if not r.reverses and r.id not in gone),
                  key=lambda r: (r.on, r.id or 0))


def of_year(rows: Iterable[Receipt], purse: str, year: int) -> List[Receipt]:
    """Those taxed in the tax year that begins in `year`."""
    return [r for r in rows if r.purse == purse
            and ledger.tax_year(r.on) == year]


def by_plan_year(state: AppState, rows: Iterable[Receipt]
                 ) -> Dict[Tuple[str, int], YearIncome]:
    """{(purse, plan year): what to add to other income}, Rs lakh"""
    began = ledger.tax_year(state.investment_date) - 1
    out: Dict[Tuple[str, int], List[float]] = {}

    def add(r, year, what, amount):
        if year - began >= 1:
            out.setdefault((r.purse, year - began), [0.0, 0.0, 0.0])[
                what] += float(amount) / LAKH
    for r in rows:
        add(r, ledger.tax_year(r.on), 2, r.taxed)
        for i in range(r.months):
            y, m = divmod(r.on.year * 12 + r.on.month - 1 + i, 12)
            if (y, m + 1) < (state.investment_date.year,
                             state.investment_date.month):
                continue                # lived on before the plan began
            add(r, ledger.tax_year(dt.date(y, m + 1, 1)),
                1 if r.kind == UNTAXED else 0, r.living / r.months)
    return {k: YearIncome(*v) for k, v in out.items()}


def months_to_live_on(state: AppState, amount: float, day: dt.date) -> int:
    """Over how many months `amount` (Rs lakh) takes the place of what would be
    redeemed. `state` has the earlier receipts in it."""
    from swp_planner.core.pro_rated_utils import months_in_fy
    fy = max(1, ledger.tax_year(day) - ledger.tax_year(state.investment_date) + 1)
    if fy > state.horizon:
        return 1
    got = [state.other_income(p, fy) for p in ("personal", "huf")]
    need = state.get_requirement(fy) / 12 - sum(
        g.taxable + g.non_taxable for g in got
        ) / months_in_fy(state.investment_date, fy)
    if need <= 0:
        return 12                       # nothing is redeemed as it is
    return max(1, min(120, math.ceil(amount / need - 1e-6)))
