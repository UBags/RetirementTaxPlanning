# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""ledger.py -- holdings, lots and gains, worked out from what was done.

Units are sold oldest first within one account and fund, which is how fund
houses and the tax law count them. Accounts, and the two purses, are separate.

Gain = units x (NAV - the NAV paid), less exit load. Stamp duty and STT are
kept on record but not taken off the gain, as on the fund houses' statements.

Decimals throughout: these figures are compared with a statement to the paisa.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, Decimal
from typing import Dict, Iterable, List, Optional, Tuple

BUY, SELL, REVERSAL = "buy", "sell", "reversal"
#: Units became others with no money moving: a split or consolidation, or a
#: fund merged into another. Cost and dates of purchase stay, and so there is
#: no gain.
CHANGE = "change"
PAISA, UNIT = Decimal("0.01"), Decimal("0.0001")
#: On every purchase: 0.005% of what is invested
STAMP_DUTY = Decimal("0.00005")

Key = Tuple[str, str, int]              # purse, account, scheme code


class LedgerError(ValueError):
    """What was entered cannot have happened. The text is for the user."""


@dataclass(frozen=True)
class Entry:
    kind: str
    on: dt.date
    purse: str
    account: str
    code: int
    fund: str
    units: Decimal
    nav: Decimal
    stamp: Decimal = Decimal(0)
    load: Decimal = Decimal(0)
    stt: Decimal = Decimal(0)
    order_id: Optional[int] = None
    reverses: Optional[int] = None
    note: str = ""
    reinvested: bool = False            # bought with the proceeds of a sale
    emergency: bool = False             # sold for more than the planned income
    #: CHANGE: `units`, all there were, became so many of this fund
    to_code: Optional[int] = None
    to_fund: str = ""
    to_units: Optional[Decimal] = None
    id: Optional[int] = None
    #: When it was entered, which can be long after it happened
    posted: Optional[dt.datetime] = field(default=None, compare=False)

    @property
    def key(self) -> Key:
        return self.purse, self.account, self.code

    @property
    def value(self) -> Decimal:
        return paisa(self.units * self.nav)

    @property
    def cash(self) -> Decimal:
        """What left the bank for a purchase, or reached it from a sale."""
        if self.kind == CHANGE:
            return Decimal(0)
        return (self.value + self.stamp if self.kind == BUY
                else self.value - self.load - self.stt)


@dataclass(frozen=True)
class Lot:
    on: dt.date
    units: Decimal
    nav: Decimal
    entry_id: Optional[int] = None


@dataclass(frozen=True)
class Sale:
    """The part of one sale that came out of one lot."""
    key: Key
    fund: str
    bought: dt.date
    sold: dt.date
    units: Decimal
    cost: Decimal
    proceeds: Decimal                   # after exit load

    @property
    def gain(self) -> Decimal:
        return self.proceeds - self.cost


@dataclass
class Holding:
    fund: str
    lots: List[Lot] = field(default_factory=list)

    @property
    def units(self) -> Decimal:
        return sum((x.units for x in self.lots), Decimal(0))

    @property
    def cost(self) -> Decimal:
        return paisa(sum((x.units * x.nav for x in self.lots), Decimal(0)))


@dataclass
class Position:
    holdings: Dict[Key, Holding]
    sales: List[Sale]


def paisa(x) -> Decimal:
    return Decimal(x).quantize(PAISA, ROUND_HALF_UP)


def purchase(amount, nav) -> Tuple[Decimal, Decimal]:
    """(units, stamp duty) for `amount` rupees paid. Fund houses round units
    to three or four decimals, so the statement can differ in the last."""
    amount, nav = Decimal(amount), Decimal(nav)
    stamp = paisa(amount * STAMP_DUTY / (1 + STAMP_DUTY))
    return ((amount - stamp) / nav).quantize(UNIT, ROUND_HALF_UP), stamp


def in_force(entries: Iterable[Entry]) -> List[Entry]:
    """Without reversals and what they take back, in order of date. Within a
    day purchases come first, whenever they were entered: units sold are the
    oldest either way, and a purchase that is corrected later has to stay ahead
    of a sale of that day. Splits and mergers come last."""
    entries = list(entries)
    gone = {e.reverses for e in entries if e.kind == REVERSAL}
    kept = [e for e in entries if e.kind != REVERSAL and e.id not in gone]
    # Not yet stored, so without a number: the last of its kind
    return sorted(kept, key=lambda e: (e.on, (BUY, SELL, CHANGE).index(e.kind),
                                       e.id is None, e.id or 0))


def position(entries: Iterable[Entry], upto: dt.date = None) -> Position:
    """What is held, and every sale, after the entries up to a date."""
    holdings: Dict[Key, Holding] = {}
    sales: List[Sale] = []
    for e in in_force(entries):
        if upto is not None and e.on > upto:
            break
        h = holdings.setdefault(e.key, Holding(e.fund))
        h.fund = e.fund
        if e.kind == BUY:
            h.lots.append(Lot(e.on, e.units, e.nav, e.id))
            continue
        if e.kind == CHANGE:
            if abs(e.units - h.units) > max(UNIT, h.units / 10000):
                raise LedgerError(
                    f"{e.on:%d %b %Y}: {e.units:,.4f} units of {e.fund} were to "
                    f"change, but {e.account} held {h.units:,.4f} then.")
            _change(holdings, h, e)
            continue
        if e.units > h.units:
            raise LedgerError(
                f"{e.on:%d %b %Y}: {e.units:,.4f} units of {e.fund} sold from "
                f"{e.account}, which held {h.units:,.4f} then.")
        left, load_left = e.units, e.load
        while left > 0:
            lot = h.lots[0]
            units = min(left, lot.units)
            left -= units
            load = load_left if left == 0 else paisa(e.load * units / e.units)
            load_left -= load
            sales.append(Sale(e.key, e.fund, lot.on, e.on, units,
                              paisa(units * lot.nav),
                              paisa(units * e.nav) - load))
            if units == lot.units:
                h.lots.pop(0)
            else:
                h.lots[0] = replace(lot, units=lot.units - units)
    return Position({k: h for k, h in holdings.items() if h.lots}, sales)


def _change(holdings: Dict[Key, Holding], h: Holding, e: Entry) -> None:
    lots, h.lots = h.lots, []
    to = holdings.setdefault((e.purse, e.account, e.to_code),
                             Holding(e.to_fund))
    to.fund, left = e.to_fund, e.to_units
    held = sum((x.units for x in lots), Decimal(0))
    for i, x in enumerate(lots):
        # What rounding leaves goes to the last
        units = left if i == len(lots) - 1 else (
            e.to_units * x.units / held).quantize(UNIT)
        left -= units
        if units > 0:
            to.lots.append(replace(x, units=units, nav=x.units * x.nav / units))
    to.lots.sort(key=lambda x: x.on)


def tax_year(on: dt.date) -> int:
    """The calendar year in which the tax year of this date begins."""
    return on.year - (on.month < 4)


def gains_by_year(sales: Iterable[Sale]) -> Dict[Tuple[int, str], Decimal]:
    """{(tax year, purse): gain}"""
    out: Dict[Tuple[int, str], Decimal] = {}
    for s in sales:
        k = tax_year(s.sold), s.key[0]
        out[k] = out.get(k, Decimal(0)) + s.gain
    return out
