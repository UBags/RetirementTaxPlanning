# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.

"""
Calculation engine for SWP Financial Planner — v7.

NOTE ON THE v6/v7 ENTRIES BELOW: they describe _rebalance_portfolio and its
HIFO "Tax Alpha" lot selection. Both are gone -- see
archive/rebalance_portfolio.py. They had been dead since bfbf226 removed
their caller. The engine now holds no HIFO anywhere: redemption is FIFO
within a folio, and FolioSet chooses between folios, which is the only
lot-selection lever that exists in practice.

New in v7:
  - Bug #1 fixed: Rebalancing tax is now self-funded by the portfolio.
    It is deducted from the portfolio's own cash_raised before buys execute.
    The user's net_cash_personal (SWP income) is never reduced by rebalancing.
  - _rebalance_portfolio upgraded with:
      * HIFO (lowest-gain-first) lot selection for rebalancing sells, reducing
        CGT by 30-50% compared to FIFO in mature portfolios.
      * No-trade threshold (drift_tolerance=3%): rebalancing is skipped when
        total portfolio drift is below the threshold (Garleanu & Pedersen).
      * Smart buy-side / SWP-assisted rebalancing: swp_cash_needed raises
        cash from over-weighted funds first, letting withdrawals do
        rebalancing work before any explicit rebalancing trades.

New in v6:
  - GlidePath support: Engine accepts an optional GlidePath object and
    executes annual micro-rebalancing when weights drift across chunk
    boundaries (Mode B — chunked_sticky).
  - _rebalance_portfolio: FIFO-aware rebalancing step that sells over-
    weighted funds, buys under-weighted funds, records RebalanceCost.
  - YearSummary gains rebalance_tax_paid (already existed) and now also
    tracks exit_loads_paid separately.
  - Mode A (singular / flat GlidePath): zero-rebalancing, unchanged logic.

New in v5:
  - Per-category growth rates: debt, equity, and other funds now grow at
    their own allocation-weighted CAGR instead of a single blended rate.
    Per-fund FIFO buckets grow at each fund's individual CAGR.
  - Fixed: only year-1 funds get initial corpus; later-chunk funds start
    with empty buckets (populated at rebalance boundaries).
  - Three tax categories: debt (slab), equity (12.5% + exemption),
    other (12.5% flat, no exemption) for Gold/International ETFs.
  - Per-fund FIFO: each FundEntry has its own FIFOBucket + NAV tracker.
  - MonthlyRow gains fund_withdrawals: List[FundWithdrawalDetail].
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from math import fsum
from typing import Dict, List, Optional, Tuple

from swp_planner.config.configuration import config
from swp_planner.core.inflow_allocator import Limits, allocate_inflow
from swp_planner.core.models import (
    MAX_ACCOUNTS,
    AppState,
    EquityTaxChunk,
    FundEntry,
    GlidePath,
    RebalanceCost,
    TaxChunk,
    _first_available,
)
from swp_planner.core.pro_rated_utils import months_in_fy, plan_months
from swp_planner.core.transition_plan import (
    TransitionPlan,
    distance_to_target,
    glide,
    normalise,
    rebalance_moves,
)

CESS = config.cess_rate


# ─── Tax helpers ──────────────────────────────────────────────────────────────

def _nil_slab_upper(chunk: TaxChunk) -> float:
    if chunk is None:
        return 0.0
    for slab in chunk.slabs:
        if slab.rate == 0.0:
            return slab.upper
    return 0.0


def compute_slab_tax(income: float, chunk: TaxChunk, entity: str) -> float:
    if income <= 0 or chunk is None:
        return 0.0
    tax = 0.0
    for slab in chunk.slabs:
        if income <= slab.lower:
            break
        taxable_in_slab = max(0.0, min(income, slab.upper) - slab.lower)
        tax += taxable_in_slab * slab.rate
    if entity == "individual":
        if income <= chunk.exempt_limit:
            return 0.0
        excess = income - chunk.exempt_limit
        tax = min(tax, excess)
    return tax * (1 + CESS)


def free_gain_capacity(chunk: TaxChunk, entity: str,
                       assessable_other: float,
                       gain_realised: float = 0.0) -> float:
    """Slab-taxed gain still realisable this FY at ZERO tax.

    The per-entity headroom the whole tax-minimisation design is built on:
    personal `H_p = exempt_limit - assessable_other_income - gain_already`,
    HUF `H_h = nil_band - gain_already`. Debt gains are taxed at slab and are
    added to assessable other income (see the `total_slab_income` assembly in
    `run()`), so this is the quantity a withdrawal or a harvest is measured
    against.

    Pinned to `compute_slab_tax` from both sides by
    `test_free_gain_capacity.py`: realising exactly this much does not INCREASE
    tax, realising a rupee more does. Note the wording -- it is not a promise of
    zero tax. Where assessable other income already exceeds the band, capacity
    is zero and tax is already being paid; the guarantee is about the margin,
    not the level.

    The individual limit is the s.87A rebate threshold. **The HUF gets no
    rebate**, so its free band is the 0% slab and nothing more -- which is why
    HUF income above the nil band pays 5% immediately while the personal purse
    pays nothing up to 12L. That asymmetry decides where a shortfall is sent.

    Headroom is a FLOW: it arrives each year and expires unused at year end.
    Cost basis is a STOCK. Harvesting is the only conversion between them.

    No caller yet. Landed dead, with tests, ahead of the harvest and ration
    work that needs it -- the same sequence Phase 4b-i used.
    """
    if chunk is None:
        return 0.0
    limit = (chunk.exempt_limit if entity == "individual"
             else _nil_slab_upper(chunk))
    return max(0.0, limit - assessable_other - gain_realised)


def compute_ltcg_individual(gains: float, eq_chunk: EquityTaxChunk) -> float:
    if gains <= 0 or eq_chunk is None:
        return 0.0
    taxable = max(0.0, gains - eq_chunk.exempt_limit)
    return taxable * eq_chunk.tax_rate * (1 + CESS)


def compute_ltcg_other_individual(gains: float, oc) -> float:
    """Tax on 'other' fund LTCG (Gold ETF, International ETF, etc.)
    12.5% flat — NO exemption, NO indexation."""
    if oc is None or gains <= 0:
        return 0.0
    return gains * oc.tax_rate * (1 + CESS)


def compute_ltcg_huf(equity_gains: float, eq_chunk: EquityTaxChunk,
                     debt_income: float, debt_chunk: TaxChunk) -> float:
    if equity_gains <= 0 or eq_chunk is None or debt_chunk is None:
        return 0.0
    nil_upper = _nil_slab_upper(debt_chunk)
    unused_basic = max(0.0, nil_upper - debt_income)
    taxable = max(0.0, equity_gains - eq_chunk.exempt_limit - unused_basic)
    return taxable * eq_chunk.tax_rate * (1 + CESS)


def compute_ltcg_other_huf(other_gains: float, oc,
                           debt_income: float, debt_chunk: TaxChunk) -> float:
    """HUF 'other' fund LTCG: 12.5% flat, no exemption.
    Can still absorb unused basic exemption from debt slab."""
    if oc is None or other_gains <= 0 or debt_chunk is None:
        return 0.0
    nil_upper = _nil_slab_upper(debt_chunk)
    unused_basic = max(0.0, nil_upper - debt_income)
    taxable = max(0.0, other_gains - unused_basic)
    return taxable * oc.tax_rate * (1 + CESS)


def set_off(acc: dict) -> Tuple[Dict[str, float], Dict[str, float]]:
    """(taxable gains, losses left over as negative figures) of a year's
    gain_d, gain_e and gain_o, any of which can be a loss.

    Debt gains are short-term whatever the time held, and a short-term loss
    can be set off against any gain; the others are long-term, and their losses
    only against each other. What is left goes on to the next year. A loss is
    set off where there is no exemption first.
    """
    g = {k: acc["gain_" + k] for k in "deo"}
    if min(g.values()) >= 0.0:
        return g, dict.fromkeys(g, 0.0)
    for loss, against in (("e", "o"), ("o", "e"), ("d", "oe")):
        for k in against:
            if g[loss] < 0.0 < g[k]:
                used = min(-g[loss], g[k])
                g[loss] += used
                g[k] -= used
    return ({k: max(0.0, v) for k, v in g.items()},
            {k: min(0.0, v) for k, v in g.items()})


def gain_so_far(acc: dict) -> Dict[str, float]:
    """The gains that count towards this year's tax-free limits. Negative
    where losses are left, as those make room for more."""
    taxable, left = set_off(acc)
    return {"d": taxable["d"] + left["d"],
            "e": taxable["e"] + left["e"] + left["o"] + left["d"],
            "o": taxable["o"]}


# ─── FIFO lot tracker ─────────────────────────────────────────────────────────

@dataclass
class Lot:
    units: float
    purchase_nav: float
    purchase_month: int


@dataclass
class Holdings:
    """What is held in some month of the plan, for an Engine to go on from.

    Months, years and periods stay those of the plan: the months before are
    not projected again, as what happened in them is known. Rs lakh throughout.
    A lot's `units` are at a NAV of 1 today, so its `purchase_nav` is what was
    paid as a share of today's NAV.
    """
    month: int                          # of the plan, counted from 0
    #: purse -> fund -> account (F1, F2, ...) -> lots, oldest first
    lots: Dict[str, Dict[str, Dict[str, List["Lot"]]]]
    #: Held, but no longer in the mix of any period
    funds: list = field(default_factory=list)
    #: purse -> gains so far this financial year, by kind of fund: d, e, o
    gains: Dict[str, Dict[str, float]] = field(default_factory=dict)
    #: purse -> taken out so far this financial year, and this month
    drawn: Dict[str, float] = field(default_factory=dict)
    drawn_now: Dict[str, float] = field(default_factory=dict)
    #: purse -> new money already invested this month
    bought_now: Dict[str, float] = field(default_factory=dict)
    #: The plan month in which the funds' figures were worked out: returns
    #: ahead are counted from there
    metrics_month: int = 0

    def buckets(self, purse: str, accounts: int = 1) -> Dict[str, "FolioSet"]:
        """What a purse holds, for selling from: copies of the lots."""
        out = {}
        for name, held in self.lots.get(purse, {}).items():
            if not held:
                continue                # sold out: as if never held
            bk = out[name] = new_folio_set(accounts)
            bk.order = sorted(held, key=lambda a: int(a[1:]))
            bk.folios = {a: FIFOBucket() for a in bk.order}
            for a, lots in held.items():
                bk.folios[a].lots = [replace(x) for x in lots]
        return out


#: Rs lakh. Less than a paisa: a leftover of rounding. Anything more is money
#: that somebody is waiting for. The cut-off used to be a thousand rupees, and
#: what the personal funds then left unpaid was taken from the HUF.
DUST = 1e-8


def _by_type(buckets, navs, types: Dict[str, str]) -> Tuple[float, float, float]:
    """(debt, equity, other) value held."""
    out = dict(debt=0.0, equity=0.0, other=0.0)
    for n, b in buckets.items():
        if n in navs:
            out[types.get(n, "debt")] += b.current_value(navs[n])
    return out["debt"], out["equity"], out["other"]


class FIFOBucket:
    def __init__(self):
        self.lots: List[Lot] = []

    @property
    def total_units(self) -> float:
        return fsum(l.units for l in self.lots)

    def current_value(self, nav: float) -> float:
        return self.total_units * nav

    def invest(self, amount: float, nav: float, month: int):
        if amount > 0 and nav > 0:
            self.lots.append(Lot(amount / nav, nav, month))

    def redeem(self, amount: float, nav: float) -> Tuple[float, float]:
        if amount <= 0 or nav <= 0 or self.total_units == 0:
            return 0.0, 0.0
        units_needed = min(amount / nav, self.total_units)
        remaining = units_needed
        principal = gain = 0.0
        new_lots = []
        for lot in self.lots:
            if remaining <= 1e-12:
                new_lots.append(lot)
                continue
            take = min(lot.units, remaining)
            principal += take * lot.purchase_nav
            gain      += take * (nav - lot.purchase_nav)
            remaining -= take
            leftover = lot.units - take
            if leftover > 1e-12:
                new_lots.append(Lot(leftover, lot.purchase_nav, lot.purchase_month))
        self.lots = new_lots
        return principal, gain
        return principal, gain


#: Folio a fund's holdings sit in when nothing has been split yet. Phase 4a
#: creates this one and only this one, which is what makes the change inert.
DEFAULT_FOLIO = "F1"

# What a FundTrade can be
BUY, SELL, REINVEST = "Buy", "Sell", "Reinvest"


class FolioSet:
    """One fund's holdings, divided across cohort folios.

    Indian practice computes capital gains FIFO **per folio**, not across a
    PAN (CBDT Circular 704). That makes the folio the only lot-selection lever
    there is, and the reason for this class: HANDOVER §4.5 measured
    single-folio harvesting at 16.47L against 6.55L for not harvesting at all,
    while three vintage folios reached zero. Rebuying into one folio appends
    the fresh basis to the back of the queue, where withdrawals never reach it.

    It presents the FIFOBucket surface -- lots, total_units, current_value,
    invest, redeem -- so the eighty-odd existing call sites are untouched.
    **With a single folio every operation delegates to that one bucket**, so
    behaviour is identical by construction and no snapshot can move. That is
    the whole safety argument for Phase 4a: prove the representation before it
    is allowed to change anything.

    `lots` returns the underlying list BY REFERENCE while there is one folio,
    so the sites that read it and the one that still rebinds it -- the equity
    LTCG harvest -- keep working unchanged. Once a second folio exists that is
    no longer meaningful, and the setter raises rather than silently corrupting
    a queue, which is why the harvest routes through harvest_to_budget above
    the gate. The two rebalance sells that used to rebind it went to
    archive/rebalance_portfolio.py; they had been dead since bfbf226.
    """

    __slots__ = ("folios", "order", "threshold", "max_cohorts",
                 "_sold", "_sold_gain", "_bought", "_trades")

    def __init__(self, folio_id: str = DEFAULT_FOLIO,
                 threshold: float = 0.0, max_cohorts: int = 5):
        self.folios: Dict[str, FIFOBucket] = {folio_id: FIFOBucket()}
        self.order: List[str] = [folio_id]
        #: Front-lot gain fraction past which fresh money starts a new cohort.
        #: 0.0 disables splitting -- see new_folio_set().
        self.threshold: float = threshold
        self.max_cohorts: int = max_cohorts
        self._sold = self._sold_gain = self._bought = 0.0
        #: (action, folio) -> [value, units], since the tables last asked
        self._trades: Dict[Tuple[str, str], list] = {}

    # ── what has been sold and bought, for the tables ────────────────────
    def _note_trade(self, action: str, folio: str, value: float,
                    nav: float) -> None:
        """Units are noted now because a month can hold two prices: purchases
        at the start of the plan come before that month's growth."""
        if value > 0:
            t = self._trades.setdefault((action, folio), [0.0, 0.0])
            t[0] += value
            t[1] += value / nav

    def units_traded(self, action: str) -> float:
        return fsum(u for (a, _), (_, u) in self._trades.items() if a == action)

    def take_trades(self) -> Dict[Tuple[str, str], list]:
        out, self._trades = self._trades, {}
        return out

    def _note_sale(self, value: float, gain: float) -> None:
        self._sold += value
        self._sold_gain += gain

    def take_sales(self) -> Tuple[float, float]:
        """(value, gain) sold since the last call, for whatever reason."""
        out = self._sold, self._sold_gain
        self._sold = self._sold_gain = 0.0
        return out

    def _note_reset(self, value: float, gain: float, nav: float,
                    folio: Optional[str] = None) -> None:
        """Units sold and bought straight back, in the same folio."""
        self._note_sale(value, gain)
        for action in (SELL, REINVEST):
            self._note_trade(action, folio or self.order[-1], value, nav)
        self._bought += value

    def take_reinvested(self) -> float:
        """What was bought with the proceeds of sales since the last call."""
        out, self._bought = self._bought, 0.0
        return out

    # ── the FIFOBucket surface ───────────────────────────────────────────
    @property
    def lots(self) -> List[Lot]:
        if len(self.order) == 1:
            return self.folios[self.order[0]].lots      # by reference
        return [lot for fid in self.order for lot in self.folios[fid].lots]

    @lots.setter
    def lots(self, value: List[Lot]) -> None:
        if len(self.order) != 1:
            raise NotImplementedError(
                "Assigning .lots across multiple folios would flatten them "
                "into one queue and destroy the vintage separation that is "
                "the entire point. Select a folio explicitly (Phase 4b)."
            )
        self.folios[self.order[0]].lots = value

    @property
    def total_units(self) -> float:
        return fsum(b.total_units for b in self.folios.values())

    def current_value(self, nav: float) -> float:
        return self.total_units * nav

    def invest(self, amount: float, nav: float, month: int,
               folio: Optional[str] = None, new_money: bool = False) -> None:
        """`new_money` is the starting corpus or a windfall. Everything else
        comes from a sale, and is reported as reinvested.

        Money goes to the newest folio, opening one if it has staled.

        The cohort check lives here so that the forty-odd invest call sites
        stay untouched: a FolioSet manages its own vintages. At threshold 0.0
        ensure_cohort is a strict no-op, so exactly one folio exists and this
        is bit-identical to Phase 4a.
        """
        if folio is None:
            self.ensure_cohort(nav, self.threshold, self.max_cohorts)
        folio = folio or self.order[-1]
        self.folios[folio].invest(amount, nav, month)
        self._note_trade(BUY if new_money else REINVEST, folio, amount, nav)
        if not new_money:
            self._bought += amount

    def redeem(self, amount: float, nav: float,
               folio: Optional[str] = None) -> Tuple[float, float]:
        """(principal, gain) of selling `amount`; see _redeem for the order."""
        principal, gain = self._redeem(amount, nav, folio)
        self._note_sale(principal + gain, gain)
        return principal, gain

    def _redeem(self, amount: float, nav: float,
                folio: Optional[str] = None) -> Tuple[float, float]:
        """Redeem, FIFO within the chosen folio.

        Unnamed redemptions are CASH draws, so they take the cheapest folio --
        lowest front-lot gain fraction, minimising taxable gain per rupee
        raised. Harvesting wants the opposite and must say so explicitly.

        With one folio this is exactly FIFOBucket.redeem.
        """
        if folio is not None or len(self.order) == 1:
            folio = folio or self.order[0]
            p, g = self.folios[folio].redeem(amount, nav)
            self._note_trade(SELL, folio, p + g, nav)
            return p, g

        # Cheapest first, SPILLING onward until the amount is met. A single
        # folio may not hold enough, and stopping there would silently
        # under-deliver -- caught in testing as 240.5 units remaining against
        # 228.3 for plain FIFO over the same drawdown.
        remaining, principal, gain = amount, 0.0, 0.0
        for _ in range(len(self.order)):
            if remaining <= 1e-12:
                break
            fid = self.pick_for_cash(nav)
            bucket = self.folios[fid]
            before = bucket.total_units
            if before <= 1e-12:
                break
            p, g = bucket.redeem(remaining, nav)
            if bucket.total_units >= before - 1e-15:
                break                      # no progress; do not spin
            self._note_trade(SELL, fid, p + g, nav)
            principal += p
            gain += g
            remaining -= (p + g)           # p + g == units sold * nav
        return principal, gain
    # ── folio-aware, for Phase 4b onward ─────────────────────────────────
    def open_folio(self, folio_id: str) -> str:
        if folio_id not in self.folios:
            self.folios[folio_id] = FIFOBucket()
            self.order.append(folio_id)
        return folio_id

    def gain_fraction(self, folio_id: str, nav: float) -> float:
        """Gain fraction of the lot FIFO would sell next from `folio_id`."""
        for lot in self.folios[folio_id].lots:
            if lot.units > 1e-12:
                return (nav - lot.purchase_nav) / nav if nav > 0 else 0.0
        return float("inf")

    def value_by_folio(self, nav: float) -> Dict[str, float]:
        return {fid: self.folios[fid].current_value(nav) for fid in self.order}

    # ── folio selection: the two orderings, deliberately opposite ────────
    #
    # Within a folio FIFO is forced, so the only lever is WHICH folio. The two
    # rules point opposite ways, and that opposition is the whole reason the
    # split earns its keep — a single "pick the cheapest" scan implements half
    # of it and gets the wrong half. HANDOVER §4.5.

    def pick_for_cash(self, nav: float) -> str:
        """Folio to raise cash from: LOWEST front-lot gain fraction.

        Minimises taxable gain per rupee raised. Used for withdrawals and for
        forced rebalancing sells, where the sale is not optional and the only
        aim is to realise as little gain as possible.
        """
        live = [f for f in self.order if self.folios[f].total_units > 1e-12]
        if not live:
            return self.order[0]
        return min(live, key=lambda f: self.gain_fraction(f, nav))

    def pick_for_harvest(self, nav: float) -> str:
        """Folio to harvest from: HIGHEST front-lot gain fraction.

        Maximises gain realised per rupee of capital churned, and retires the
        units that would cost most later. Used when deliberately realising gain
        to fill tax-free headroom.
        """
        live = [f for f in self.order if self.folios[f].total_units > 1e-12]
        if not live:
            return self.order[0]
        return max(live, key=lambda f: self.gain_fraction(f, nav))

    def ensure_cohort(self, nav: float, threshold: float,
                      max_cohorts: int) -> str:
        """Open a new cohort if the newest has staled past `threshold`.

        The rule measured in HANDOVER §4.5: a folio earns its place while its
        basis is still fresh. Once its front-lot gain fraction passes
        `threshold`, fresh money should start a new one rather than being
        appended behind stale stock.

        `threshold` is the dial for how many folios you end up running, not for
        the tax outcome — 0.50 settles on three, 0.10 on five, and every value
        tested reached the same answer. Three is the default because AMC
        consolidation rights and GAAR both argue for few, deliberate folios.

        At `threshold <= 0` this is a no-op and exactly one folio ever exists,
        which is what makes the gated-off state bit-identical to Phase 4a.
        """
        if threshold <= 0.0:
            return self.order[-1]
        newest = self.order[-1]
        if self.folios[newest].total_units <= 1e-12:
            return newest                      # nothing in it yet
        if self.gain_fraction(newest, nav) <= threshold:
            return newest
        # One that has been sold out is as good as a new one
        empty = next((f for f in self.order
                      if self.folios[f].total_units <= 1e-12), None)
        if empty is None and len(self.order) < max_cohorts:
            return self.open_folio(f"F{len(self.order) + 1}")
        if empty is not None:
            self.order.remove(empty)
            self.order.append(empty)           # the newest is always last
        return self.order[-1]

    def sell_ordered(self, amount: float, nav: float, month: int,
                     stcg_months: int, exit_load: float,
                     prefer: str = "cash"):
        """Sell `amount` of value across folios, FIFO within each.

        Replaces the sort-lots / rebuild / reassign pattern that the `.lots`
        setter now refuses once a second folio exists — that pattern flattens
        every vintage into one queue, which destroys exactly what the split is
        for.

        prefer='cash'    -> cheapest folio first  (minimise realised gain)
        prefer='harvest' -> dearest folio first   (maximise gain per rupee)

        Returns (stcg, ltcg, exit_loads, gross_sold). Exit load applies to
        anything held less than `stcg_months`, matching FIFOBucket semantics.
        """
        pick = self.pick_for_harvest if prefer == "harvest" else self.pick_for_cash
        remaining = amount
        stcg = ltcg = loads = sold = 0.0

        for _ in range(len(self.order)):
            if remaining <= 1e-12:
                break
            fid = pick(nav)
            bucket = self.folios[fid]
            if bucket.total_units <= 1e-12:
                break
            kept = []
            for lot in bucket.lots:            # FIFO within the folio
                if remaining <= 1e-12:
                    kept.append(lot)
                    continue
                lot_val = lot.units * nav
                take_val = min(lot_val, remaining)
                take_units = take_val / nav
                gain = take_units * (nav - lot.purchase_nav)
                if not long_term(month, lot, stcg_months):
                    stcg += max(0.0, gain)
                    loads += take_val * exit_load
                else:
                    ltcg += max(0.0, gain)
                remaining -= take_val
                sold += take_val
                leftover = lot.units - take_units
                if leftover > 1e-12:
                    kept.append(Lot(leftover, lot.purchase_nav,
                                    lot.purchase_month))
            bucket.lots = kept
        return stcg, ltcg, loads, sold

    def sell_to_tax_budget(self, amount: float, nav: float, month: int,
                           stcg_months: int, exit_load: float,
                           budget: float, tax_of_gain,
                           prefer: str = "cash"):
        """sell_ordered's budget-capped twin: stop when tax reaches `budget`.

        The rebalance sell this serves stops MID-LOT -- where a full slice
        would carry the running tax past the budget, it takes the fraction
        that exactly exhausts it and defers the rest to a later year.
        sell_ordered knows nothing about a budget, so that site needs its own
        method rather than another `prefer` value.

        `tax_of_gain(gain) -> tax` is supplied by the caller. The rate depends
        on fund type and on the user's slabs, which are the engine's business;
        passing a callback keeps this class a corpus representation with no
        tax policy inside it.

        Returns (stcg, ltcg, exit_loads, net_cash, tax_charged). net_cash is
        net of exit load, matching the caller's accumulator.
        """
        pick = self.pick_for_harvest if prefer == "harvest" else self.pick_for_cash
        remaining = amount
        spent = stcg = ltcg = loads = net = 0.0

        for _ in range(len(self.order)):
            if remaining <= 1e-6 or budget - spent <= 1e-4:
                break
            fid = pick(nav)
            bucket = self.folios[fid]
            if bucket.total_units <= 1e-12:
                break
            kept = []
            for lot in bucket.lots:            # FIFO within the folio
                budget_left = budget - spent
                if remaining <= 1e-6 or budget_left <= 1e-4:
                    kept.append(lot)
                    continue
                take_val = min(lot.units * nav, remaining)
                take_units = take_val / nav
                gain = take_units * (nav - lot.purchase_nav)
                slice_tax = tax_of_gain(gain)
                if slice_tax > budget_left:
                    fraction = budget_left / slice_tax if slice_tax > 0 else 1.0
                    take_val *= fraction
                    take_units *= fraction
                    gain *= fraction
                    slice_tax = budget_left
                if not long_term(month, lot, stcg_months):
                    stcg += max(0.0, gain)
                    loads += take_val * exit_load
                    net += take_val - take_val * exit_load
                else:
                    ltcg += max(0.0, gain)
                    net += take_val
                spent += slice_tax
                remaining -= take_val
                leftover = lot.units - take_units
                if leftover > 1e-12:
                    kept.append(Lot(leftover, lot.purchase_nav,
                                    lot.purchase_month))
            bucket.lots = kept
        return stcg, ltcg, loads, net, spent

    def harvest_to_budget(self, budget: float, nav: float, month: int,
                          stcg_months: int, prefer: str = "harvest") -> float:
        """Step up basis in place, up to `budget` of realised gain.

        NOTHING IS SOLD. Units are conserved exactly: a harvested lot is
        replaced by one of the same size at today's NAV. That is why this
        cannot route through sell_ordered, which sells an AMOUNT of value.

        The folio ordering is the OPPOSITE of a cash draw. HANDOVER 4.5: a
        harvest wants the folio whose front lot has the HIGHEST gain fraction,
        to realise the most gain per rupee churned and retire the units that
        would cost most later. prefer='cash' implements the wrong half.

        This is also the site that makes folios pay at all. Single-folio
        harvesting measured WORSE than not harvesting (16.47 against 6.55),
        because rebuying appends fresh basis to the BACK of the FIFO queue
        while the front stays original-basis stock -- the gain fraction on
        withdrawals came back identical in every year, with and without.

        Folios are ordered ONCE, up front. A harvest moves no value between
        folios, so unlike sell_ordered there is nothing to re-pick for, and
        re-picking would risk looping: a just-harvested folio still fronts a
        high-gain lot whenever that lot was skipped for holding period.

        Returns the gain harvested.
        """
        live = [f for f in self.order if self.folios[f].total_units > 1e-12]
        live.sort(key=lambda f: self.gain_fraction(f, nav),
                  reverse=(prefer != "cash"))

        harvested = 0.0
        for fid in live:
            if budget - harvested < 0.001:
                break
            bucket = self.folios[fid]
            new_lots = []
            for lot in bucket.lots:
                remaining = budget - harvested
                if remaining < 0.001:
                    new_lots.append(lot)
                    continue
                if not long_term(month, lot, stcg_months):
                    new_lots.append(lot)
                    continue
                unrealised = lot.units * (nav - lot.purchase_nav)
                if unrealised <= 0.001:
                    new_lots.append(lot)
                    continue
                if unrealised <= remaining:
                    harvested += unrealised
                    self._note_reset(lot.units * nav, unrealised, nav, fid)
                    new_lots.append(Lot(lot.units, nav, month))
                else:
                    fraction = remaining / unrealised
                    harvest_units = lot.units * fraction
                    keep_units = lot.units - harvest_units
                    harvested += remaining
                    self._note_reset(harvest_units * nav, remaining, nav, fid)
                    new_lots.append(Lot(harvest_units, nav, month))
                    if keep_units > 1e-12:
                        new_lots.append(Lot(keep_units, lot.purchase_nav,
                                            lot.purchase_month))
            bucket.lots = new_lots
        return harvested

def account_name(purse: str, folio: str) -> str:
    """The name the user knows a folio by: `folio_names`, in that order. The
    HUF has a PAN of its own, so its accounts are not the individual's."""
    names = [n.strip() for n in str(config.get("folio_names", "")).split(",")
             if n.strip()]
    i = int(folio[1:])
    name = names[i - 1] if i <= len(names) else f"Account {i}"
    return f"HUF {name}" if purse == "huf" else name


#: Front-lot gain fraction past which new money goes to another account,
#: unless `folio_cohort_threshold` says otherwise.
STALE = 0.10


def new_folio_set(accounts: int = 1) -> "FolioSet":
    """A fund's holdings, over up to `accounts` accounts (My Plan → Accounts
    per Fund). With one, no second account can ever open."""
    if accounts <= 1:
        return FolioSet(threshold=0.0, max_cohorts=1)
    threshold = float(config.get("folio_cohort_threshold", STALE))
    return FolioSet(threshold=threshold if threshold > 0 else STALE,
                    max_cohorts=accounts)


def yearly_harvest() -> bool:
    """Whether each purse sells and rebuys every March: `yearly_harvest`.

    Off by default, and then nothing here changes a plan.
    """
    return (not _HARVEST_OFF.get()
            and str(config.get("yearly_harvest", False)).strip().lower()
            in ("true", "yes", "on", "1"))


# Per thread, so a plan being settled in one does not switch it off in another.
_HARVEST_OFF: ContextVar[bool] = ContextVar("harvest_off", default=False)


@contextmanager
def harvest_off():
    """Run the engine without the yearly harvest, whatever the config says."""
    token = _HARVEST_OFF.set(True)
    try:
        yield
    finally:
        _HARVEST_OFF.reset(token)


def long_term(month: int, lot: "Lot", months: int) -> bool:
    """Whether a lot sold in `month` was held for MORE than `months`, as the
    law wants it. Bought and sold in the same month of the year it may have
    been held for exactly that long, or a day less, so that is not enough."""
    return month - lot.purchase_month > months


def _sell_ripe(bk: "FolioSet", nav: float, month: int, min_months: int,
               gain: float, value: float) -> Tuple[float, float]:
    """Sell from one fund until `gain` is realised or `value` is sold.

    Oldest units first in each folio, passing over folios whose next units
    are not over `min_months` old. Returns the value sold and the gain in it.
    """
    sold = used = 0.0
    while gain - used > 1e-7 and value - sold > 1e-7:
        ripe = [f for f in bk.order if bk.folios[f].lots
                and long_term(month, bk.folios[f].lots[0], min_months)]
        if not ripe:
            break
        folio = min(ripe, key=lambda f: bk.gain_fraction(f, nav))
        lots = bk.folios[folio].lots
        v, g = lots[0].units * nav, 1.0 - lots[0].purchase_nav / nav
        v = min(v, value - sold)
        if g > 1e-9:
            v = min(v, (gain - used) / g)
        pr, gn = bk.redeem(v, nav, folio)
        if pr + gn <= 0.0:
            break                               # too small to sell
        sold += pr + gn
        used += gn
    return sold, used


def harvest(buckets: Dict[str, "FolioSet"], navs: Dict[str, float], names,
            budget: float, month: int, min_months: int,
            done: Dict[str, dict],
            excess: Optional[Dict[str, float]] = None) -> float:
    """Sell units of `names` carrying up to `budget` of gain; the gain used.

    With `excess`, how far each fund is over its target weight, only that is
    sold. Without it, the budget is used up on whatever is held.

    THE BUDGET IS SHARED ACROSS FUNDS BY VALUE, because next year's cash can
    then be found in any of them. Putting it all where the gain is highest
    fills the budget with less selling but refreshes one fund and leaves the
    others as taxable as before; it saved about half as much. What a fund
    cannot use goes to the rest.

    Adds fund -> dict(value, gain) to `done`. The caller must buy with the
    proceeds: see buy_towards.
    """
    left = {n: (buckets[n].current_value(navs[n]) if excess is None
                else excess.get(n, 0.0)) for n in names if n in buckets}
    left = {n: v for n, v in left.items() if v > 0.01}
    realised = 0.0
    while budget > 1e-5 and left:
        total, share = fsum(left.values()), budget
        for n in list(left):
            room = share * left[n] / total
            sold, used = _sell_ripe(buckets[n], navs[n], month, min_months,
                                    room, left[n])
            if sold:
                d = done.setdefault(n, dict(value=0.0, gain=0.0))
                d["value"] += sold
                d["gain"] += used
            budget -= used
            realised += used
            left[n] -= sold
            if used < room - 1e-6 or room < 1e-6 or left[n] <= 0.01:
                del left[n]                     # nothing more to give
    return realised


def buy_towards(values: Dict[str, float], weights: Dict[str, float],
                amount: float) -> Dict[str, float]:
    """Split `amount` over the funds below their target weight.

    `values` is what is held now, without `amount`; `weights` sums to 1. The
    money has to be spent anyway, so spending it here brings the portfolio
    back to its target with no sale of its own.
    """
    total = fsum(values.values()) + amount
    short = {n: max(0.0, w * total - values.get(n, 0.0))
             for n, w in weights.items()}
    # The shortfalls add up to at least `amount`: everything held plus
    # `amount` is `total`, and the weights cover all of it.
    s = fsum(short.values())
    return {n: amount * v / s for n, v in short.items() if v > 0} if s else {}


def _cash_consumption_order(bucket, nav: float):
    """The lots a CASH draw would consume, in the order `redeem()` takes them.

    For a plain FIFOBucket that is simply `bucket.lots`. For a FolioSet it is
    the cheapest folio first -- `redeem()` picks by lowest front-lot gain
    fraction and drains that folio before re-picking, so folios are ordered by
    their front-lot fraction and each is consumed whole, in FIFO order.

    Checked against `folios` first, because FolioSet also exposes `.lots`.
    """
    folios = getattr(bucket, "folios", None)
    if folios is None:
        return list(bucket.lots)
    live = [f for f in getattr(bucket, "order", list(folios))
            if folios[f].total_units > 1e-12]
    live.sort(key=lambda f: bucket.gain_fraction(f, nav))
    out = []
    for f in live:
        out.extend(folios[f].lots)
    return out


def cash_within_gain_budget(bucket, nav: float, gain_budget: float) -> float:
    """Most cash raisable from `bucket` while realising at most `gain_budget`.

    A pure query -- it mutates nothing. Pair it with `free_gain_capacity` to
    answer "how much can this purse hand over without paying tax".

    DO NOT substitute `gain_budget / front_gain_fraction`. That is exact only
    while the draw stays inside one lot at one basis; the moment it spills into
    an older lot or a dearer folio the marginal gain per rupee changes and the
    formula overstates the cash available. Measured consequence in the
    standalone model: the HUF drew `band / f_cheapest` -- 76, 92, 107, 122
    against a band of 5 to 9 -- realising far more than its nil band and paying
    tax that more folios were supposed to remove. The symptom was lifetime tax
    RISING with folio count, which cannot happen, since a folio can always be
    ignored. Non-monotonicity in a parameter that must be monotone is a bug
    signal (HANDOVER 9.16), and this was the bug.

    Lots carrying no gain are free: all of their value is available whatever
    the budget.

    No caller yet. Landed dead, with tests, ahead of the ration and water-fill
    work that both need it.
    """
    if bucket is None or nav <= 0 or gain_budget < 0:
        return 0.0
    remaining = gain_budget
    cash = 0.0
    for lot in _cash_consumption_order(bucket, nav):
        if lot.units <= 1e-12:
            continue
        value = lot.units * nav
        frac = (nav - lot.purchase_nav) / nav
        if frac <= 1e-12:
            cash += value                      # no gain in it; take it all
            continue
        if remaining <= 1e-12:
            break
        gain = value * frac
        if gain <= remaining:
            cash += value
            remaining -= gain
        else:
            cash += remaining / frac
            remaining = 0.0
    return cash



def gain_within_cash(bucket, nav: float, amount: float) -> float:
    """Gain that raising exactly `amount` of cash from `bucket` would realise.

    The mirror of `cash_within_gain_budget`, and a pure query -- it mutates
    nothing. Both walk `_cash_consumption_order`, which is documented as the
    order `redeem()` actually takes, so this is the gain a real redemption
    would book rather than an estimate of it.

    WHY NOT ESTIMATE IT

    Phase 07's fixed point needs to know what a boundary still requires: the
    gain already realised plus the gain that closing the remaining distance
    would realise. The tempting shortcut is to scale the outstanding value by
    an observed gain fraction. That is wrong whenever a bucket holds lots at
    different bases, and the SIGN of the error depends on the consumption
    order, so it cannot be leaned on in either direction:

      * within one folio the order is FIFO, oldest first, and the oldest lots
        are usually the gain-heaviest -- measured on two lots of 100@1.00 and
        200@2.00 at a NAV of 4.00, selling half realises 300 against an
        average-fraction estimate of 250;
      * across folios `redeem` takes the CHEAPEST first, so the remainder is
        dearer and the same estimate errs the other way.

    Measured honestly: on the current single-folio fixtures the two agree
    exactly, because the annual re-sync leaves each fund with an effectively
    uniform basis. The divergence appears once `folio_cohort_threshold` opens
    real cohorts (Phase 09) -- which is precisely when the fixed point would
    be relying on it. Being exact costs one lot walk, so there is no reason to
    carry an approximation that is correct only until folios arrive.

    Same shape as the `band / front_gain_fraction` error that
    `cash_within_gain_budget` exists to prevent, one level up.

    NOT A STRICT INVERSE

    `cash_within_gain_budget` takes zero-gain lots for free wherever they sit
    in the order, so round-tripping the two does not return the input. They
    answer different questions: that one asks what a purse COULD raise inside
    a budget, this one what a specific sale WILL cost.
    """
    if bucket is None or nav <= 0 or amount <= 0:
        return 0.0
    remaining = amount
    gain_total = 0.0
    for lot in _cash_consumption_order(bucket, nav):
        if remaining <= 1e-12:
            break
        if lot.units <= 1e-12:
            continue
        value = lot.units * nav
        take = min(value, remaining)
        frac = (nav - lot.purchase_nav) / nav
        if frac > 1e-12:
            gain_total += take * frac
        remaining -= take
    return gain_total


# ─── Output data structures ───────────────────────────────────────────────────

@dataclass
class FundWithdrawalDetail:
    """Per-fund breakdown for one month's withdrawal."""
    fund_name: str
    fund_type: str          # "debt", "equity", or "other"
    corpus_start: float
    withdrawal: float
    principal: float
    gain: float
    corpus_end: float


@dataclass
class FundSale:
    """Everything sold of one fund in a month, or over a year."""
    fund_name: str
    fund_type: str
    value: float                    # Rs lakh
    gain: float
    reinvested: float               # the part of `value` not paid out as cash
    units: Optional[float] = None   # None when the fund's NAV is not known


def sold(sales: List[FundSale], fund_type: str) -> float:
    return fsum(s.value for s in sales if s.fund_type == fund_type)


@dataclass
class FundBuy:
    """What sales paid for of one fund in a month, or over a year."""
    fund_name: str
    fund_type: str
    value: float                    # Rs lakh
    units: Optional[float] = None   # None when the fund's NAV is not known


def reinvested(buys: List[FundBuy]) -> float:
    return fsum(b.value for b in buys)


def _add_up_buys(buys: List[FundBuy]) -> List[FundBuy]:
    by_fund: Dict[str, List[FundBuy]] = {}
    for b in buys:
        by_fund.setdefault(b.fund_name, []).append(b)
    return [FundBuy(
        name, bs[0].fund_type, reinvested(bs),
        None if any(b.units is None for b in bs) else fsum(b.units for b in bs))
        for name, bs in by_fund.items()]


def _units(plan_units: float, fund) -> Optional[float]:
    """Real units. Plan NAVs start at 1, so times today's NAV they are rupees."""
    price = (fund.nav or 0.0) if fund else 0.0
    return plan_units * 1e5 / price if price > 0 else None


def _month_buys(buckets, funds) -> List[FundBuy]:
    out = []
    for name, bucket in buckets.items():
        value, f = bucket.take_reinvested(), funds.get(name)
        if value > 1e-9:
            out.append(FundBuy(name, f.fund_type if f else "debt", value,
                               _units(bucket.units_traded(REINVEST), f)))
    return out


@dataclass
class FundTrade:
    """One thing to do: buy or sell units of one fund in one account."""
    action: str                     # BUY (new money), SELL or REINVEST
    fund_name: str
    fund_type: str
    account: str
    value: float                    # Rs lakh
    units: Optional[float] = None   # None when the fund's NAV is not known


def _in_order(trades: List[FundTrade]) -> List[FundTrade]:
    order = (BUY, SELL, REINVEST)
    return sorted(trades, key=lambda t: (order.index(t.action), -t.value))


def _month_trades(purse: str, buckets, funds) -> List[FundTrade]:
    out = []
    for name, bucket in buckets.items():
        f = funds.get(name)
        for (action, folio), (value, units) in bucket.take_trades().items():
            if value >= 1e-5:                           # a rupee
                out.append(FundTrade(
                    action, name, f.fund_type if f else "debt",
                    account_name(purse, folio), value,
                    _units(units, f)))
    return _in_order(out)


def _add_up_trades(trades: List[FundTrade]) -> List[FundTrade]:
    same: Dict[tuple, List[FundTrade]] = {}
    for t in trades:
        same.setdefault((t.action, t.fund_name, t.account), []).append(t)
    return _in_order([FundTrade(
        ts[0].action, ts[0].fund_name, ts[0].fund_type, ts[0].account,
        fsum(t.value for t in ts),
        None if any(t.units is None for t in ts) else fsum(t.units for t in ts))
        for ts in same.values()])


def _add_up(sales: List[FundSale]) -> List[FundSale]:
    """One FundSale per fund, in the order the funds first appear."""
    by_fund: Dict[str, List[FundSale]] = {}
    for s in sales:
        by_fund.setdefault(s.fund_name, []).append(s)
    return [FundSale(
        name, ss[0].fund_type, fsum(s.value for s in ss),
        fsum(s.gain for s in ss), fsum(s.reinvested for s in ss),
        None if any(s.units is None for s in ss) else fsum(s.units for s in ss))
        for name, ss in by_fund.items()]


def _month_sales(buckets, funds, withdrawals) -> List[FundSale]:
    """What left each fund this month: cash paid out, the March sell and
    rebuy, and moves to the next period's funds."""
    paid: Dict[str, float] = {}
    for w in withdrawals:
        paid[w.fund_name] = paid.get(w.fund_name, 0.0) + w.withdrawal
    out = []
    for name, bucket in buckets.items():
        value, gain = bucket.take_sales()
        if value <= 1e-9:
            continue
        f = funds.get(name)
        out.append(FundSale(
            name, f.fund_type if f else "debt", value, gain,
            max(0.0, value - paid.get(name, 0.0)),
            _units(bucket.units_traded(SELL), f)))
    return out


@dataclass
class MonthlyRow:
    month_idx: int
    calendar_month: int
    calendar_year: int
    fy_year: int

    corpus_debt_start: float
    corpus_equity_start: float
    corpus_other_start: float
    wd_debt: float
    wd_equity: float
    wd_other: float
    principal_debt: float
    gain_debt: float
    principal_equity: float
    gain_equity: float
    principal_other: float
    gain_other: float
    corpus_debt_end: float
    corpus_equity_end: float
    corpus_other_end: float

    windfall_personal: float = 0.0
    windfall_huf: float = 0.0

    ind_tax_paid: float = 0.0
    fd_tax_paid: float = 0.0

    # Per-fund breakdown (populated by Engine when per-fund tracking is active)
    fund_withdrawals: List[FundWithdrawalDetail] = field(default_factory=list)
    sales: List[FundSale] = field(default_factory=list)
    buys: List[FundBuy] = field(default_factory=list)
    trades: List[FundTrade] = field(default_factory=list)
    #: accounts to open this month: all that the plan uses, in its first month
    accounts: List[str] = field(default_factory=list)
    #: fund type -> this month's share of the year's tax on such sales
    sales_tax: Dict[str, float] = field(default_factory=dict)


@dataclass
class YearSummary:
    year: int
    corpus_debt_personal: float
    corpus_equity_personal: float
    corpus_other_personal: float
    corpus_debt_huf: float
    corpus_equity_huf: float
    corpus_other_huf: float
    tax_personal: float
    tax_huf: float
    net_cash_personal: float
    net_cash_huf: float
    net_cash_total: float
    fd_tax_benchmark: float
    tax_saved: float
    # SWP-only cash from mutual fund withdrawals (excludes other income/tax).
    # = ann_wd_p + ann_topup_p  (pure portfolio redemption cash before tax).
    # Useful for distinguishing MF withdrawals from pension/rental/interest.
    swp_cash_personal: float = 0.0
    # Tax paid specifically due to chunk-boundary rebalancing (a subset of tax_personal).
    # Shown separately in the KPI strip so users can see the "switching cost".
    rebalance_tax_paid: float = 0.0
    # Exit loads paid due to glide-path rebalancing (separate from tax).
    rebalance_exit_loads: float = 0.0
    # Cash the HUF sent to a depleted personal corpus. Already inside
    # swp_cash_personal (= ann_wd_p + ann_topup_p) and inside
    # net_cash_personal, but not separable from either — which is what stopped
    # the cash-conservation identity being written. See §7.3 of the revision.
    topup_from_huf: float = 0.0
    # The same two for the HUF; fd_tax_benchmark and tax_saved are personal.
    fd_tax_huf: float = 0.0
    tax_saved_huf: float = 0.0
    # Pension, rent and interest for the year, taxable and non-taxable summed.
    # Inside net_cash_personal but it never entered the corpus, so it has to
    # come off before corpus outflow and cash delivered can be compared.
    other_income_personal: float = 0.0
    # The March sales and purchases of yearly_harvest, by purse:
    # see Engine.harvest_ledger. Empty when it is off.
    march_trades: Dict[str, dict] = field(default_factory=dict)
    #: purse -> one FundSale per fund, and purse -> fund type -> tax on them
    sales: Dict[str, List[FundSale]] = field(default_factory=dict)
    sales_tax: Dict[str, Dict[str, float]] = field(default_factory=dict)
    #: purse -> what the year's sales paid for, by fund
    buys: Dict[str, List[FundBuy]] = field(default_factory=dict)
    #: purse -> what to do in the year, and the accounts to open
    trades: Dict[str, List[FundTrade]] = field(default_factory=dict)
    accounts: Dict[str, List[str]] = field(default_factory=dict)
    #: purse -> the year's income: other income as received ("taxable",
    #: "non_taxable") and as taxed ("assessable"), and the gains by fund type
    income: Dict[str, Dict[str, float]] = field(default_factory=dict)


# ─── Engine ───────────────────────────────────────────────────────────────────

class Engine:
    def __init__(self, state: AppState, alt_return_chunks=None,
                 conservative_mode: bool = False,
                 glide_path: Optional[GlidePath] = None,
                 gross_schedule: Optional[Dict[int, float]] = None,
                 transition_plan: Optional[TransitionPlan] = None,
                 huf_ration_k: Optional[float] = None,
                 holdings: Optional[Holdings] = None,
                 returns_lower: float = 0.0):
        """
        Parameters
        ----------
        returns_lower : percentage points a year that every fund earns less
            than expected, for stress tests
        conservative_mode : if True, each fund's return is taken from
            ``worst_exp_ret`` (Worst_Exp_Ret_% from the fund analyser =
            min(Avg_CAGR_3/5/7/10Y) less a 0.40% STT charge on Arbitrage /
            Tax Efficient Income types).  Falls back to
            min(cagr_1, cagr_3, cagr_5, cagr_10) if ``worst_exp_ret`` is None.
            In Historical mode (default) the engine uses
            min(Avg_CAGR_3/5/7/10Y) — the same figure the UI displays.
            The two modes therefore differ only by the STT adjustment;
            "conservative" is a misnomer.  See _fund_annual_return().
        gross_schedule : FY -> annual amount to WITHDRAW, overriding
            state.annual_requirements. The two mean different things since
            Phase B: annual_requirements is a NET target, cash the plan must
            leave in hand, while the engine has always consumed a GROSS
            withdrawal. net_income_plan.solve_schedule() converts one to the
            other, and passes the result here. Left None, the engine reads
            annual_requirements as gross, which is what it did before Phase B
            and what the conservation and metric tests still rely on.
        glide_path : Optional GlidePath from the sticky-portfolio optimizer.
            When provided and not flat, triggers annual micro-rebalancing at
            glide-path transition years (Mode B — chunked_sticky).
            When None or flat (Mode A), no rebalancing occurs beyond the
            existing chunk-boundary logic.
        """
        self.state = state
        self.alt_return_chunks = alt_return_chunks
        self.returns_lower = returns_lower
        self.conservative_mode = conservative_mode
        self.glide_path = glide_path
        self.gross_schedule = dict(gross_schedule) if gross_schedule else None
        # Phase 07. Left None the boundary rebalance is untouched, so no
        # snapshot can move; given a plan the boundary realises only the
        # gain that plan budgets for the year and carries the remainder.
        self.transition_plan = transition_plan
        self._huf_ration_k = huf_ration_k
        # Where to go on from; None starts the plan at its beginning
        self.holdings = holdings
        # Written by `_transition_slice`, read by nothing on the live path, so
        # no snapshot can move. purse -> boundary FY -> window year -> what
        # that slice did and what closing the remaining distance would cost.
        self.transition_ledger: Dict[str, Dict[int, Dict[int, dict]]] = {}
        # Each March's trades: purse -> FY -> dict(
        #   sells=fund -> dict(value, gain, type), buys=fund -> value)
        self.harvest_ledger: Dict[str, Dict[int, dict]] = {
            "personal": {}, "huf": {}}

    @property
    def huf_ration_k(self) -> float:
        """As given to the constructor, else as configured; 0 is off."""
        given = getattr(self, "_huf_ration_k", None)
        return float(config.get("huf_ration_k", 0.0) if given is None
                     else given)

    def _annual_return(self, fy: int) -> float:
        """Blended portfolio return (used as fallback)."""
        src = self.alt_return_chunks or self.state.return_chunks
        for c in src:
            if c.year_from <= fy <= c.year_to:
                return c.annual_return
        return 0.07

    def _monthly_factor(self, fy: int) -> float:
        """Blended monthly growth factor (used as fallback)."""
        return (1 + self._annual_return(fy)) ** (1 / 12)

    def _category_annual_return(self, fy: int, fund_type: str) -> float:
        """Per-category annual return derived from fund CAGRs.
        Falls back to blended return_chunks rate if no category data."""
        if self.alt_return_chunks:
            # Sensitivity analysis — use the override for ALL categories
            return self._annual_return(fy)
        cat_ret = self.state.get_category_return(fy, fund_type)
        if cat_ret is not None:
            return cat_ret
        return self._annual_return(fy)

    def _category_monthly_factor(self, fy: int, fund_type: str) -> float:
        """Per-category monthly growth factor."""
        return (1 + self._category_annual_return(fy, fund_type)) ** (1 / 12)

    def _fund_annual_return(self, fund: FundEntry, fy: int,
                            month: Optional[int] = None) -> float:
        """The return a fund earns: its own, less `returns_lower`."""
        return (self._own_return(fund, fy, month)
                - self.returns_lower / 100)

    def _own_return(self, fund: FundEntry, fy: int,
                    month: Optional[int] = None) -> float:
        """Per-fund annual return from its own CAGR data.

        A fund whose metrics hold a forward model (core/forward_return.py)
        earns a different return in each `month` of the plan (without one, the
        average of year `fy` is given); the text below is about the others,
        and about the usual figure that model starts from for equity.

        Historical mode (default):
            Uses min(Avg_CAGR_3Y, Avg_CAGR_5Y, Avg_CAGR_7Y, Avg_CAGR_10Y) —
            the worst of the four rolling-average windows.  This is the same
            metric AllocationChunk.optimized_yield() computes, so the rate the
            engine applies and the rate shown in the UI (return_chunks) are
            now the same number.  Falls back to the previous chain —
            point-in-time cagr_5 -> cagr_10 -> cagr_3 -> cagr_1, then the
            category average — when no Avg_CAGR_* were imported.

        Conservative mode (stress-test):
            Uses fund.worst_exp_ret (Worst_Exp_Ret_% from the fund analyser),
            which is min(Avg_CAGR_*) less a 0.40% STT charge on Arbitrage /
            Tax Efficient Income types.  Falls back to
            min(cagr_1, cagr_3, cagr_5, cagr_10) if not set, then to the
            category average.

        NAMING WARNING.  Since this change the two modes differ only by that
        STT adjustment, so Conservative is no longer a stress test in any
        meaningful sense — for every fund that carries no STT charge it is
        arithmetically identical to Historical.  Before this change it was
        actually the more OPTIMISTIC of the two, because worst_exp_ret was
        above cagr_5 for every fund in the dataset.  A genuinely worst-case
        metric exists and is unused: Min_CAGR_3Y/5Y/7Y/10Y, the minimum
        rolling window ever observed, exported by get_funds_data.py but not
        imported by models.import_fund_metrics().
        """
        if self.alt_return_chunks:
            # Sensitivity-analysis override: use the blended rate for all funds
            return self._annual_return(fy)
        if self.conservative_mode:
            if fund.worst_exp_ret is not None and fund.worst_exp_ret > 0:
                return fund.worst_exp_ret / 100.0
            # Fallback: minimum of all available CAGR windows
            cagrs = [c for c in (fund.cagr_1, fund.cagr_3, fund.cagr_5, fund.cagr_10)
                     if c is not None and c > 0]
            if cagrs:
                return min(cagrs) / 100.0
            return self._category_annual_return(fy, fund.fund_type)
        # Historical mode — HANDOVER 2.1: standardise on min(Avg_CAGR_*).
        # Same metric as AllocationChunk.optimized_yield(), which feeds
        # return_chunks, the UI, and the Monte Carlo deterministic mean.
        since = self.holdings.metrics_month if self.holdings else 0
        _pct = (fund.return_in_year(max(1, fy - since // 12)) if month is None
                else fund.return_in_month(max(0, month - since)))
        if _pct is not None:
            return _pct / 100.0
        # Fallback: the pre-2.1 chain, kept verbatim so a FundEntry loaded
        # from a project file that predates the Avg_CAGR_* columns projects
        # exactly as it used to.
        cagr = _first_available(fund.cagr_5, fund.cagr_10, fund.cagr_3, fund.cagr_1, default=None)
        if cagr is not None and cagr > 0:
            return cagr / 100.0
        return self._category_annual_return(fy, fund.fund_type)

    def _fund_monthly_factor(self, fund: FundEntry, fy: int,
                             month: Optional[int] = None) -> float:
        """Per-fund monthly growth factor."""
        return (1 + self._fund_annual_return(fund, fy, month)) ** (1 / 12)

    # ── Bounded Smart Withdrawals ─────────────────────────────────────────
    # As funds compound at different CAGRs, the debt:equity:other mix drifts
    # away from the originally published allocation, skewing the effective
    # portfolio return (and therefore risk) upward.
    #
    # The waterfall algorithm sells overweighted funds in descending order
    # of their individual expected return, draining the exact sources that
    # push the portfolio return above the ceiling.  This is per-fund, not
    # per-category — it targets the specific culprits with minimum turnover.
    #
    # Personal uses max_drift = 0.0015 (0.15%), HUF uses 0.005 (0.50%).
    # ──────────────────────────────────────────────────────────────────────

    _DRIFT_CAP_PERSONAL = config.drift_cap_personal
    _DRIFT_CAP_HUF      = config.drift_cap_huf

    # Weight-drift threshold: if any fund's weight deviates from its target
    # by more than this, the SWP preferentially withdraws from overweighted
    # funds to self-correct the portfolio back toward target allocations.
    # This maintains bucket-type (debt/equity/other) and sub-bucket (individual
    # fund within each type) ratio fidelity, preserving the published
    # portfolio std_dev and max_dd characteristics.
    _WEIGHT_DRIFT_THRESHOLD = config.weight_drift_threshold

    def _compute_smart_withdrawal(
        self,
        fund_values: Dict[str, float],     # fund_name → current corpus value
        fund_returns: Dict[str, float],    # fund_name → annual return (fraction)
        target_weights: Dict[str, float],  # fund_name → target weight (sum≈1)
        withdrawal_amt: float,
        entity: str = "personal",
    ) -> Dict[str, float]:
        """
        Compute per-fund withdrawal amounts using the Bounded Smart Withdrawal
        waterfall with weight-drift correction.

        Returns {fund_name: amount_to_withdraw}.

        Protocol:
          1. Check WEIGHT DRIFT: if any fund's actual weight deviates from
             target by more than _WEIGHT_DRIFT_THRESHOLD, enter weight-
             correction mode (regardless of return drift).
          2. Check RETURN DRIFT: compute anchor_return from target weights,
             ceiling = anchor + cap.
          3. If neither weight nor return drift exceeds threshold →
             proportional withdrawal (no correction).
          4. Weight-correction mode (priority over return-correction):
             A. Compute excess_value per fund (current_val − target_val).
             B. Sort overweighted funds by descending weight deviation
                (largest deviation corrected first — this is the key
                difference from the return-drift protocol which sorts
                by return).
             C. Sell from overweighted funds top-down to fund the SWP,
                capped at each fund's excess_value.
             D. If SWP is fully funded from excess, stop.
                If overweighted excess is insufficient, fill remainder
                pro-rata from all funds.
          5. Return-correction mode (original protocol, when only return drifts):
             Same as before — sort overweighted by descending expected return.
        """
        total = fsum(fund_values.values())
        if total < 1e-6 or withdrawal_amt < 1e-6:
            return {}

        max_drift = (self._DRIFT_CAP_PERSONAL if entity == "personal"
                     else self._DRIFT_CAP_HUF)

        # ── Check weight drift ────────────────────────────────────────────
        # Compute the maximum absolute weight deviation across all funds.
        # This catches both individual-fund drift AND category drift (since
        # if the debt bucket drifts 3% heavy, its constituent funds will
        # each show a positive deviation that sums to 3%).
        max_weight_dev = 0.0
        for fn in set(target_weights) | set(fund_values):
            actual_w = (fund_values.get(fn, 0.0) / total) if total > 0 else 0.0
            target_w = target_weights.get(fn, 0.0)
            max_weight_dev = max(max_weight_dev, abs(actual_w - target_w))

        weight_drift_triggered = max_weight_dev > self._WEIGHT_DRIFT_THRESHOLD

        # ── Check return drift ────────────────────────────────────────────
        anchor_ret = fsum(
            target_weights.get(fn, 0.0) * fund_returns.get(fn, 0.07)
            for fn in set(target_weights) | set(fund_values)
        )
        ceiling_ret = anchor_ret + max_drift

        current_ret = fsum(
            (v / total) * fund_returns.get(fn, 0.07)
            for fn, v in fund_values.items()
        )

        return_drift_triggered = current_ret > ceiling_ret

        # ── Within BOTH tolerances → proportional withdrawal ──────────────
        if not weight_drift_triggered and not return_drift_triggered:
            result = {}
            for fn, v in fund_values.items():
                result[fn] = withdrawal_amt * (v / total)
            return result

        # ── Correction mode ───────────────────────────────────────────────

        # Step A: Calculate excess_value per fund (current − target)
        excess = {}
        for fn, v in fund_values.items():
            target_val = target_weights.get(fn, 0.0) * total
            ex = v - target_val
            if ex > 0.01:
                excess[fn] = ex

        # Step B: Sort overweighted funds by the appropriate criterion.
        # Weight-drift correction takes priority: sort by descending
        # weight deviation (largest deviators corrected first).
        # When only return drifts, sort by descending expected return
        # (original behaviour — drain the high-return culprits).
        if weight_drift_triggered:
            sorted_excess = sorted(
                excess.items(),
                key=lambda item: (
                    (fund_values.get(item[0], 0.0) / total)
                    - target_weights.get(item[0], 0.0)
                ),
                reverse=True,
            )
        else:
            sorted_excess = sorted(
                excess.items(),
                key=lambda item: fund_returns.get(item[0], 0.0),
                reverse=True,
            )

        # Step C: Sell from overweighted funds top-down
        result: Dict[str, float] = {fn: 0.0 for fn in fund_values}
        remaining = withdrawal_amt

        for fn, ex_val in sorted_excess:
            if remaining <= 1e-6:
                break
            # Don't sell more than the fund's excess value
            sell = min(remaining, ex_val)
            # Also don't sell more than the fund's current value
            sell = min(sell, fund_values[fn])
            result[fn] = sell
            remaining -= sell

        # Step D: If overweighted excess didn't cover the full SWP,
        # fill the remainder pro-rata from all funds (proportional fallback).
        if remaining > 1e-6:
            # Pro-rata from whatever corpus remains after excess sells
            remaining_values = {}
            for fn, v in fund_values.items():
                leftover = v - result[fn]
                if leftover > 0.01:
                    remaining_values[fn] = leftover
            rv_total = fsum(remaining_values.values())
            if rv_total > 1e-6:
                for fn, leftover in remaining_values.items():
                    fill = remaining * (leftover / rv_total)
                    result[fn] += fill

        return result

    def _calendar_date_for_month(self, m: int) -> Tuple[int, int]:
        inv = self.state.investment_date
        total = inv.year * 12 + (inv.month - 1) + m
        return total // 12, total % 12 + 1

    def months_in_fy(self, fy: int) -> int:
        """Months of financial year *fy* this plan actually spans.

        THE definition every annual-to-monthly conversion in this class must
        use. FY1 is short unless the plan starts in April; every later FY is
        twelve. Delegates to pro_rated_utils so the arithmetic has one home.
        """
        return months_in_fy(self.state.investment_date, fy)

    def _fy_year_for_month(self, m: int) -> int:
        cy, cm = self._calendar_date_for_month(m)
        cal_fy = cy if cm >= 4 else cy - 1
        inv = self.state.investment_date
        inv_fy = inv.year if inv.month >= 4 else inv.year - 1
        return max(1, cal_fy - inv_fy + 1)

    def _huf_ration(self, fy, buckets, navs, horizon) -> float:
        """The HUF's annual draw as a RATION, not a schedule.

        `k * value / years_remaining`, capped at the cash raisable inside the
        nil band. HANDOVER 4.2: a per-year optimiser drains the HUF as fast as
        it looks locally cheap, it empties around FY25-29, and the personal
        purse then carries everything alone at an 85-88% gain fraction --
        which is where every rupee of late-plan tax comes from. Rationing is
        98% of the tax reduction; the folios are the other 2%.

        The band cap uses `cash_within_gain_budget`, never
        `band / front_gain_fraction`. See that function for why.

        The budget is split across funds PRO RATA by value, because the draw
        itself is spread across funds by `_compute_smart_withdrawal`. That is
        an approximation: a global cheapest-first allocation would raise
        slightly more cash for the same gain. It is deliberately the
        conservative direction -- it under-states capacity, so the cap binds
        a little early and never lets the HUF overshoot its band.
        """
        total = fsum(b.current_value(navs.get(n, 1.0)) for n, b in buckets.items())
        if total <= 0.01:
            return 0.0
        years_left = max(1, horizon - fy + 1)
        ration = self.huf_ration_k * total / years_left

        chunk = self.state.get_debt_tax_chunk(fy, "huf")
        band = free_gain_capacity(
            chunk, "huf",
            self.state.other_income("huf", fy).assessable)
        cap = 0.0
        for n, b in buckets.items():
            nav = navs.get(n, 1.0)
            val = b.current_value(nav)
            if val <= 0.0:
                continue
            cap += cash_within_gain_budget(b, nav, band * val / total)

        # The ration is a CEILING on what the HUF may supply, never a mandate.
        # Without this the HUF hands over its full ration even in years when
        # that alone exceeds the requirement -- the personal draw cannot go
        # negative to compensate, so the plan OVER-DELIVERS and the solver
        # reports converged=False. Measured on s0_1chunk at k=1.2: 7.876 of
        # over-delivery, concentrated in FY11-20 where the ration (9.74 at
        # FY15) runs past the corpus demand (8.715).
        pi, hi = (self.state.other_income(p, fy) for p in ("personal", "huf"))
        demand = self.state.get_requirement(fy) - (
            pi.taxable + pi.non_taxable + hi.taxable + hi.non_taxable)
        return max(0.0, min(ration, cap, demand))

    def _huf_annual_wd(self, fy: int, buckets=None, navs=None,
                       horizon=None) -> float:
        # Per-FY override (set by tax-optimal split optimizer) takes precedence
        if hasattr(self.state, 'huf_annual_requirements') and fy in self.state.huf_annual_requirements:
            return self.state.huf_annual_requirements[fy]
        # The ration, computed once per FY and cached: this is called monthly.
        # GATED. At huf_ration_k = 0.0 the branch cannot fire and the fixed
        # chunk schedule below is unchanged, so no snapshot can move. Raising
        # the gate is a separate one-line commit whose entire diff is that
        # movement -- the sequence folio_cohort_threshold used.
        if buckets is not None and self.huf_ration_k > 0.0:
            cache = getattr(self, "_huf_ration_by_fy", None)
            if cache is None:
                cache = self._huf_ration_by_fy = {}
            if fy not in cache:
                cache[fy] = self._huf_ration(fy, buckets, navs,
                                             horizon or self.state.horizon)
            return cache[fy]
        for c in self.state.huf_withdrawal_chunks:
            if c.year_from <= fy <= c.year_to:
                return c.annual_withdrawal
        return 0.0

    def _transition_slice(self, fy: int, m: int, purse: str, buckets, navs,
                          funds_map, acc, target_fy: Optional[int] = None,
                          budget: Optional[float] = None,
                          lo: Optional[int] = None) -> dict:
        """Move ONE instalment of a chunk transition, capped by the gain budget.

        The hard cut this replaces moves the whole turnover in a single FY, and
        on the golden corpus that one act is very nearly the only source of
        lifetime tax -- on `s1_2chunk` the FY16 boundary and its FY17
        aftershock account for 74.78 of a 74.78 bill.

        Here the year sells only as much as `TransitionPlan.budget` allows it
        to realise tax-free, rupee-capped by what is actually left to move, and
        whatever it cannot afford stays outstanding. Sells come only from funds
        ABOVE their new target and buys go only to those below, so a fund
        already at target is never churned.

        `lo` is the year the window opened. Before the boundary the year moves
        only as far as its step of the glide between the two allocations.

        No tax-covering sell loop. The old path estimates the tax on what it
        just sold and sells MORE to fund it, which realises more gain and is
        an amplifier; a budget-capped slice has no tax to cover.
        """
        booked = {"d": 0.0, "e": 0.0, "o": 0.0}
        plan = self.transition_plan
        if plan is None:
            return booked
        # The budget is passed in per WINDOW. `TransitionPlan.budget` sums
        # across every window touching the year, so using it here would let
        # one boundary spend another's instalment wherever windows overlap --
        # which `s2_3chunk` and `s3_4chunk` both produce.
        budget = plan.budget(purse, fy) if budget is None else budget
        if budget <= 0.0:
            return booked

        state = self.state
        # The target is the allocation the window is transitioning INTO, which
        # is the boundary year's chunk -- NOT `get_funds_for_year(fy)`. In a
        # window year before the boundary those differ, and reading the
        # calendar year's chunk would aim the slice at the allocation the
        # portfolio already holds and move nothing.
        target_fy = fy if target_fy is None else target_fy
        new_active = [f for f in state.get_funds_for_year(target_fy)
                      if f.allocation > 0]
        if not new_active:
            return booked
        # Everything currently held, not just the two chunks either side: a
        # window opening several years early can still be carrying a fund from
        # an earlier chunk that neither list mentions.
        values = {n: bk.current_value(navs.get(n, 1.0))
                  for n, bk in buckets.items()}
        values = {n: v for n, v in values.items() if v > 0.0}
        if not values:
            return booked

        weights = {f.name: f.allocation for f in new_active}
        outstanding = distance_to_target(values, weights)
        if outstanding <= 0.01:
            return booked

        # This year's step. What the ledger reports as outstanding is still
        # measured against the allocation the window ends at.
        step = weights if lo is None else glide(
            {f.name: f.allocation for f in state.get_funds_for_year(fy)},
            weights, fy, lo, target_fy)
        to_move = distance_to_target(values, step)
        if to_move <= 0.01:
            return booked

        # How much VALUE can be sold inside the gain budget? Split the budget
        # across over-weight funds pro rata to excess, then ask each folio what
        # cash that buys -- `cash_within_gain_budget`, never
        # `budget / gain_fraction`, which overstates on a multi-lot bucket.
        total = fsum(v for v in values.values() if v > 0)
        w_new = normalise(step)
        excess = {n: max(0.0, values[n] - total * w_new.get(n, 0.0))
                  for n in values}
        e_tot = fsum(excess.values())
        if e_tot <= 0.0:
            return booked
        affordable = 0.0
        for n, ex in excess.items():
            if ex <= 0.0:
                continue
            affordable += min(ex, cash_within_gain_budget(
                buckets[n], navs.get(n, 1.0), budget * ex / e_tot))

        amount = min(to_move, affordable)
        if amount <= 0.01:
            return booked
        sells, buys = rebalance_moves(values, step, amount)

        # `affordable` splits the budget across funds pro rata to excess and
        # then caps each at that fund's excess, while `rebalance_moves`
        # distributes the slice pro rata to excess without that cap. The two
        # splits differ slightly, so the realised gain can drift above budget
        # -- measured at 0.006 on a budget of 4.00, about 0.14%.
        #
        # Small, but the whole point of a budget is that the year pays no tax,
        # and a cap that is only approximately a cap is one the caller cannot
        # reason about. `gain_within_cash` prices the proposed sells exactly,
        # so a few proportional corrections remove it.
        for _ in range(10):
            realised = fsum(gain_within_cash(buckets[n], navs.get(n, 1.0), v)
                           for n, v in sells.items() if n in buckets)
            if realised <= budget + 1e-9 or realised <= 1e-12:
                break
            amount *= budget / realised
            sells, buys = rebalance_moves(values, step, amount)

        for n, v in sells.items():
            if n not in buckets or v <= 0.0:
                continue
            _pr, gn = buckets[n].redeem(v, navs.get(n, 1.0))
            ft = funds_map[n].fund_type if n in funds_map else "debt"
            short = "e" if ft == "equity" else "o" if ft == "other" else "d"
            acc["gain_" + short] += gn
            booked[short] += gn

        for n, v in buys.items():
            if v <= 0.0:
                continue
            if n not in buckets:
                buckets[n] = new_folio_set(self.state.accounts_per_fund)
                navs[n] = 1.0
                match = next((f for f in new_active if f.name == n), None)
                if match is not None:
                    funds_map[n] = match
            buckets[n].invest(v, navs.get(n, 1.0), m)

        # What the boundary STILL requires, measured exactly rather than
        # estimated. Phase 07's fixed point re-derives each window from the
        # spare capacity the plan itself produces, so it must also know what
        # the plan has not yet paid for -- and reading only the gain realised
        # would report a starved window as a finished one.
        after = {n: bk.current_value(navs.get(n, 1.0))
                 for n, bk in buckets.items()}
        after = {n: v for n, v in after.items() if v > 0.0}
        outstanding_after = distance_to_target(after, weights)
        total_after = fsum(after.values())
        w_after = normalise(weights)
        remaining_gain = 0.0
        for n, val in after.items():
            over = val - total_after * w_after.get(n, 0.0)
            if over > 1e-12 and n in buckets:
                remaining_gain += gain_within_cash(
                    buckets[n], navs.get(n, 1.0), over)

        # Keyed by BOUNDARY then year. Keying by year alone would let two
        # overlapping windows overwrite each other's record in a shared year,
        # and summing one boundary's window is exactly what the fixed point
        # needs to read.
        self.transition_ledger.setdefault(purse, {}).setdefault(
            target_fy, {})[fy] = dict(
            target_fy=target_fy,
            outstanding_before=outstanding,
            moved=amount,
            gain=fsum(booked.values()),
            outstanding_after=outstanding_after,
            remaining_gain=remaining_gain,
        )
        return booked

    def run(self) -> Tuple[List[MonthlyRow], List[YearSummary],
                           List[MonthlyRow], List[YearSummary]]:
        state = self.state
        # Plan length.  Every 30 that used to be spelled literally below is
        # this value; at horizon 30 the arithmetic is unchanged throughout.
        horizon = state.horizon

        # ── Diagnostic logging ─────────────────────────────────────────────────
        import logging
        import os
        _log = logging.getLogger("engine.debug")
        _log_path = os.environ.get("SWP_DEBUG_LOG")
        if _log_path:
            _fh = logging.FileHandler(_log_path, mode="a", encoding="utf-8")
            _fh.setFormatter(logging.Formatter("%(message)s"))
            _log.addHandler(_fh)
            _log.setLevel(logging.DEBUG)
        else:
            _log.setLevel(logging.WARNING)

        _log.debug("=" * 70)
        _log.debug("ENGINE RUN START")
        _log.debug(f"  allocation_chunks: {len(state.allocation_chunks)}")
        for i, ac in enumerate(state.allocation_chunks):
            d = fsum(f.allocation for f in ac.funds if f.fund_type == "debt")
            e = fsum(f.allocation for f in ac.funds if f.fund_type == "equity")
            o = fsum(f.allocation for f in ac.funds if f.fund_type == "other")
            _log.debug(f"    chunk[{i}] yr{ac.year_from}-{ac.year_to}: "
                        f"D={d:.2f}  E={e:.2f}  O={o:.2f}  "
                        f"({len(ac.funds)} funds)")
            for f in ac.funds:
                if f.allocation > 0:
                    _log.debug(f"      {f.name[:45]:<45s} type={f.fund_type:<6s} "
                                f"alloc={f.allocation:.2f}  cagr5={f.cagr_5}")
        _log.debug(f"  flat state.funds: {len(state.funds)} entries")
        fd = fsum(f.allocation for f in state.funds if f.fund_type == "debt")
        fe = fsum(f.allocation for f in state.funds if f.fund_type == "equity")
        fo = fsum(f.allocation for f in state.funds if f.fund_type == "other")
        _log.debug(f"    flat totals: D={fd:.2f}  E={fe:.2f}  O={fo:.2f}")

        # ── Build union of ALL funds across all allocation chunks ─────────────
        # Every fund that appears in any chunk needs a NAV and FIFO bucket.
        # But only year-1 funds get their allocation invested at month 0.
        # Later-chunk funds get empty buckets (populated at rebalance time).
        all_funds_map: dict = {}   # name -> FundEntry (first occurrence)
        if state.allocation_chunks:
            for ac in state.allocation_chunks:
                for f in ac.funds:
                    if f.allocation > 0 and f.name not in all_funds_map:
                        all_funds_map[f.name] = f
        else:
            for f in state.funds:
                if f.allocation > 0:
                    all_funds_map[f.name] = f

        now_held = self.holdings
        for f in now_held.funds if now_held else ():
            all_funds_map.setdefault(f.name, f)

        all_active = list(all_funds_map.values())
        all_debt   = [f for f in all_active if f.fund_type == "debt"]
        all_equity = [f for f in all_active if f.fund_type == "equity"]
        all_other  = [f for f in all_active if f.fund_type == "other"]

        # fund_types_map used by glide-path rebalancing
        fund_types_map = {f.name: f.fund_type for f in all_active}

        _log.debug(f"  all_funds_map: {len(all_funds_map)} funds "
                    f"(debt={len(all_debt)}, equity={len(all_equity)}, other={len(all_other)})")

        # For aggregate buckets, use the first-chunk allocation
        # (or flat funds list) to size the initial corpus.
        init_funds = state.get_funds_for_year(1)
        init_debt   = [f for f in init_funds if f.fund_type == "debt"]
        init_equity = [f for f in init_funds if f.fund_type == "equity"]
        init_other  = [f for f in init_funds if f.fund_type == "other"]
        total_debt   = fsum(f.allocation for f in init_debt)
        total_equity = fsum(f.allocation for f in init_equity)
        total_other  = fsum(f.allocation for f in init_other)

        _log.debug(f"  init_funds (year-1): {len(init_funds)} funds")
        _log.debug(f"    total_debt={total_debt:.2f}  total_equity={total_equity:.2f}  "
                    f"total_other={total_other:.2f}")
        for f in init_funds:
            _log.debug(f"    {f.name[:45]:<45s} type={f.fund_type:<6s} "
                        f"alloc={f.allocation:.2f}")

        # Set of fund names active in year-1 (only these get initial investment)
        init_fund_names = {f.name for f in init_funds}

        # ── Investment schedule ───────────────────────────────────────────────
        # (purse, plan month) -> [spread over the year's mix, placed by
        # allocate_inflow()]. The first is for older projects, which give a
        # plan year and no month.
        inflows: Dict[Tuple[str, int], List[float]] = {}
        for wf in state.windfalls:
            key = ("personal" if wf.target == "personal" else "huf",
                   state.inflow_month(wf))
            inflows.setdefault(key, [0.0, 0.0])[bool(wf.month)] += wf.amount
        # The first day's money buys the first period's mix as it stands, before
        # the first month's growth. As a share of the amounts allocated:
        opening = {p: state.opening_money(p) for p in ("personal", "huf")}
        at_start = {p: v / (state.total_allocation() or 1.0)
                    for p, v in opening.items()}
        if now_held:
            # Money due before this month is in the lots, or has not come
            opening = dict.fromkeys(opening, 0.0)
            at_start = dict.fromkeys(at_start, 0.0)
            inflows = {k: v for k, v in inflows.items()
                       if k[1] >= now_held.month}
            for purse, bought in now_held.bought_now.items():
                due = inflows.get((purse, now_held.month))
                for i in (0, 1) if due else ():
                    part = min(due[i], bought)
                    # Paid and planned differ by the rounding of units
                    due[i] = (due[i] - part if due[i] - part > due[i] / 1000
                              else 0.0)
                    bought -= part
        elif state.schedule_only:
            inflows = {k: v for k, v in inflows.items() if k[1] > 0}
        else:
            opening = dict.fromkeys(opening, 0.0)       # not in the schedule

        self.relaxed = []

        def invest_inflow(purse, m, fy, buckets) -> Dict[str, float]:
            """Buy funds with the money due this month; what went into each
            type of fund, and the `total`."""
            spread, placed = inflows.get((purse, m), (0.0, 0.0))
            if fy > horizon or spread + placed <= 0:
                return {}
            now = {f.name: f for f in state.get_funds_for_year(fy)}
            buys = {n: spread * w for n, w in normalise(
                {n: f.allocation for n, f in now.items()}).items()}
            if placed > 0:
                # Towards the mix the March selling is heading for: buying
                # today's would add to what has to be sold for a new period.
                mix, then = self._mix_ahead(fy)
                held = {n: b.current_value(p_fund_navs[n]) + buys.get(n, 0.0)
                        for n, b in buckets.items()}
                other = (h_fund_buckets if purse == "personal"
                         else p_fund_buckets)
                notes: List[str] = []
                for n, v in allocate_inflow(
                        held, placed, mix, {**all_funds_map, **then, **now},
                        Limits.of(state.allocation_params, fy),
                        {n: b.current_value(p_fund_navs[n])
                         for n, b in other.items()}, notes).items():
                    buys[n] = buys.get(n, 0.0) + v
                self.relaxed += [(m, purse, x) for x in notes]
            out = dict(debt=0.0, equity=0.0, other=0.0, total=spread + placed)
            for n, v in buys.items():
                if v > 0:
                    buckets[n].invest(v, p_fund_navs[n], m, new_money=True)
                    out[fund_types_map[n]] += v
            return out

        # ── Per-fund FIFO buckets (personal) ──────────────────────────────────
        # Each fund has its own bucket + NAV.
        # Only year-1 funds get their allocation invested at month 0.
        # Later-chunk funds get empty buckets (will be filled at rebalance).
        p_fund_buckets: Dict[str, FolioSet] = {}
        p_fund_navs:    Dict[str, float]      = {}
        for f in all_active:
            bk = new_folio_set(state.accounts_per_fund)
            if f.name in init_fund_names:
                bk.invest(f.allocation * at_start["personal"], 1.0, 0, new_money=True)
            p_fund_buckets[f.name] = bk
            p_fund_navs[f.name]    = 1.0

        # Aggregate personal buckets (for backward-compat totals)
        p_debt_agg   = FIFOBucket()
        p_equity_agg = FIFOBucket()
        p_other_agg  = FIFOBucket()
        p_debt_agg.invest(total_debt * at_start["personal"],     1.0, 0)
        p_equity_agg.invest(total_equity * at_start["personal"], 1.0, 0)
        p_other_agg.invest(total_other * at_start["personal"],   1.0, 0)
        p_nav_d = p_nav_e = p_nav_o = 1.0

        _log.debug(f"  Aggregate buckets invested: D={total_debt:.2f}  E={total_equity:.2f}  "
                    f"O={total_other:.2f}")
        _log.debug(f"  p_other_agg units after invest: {p_other_agg.current_value(1.0):.4f}")

        # ── HUF per-fund FIFO buckets ─────────────────────────────────────────
        # Per-fund NAVs are shared with personal (same funds, same compounding rate).
        # This ensures HUF follows the identical allocation, rebalancing, and
        # glide-path transitions as the personal corpus.
        h_fund_buckets: Dict[str, FolioSet] = {
            f.name: new_folio_set(state.accounts_per_fund) for f in all_active
        }
        if at_start["huf"]:
            for f in all_active:
                if f.name in init_fund_names:
                    h_fund_buckets[f.name].invest(
                        f.allocation * at_start["huf"], 1.0, 0, new_money=True)

        for buckets, purse in ((p_fund_buckets, "personal"),
                               (h_fund_buckets, "huf")) if now_held else ():
            buckets.update(now_held.buckets(purse, state.accounts_per_fund))

        # HUF aggregate buckets — kept for backward-compat with h_acc and
        # YearSummary fields (corpus_debt_huf etc.).  Rebuilt every April
        # from per-fund sums, exactly as done for personal.
        h_debt   = FIFOBucket()
        h_equity = FIFOBucket()
        h_other  = FIFOBucket()
        h_debt.invest(total_debt * at_start["huf"],     1.0, 0)
        h_equity.invest(total_equity * at_start["huf"], 1.0, 0)
        h_other.invest(total_other * at_start["huf"],   1.0, 0)
        h_nav_d  = h_nav_e = h_nav_o = 1.0

        # Track which FYs we have already rebalanced the HUF portfolio
        h_rebalanced_set:   set = set()

        # ── Accumulators ──────────────────────────────────────────────────────
        p_acc: Dict[int, dict] = {}
        h_acc: Dict[int, dict] = {}

        def acc_get(d, fy):
            if fy not in d:
                d[fy] = dict(gain_d=0.0, gain_e=0.0, gain_o=0.0,
                             wd_d=0.0, wd_e=0.0, wd_o=0.0,
                             corp_d=0.0, corp_e=0.0, corp_o=0.0)
            return d[fy]

        for loss in () if now_held else state.taxpayer.losses:
            a = acc_get(h_acc if loss.purse == "huf" else p_acc, 1)
            a["gain_d"] -= loss.short
            a["gain_e"] -= loss.long
        for acc, purse in ((p_acc, "personal"),
                           (h_acc, "huf")) if now_held else ():
            a = acc_get(acc, self._fy_year_for_month(now_held.month))
            for k, v in now_held.gains.get(purse, {}).items():
                a["gain_" + k] = v
            a["wd_d"] = now_held.drawn.get(purse, 0.0)

        def still_to_draw(purse, m, amount):
            """Of this month's amount, what has not been taken out yet."""
            if now_held and m == now_held.month:
                return max(0.0, amount - now_held.drawn_now.get(purse, 0.0))
            return amount

        p_rows: List[MonthlyRow] = []
        h_rows: List[MonthlyRow] = []

        pending:       Dict[int, dict] = {}
        pending_by_fy: Dict[int, dict] = {}
        # Track per-FY rebalancing gains separately so we can compute the
        # share of income tax attributable to chunk-boundary rebalancing.
        rebal_gains_by_fy:   Dict[int, dict] = {}  # personal: fy -> {d, e, o}
        h_rebal_gains_by_fy: Dict[int, dict] = {}  # HUF:      fy -> {d, e, o}

        # FD benchmark: corpus stays constant at the initial value.
        # Not a realistic assumption, but used as a simple benchmark.

        # Chunk-boundary rebalancing years
        rebalance_years = set(state.chunk_boundary_years())
        rebalanced_set: set = set()   # track which FYs we've already rebalanced
        if now_held and (
                self._calendar_date_for_month(now_held.month)[1] != 4
                or now_held.drawn_now.get("personal", 0.0) > 0):
            # What a tax year moves at its start is behind us
            done = self._fy_year_for_month(now_held.month)
            rebalanced_set.add(done)
            h_rebalanced_set.add(done)

        # Glide-path micro-rebalancing tracking
        gp = self.glide_path  # may be None
        # Safety: if there is only one allocation chunk (or none), any non-flat
        # glide path is stale (left over from a previous multi-chunk run).
        # Force it flat so the engine doesn't apply phantom rebalancing.
        if gp is not None and not gp.is_flat() and len(state.allocation_chunks) <= 1:
            gp = None
        # Accumulate RebalanceCost objects per FY for glide-path micro-rebalances
        glide_costs_by_fy: Dict[int, RebalanceCost] = {}
        # fund_types_map is already built above (line ~733) from all_active.
        # DO NOT re-declare here — it would wipe the correctly-built map.

        # NOTE on SWP-assisted rebalancing (Gemini suggestion #1):
        # After analysis, passing swp_cash_needed > 0 to the glide-path
        # rebalancer was found to cause zero monthly withdrawals during
        # transition years (the pre-raised cash eliminates monthly SWP).
        # The original design is correct: the monthly SWP loop naturally
        # drains retiring funds pro-rata, and the rebalancer only handles
        # weight shifts.  The two mechanisms work independently.

        # Run to 31 March of the final FY, plus one further FY so the final
        # year's tax -- paid the following April -- is still computed inside
        # the loop. The old 32*12 ran up to 23 months past the break.
        total_months = plan_months(state.investment_date, horizon) + 12
        prev_fy      = -1
        _topup_needed = 0.0   # personal shortfall to top up from HUF each month

        for m in range(now_held.month if now_held else 0, total_months):
            cy, cm = self._calendar_date_for_month(m)
            fy = self._fy_year_for_month(m)

            if fy > horizon + 1:
                break

            # ── FY boundary: compute prior FY's tax ───────────────────────────
            if fy != prev_fy and 1 <= prev_fy <= horizon:
                a = acc_get(p_acc, prev_fy)
                # assessable(), not taxable(): what a slab is applied to,
                # net of s.16(ia) and s.24(a).  taxable() is cash received.
                assessable_other = state.other_income(
                    "personal", prev_fy).assessable
                taxed, left = set_off(a)
                total_slab_income = assessable_other + taxed["d"]
                dc = state.get_debt_tax_chunk(prev_fy, "individual")
                ind_debt_tax = compute_slab_tax(total_slab_income, dc, "individual") if dc else 0.0
                ec = state.get_equity_tax_chunk(prev_fy, "individual")
                ind_eq_tax = compute_ltcg_individual(taxed["e"], ec) if ec else 0.0
                oc = state.get_other_tax_chunk(prev_fy, "individual")
                ind_other_tax = compute_ltcg_other_individual(taxed["o"], oc)
                ind_total = ind_debt_tax + ind_eq_tax + ind_other_tax

                fd_tax = self._fd_tax("personal", prev_fy)

                tax_saved = max(0.0, fd_tax - ind_total)
                # Tax there would be without any sale is not tax on the sales
                on_sales = dict(
                    debt=max(0.0, ind_debt_tax - (compute_slab_tax(
                        assessable_other, dc, "individual") if dc else 0.0)),
                    equity=ind_eq_tax, other=ind_other_tax)
                pending[prev_fy + 1]    = dict(ind_tax=ind_total, fd_tax=fd_tax, tax_saved=tax_saved)
                pending_by_fy[prev_fy]  = dict(ind_tax=ind_total, fd_tax=fd_tax, tax_saved=tax_saved,
                                               on_sales=on_sales)
                for acc, over in ((p_acc, left), (h_acc, set_off(
                        acc_get(h_acc, prev_fy))[1])):
                    for k, v in over.items():
                        if v:
                            acc_get(acc, fy)["gain_" + k] += v

            prev_fy = fy

            # ── Chunk-boundary rebalancing ────────────────────────────────────
            # When entering a new allocation chunk's first FY, rebalance the
            # per-fund buckets to match the new chunk's target allocations.
            # This models the real-world switchover (sell some debt, buy equity
            # or vice versa). Gains from the sell side are accumulated in the
            # PREVIOUS FY's tax accumulators (rebalancing happens at FY start).
            #
            # Phase 07. Fires in EVERY year of a transition window, not only
            # at the boundary -- that is the whole point: the turnover is
            # spread across years that each have tax-free headroom to spend,
            # instead of landing in one. Marking the FY means the hard-cut
            # block below is skipped, including at the boundary itself. With
            # no plan none of this can fire and that block is reached exactly
            # as before.
            #
            # A plan is AUTHORITATIVE. Where one exists the hard cut never
            # fires -- not even at a boundary no window happens to cover.
            # Letting it through would silently complete a transition the plan
            # deliberately did not budget for, which is the same failure as a
            # scheduler widening its own window to buy a nicer tax figure: the
            # constraint is breached and the report still says success.
            # A boundary the plan cannot fund leaves a residual, and a
            # residual is reported (METHODOLOGY §15.2), never quietly paid.
            _wins = []
            if self.transition_plan is not None and fy not in rebalanced_set:
                _wins = [w for w in self.transition_plan.windows
                         if w.lo <= fy <= w.hi]
                if _wins or fy in rebalance_years:
                    rebalanced_set.add(fy)
            for _w in () if yearly_harvest() else _wins:
                _slice_g = self._transition_slice(
                    fy, m, "personal", p_fund_buckets, p_fund_navs,
                    all_funds_map, acc_get(p_acc, fy), target_fy=_w.fy, lo=_w.lo,
                    budget=_w.instalments.get("personal", {}).get(fy, 0.0))
                if any(_slice_g.values()):
                    _rg = rebal_gains_by_fy.setdefault(
                        fy, {"d": 0.0, "e": 0.0, "o": 0.0})
                    for _k, _v in _slice_g.items():
                        _rg[_k] = _rg.get(_k, 0.0) + _v

            if fy in rebalance_years and fy not in rebalanced_set:
                rebalanced_set.add(fy)
                new_funds = state.get_funds_for_year(fy)
                new_active = [f for f in new_funds if f.allocation > 0]
                new_total = fsum(f.allocation for f in new_active)
                if new_total > 0:
                    # Current total corpus value
                    curr_total_val = fsum(
                        p_fund_buckets[f.name].current_value(p_fund_navs[f.name])
                        for f in new_active if f.name in p_fund_buckets
                    )
                    # Also include funds that were in the old chunk but NOT in new
                    old_chunk_fy = fy - 1
                    old_funds = state.get_funds_for_year(old_chunk_fy) if old_chunk_fy >= 1 else []
                    old_active_names = {f.name for f in old_funds if f.allocation > 0}
                    new_active_names = {f.name for f in new_active}
                    # Funds being removed (in old but not in new)
                    retiring_names = old_active_names - new_active_names
                    retiring_val = fsum(
                        p_fund_buckets[n].current_value(p_fund_navs[n])
                        for n in retiring_names if n in p_fund_buckets
                    )
                    curr_total_val += retiring_val

                    if curr_total_val > 0:
                        # Redeem retiring funds completely
                        rebal_gain_d = 0.0
                        rebal_gain_e = 0.0
                        rebal_gain_o = 0.0
                        for rn in retiring_names:
                            if rn not in p_fund_buckets:
                                continue
                            bk = p_fund_buckets[rn]
                            nav = p_fund_navs[rn]
                            val = bk.current_value(nav)
                            if val > 0.01:
                                pr, gn = bk.redeem(val, nav)
                                ftype = all_funds_map[rn].fund_type if rn in all_funds_map else "debt"
                                if ftype == "equity":
                                    rebal_gain_e += gn
                                elif ftype == "other":
                                    rebal_gain_o += gn
                                else:
                                    rebal_gain_d += gn

                        # For each new-chunk fund, compute target value and rebalance
                        for f in new_active:
                            target_val = curr_total_val * (f.allocation / new_total)
                            if f.name not in p_fund_buckets:
                                # New fund never seen — create bucket with fresh NAV
                                p_fund_buckets[f.name] = new_folio_set(
                                    state.accounts_per_fund)
                                p_fund_navs[f.name] = 1.0
                                # Register in all_funds_map so it gets per-fund growth
                                all_funds_map[f.name] = f
                            bk = p_fund_buckets[f.name]
                            nav = p_fund_navs[f.name]
                            curr_val = bk.current_value(nav)
                            diff = target_val - curr_val

                            if diff < -0.01:
                                # Over-allocated: redeem excess
                                pr, gn = bk.redeem(-diff, nav)
                                if f.fund_type == "equity":
                                    rebal_gain_e += gn
                                elif f.fund_type == "other":
                                    rebal_gain_o += gn
                                else:
                                    rebal_gain_d += gn
                            elif diff > 0.01:
                                # Under-allocated: invest the difference
                                bk.invest(diff, nav, m)

                        # Accumulate rebalancing gains into the current FY's tax
                        # (rebalancing occurs at start of FY, taxed in that FY)
                        a_rebal = acc_get(p_acc, fy)
                        a_rebal["gain_d"] += rebal_gain_d
                        a_rebal["gain_e"] += rebal_gain_e
                        a_rebal["gain_o"] += rebal_gain_o

                        # No extra units are sold for the tax on this: like
                        # all other tax, the solver draws it in the year's
                        # withdrawal. Selling here as well charged it twice.
                        rebal_gains_by_fy[fy] = dict(
                            d=rebal_gain_d, e=rebal_gain_e, o=rebal_gain_o)

                        # Sync aggregate buckets with per-fund reality.
                        # Use ALL funds (not just new_active) to capture any
                        # retiring funds still holding value.
                        agg_debt_val = fsum(
                            bk.current_value(p_fund_navs[fn])
                            for fn, bk in p_fund_buckets.items()
                            if fn in p_fund_navs
                            and all_funds_map.get(fn) is not None
                            and all_funds_map[fn].fund_type == "debt"
                        )
                        agg_eq_val = fsum(
                            bk.current_value(p_fund_navs[fn])
                            for fn, bk in p_fund_buckets.items()
                            if fn in p_fund_navs
                            and all_funds_map.get(fn) is not None
                            and all_funds_map[fn].fund_type == "equity"
                        )
                        agg_oth_val = fsum(
                            bk.current_value(p_fund_navs[fn])
                            for fn, bk in p_fund_buckets.items()
                            if fn in p_fund_navs
                            and all_funds_map.get(fn) is not None
                            and all_funds_map[fn].fund_type == "other"
                        )
                        # Reset aggregates to match
                        p_debt_agg   = FIFOBucket()
                        p_equity_agg = FIFOBucket()
                        p_other_agg  = FIFOBucket()
                        if agg_debt_val > 0:
                            p_debt_agg.invest(agg_debt_val, p_nav_d, m)
                        if agg_eq_val > 0:
                            p_equity_agg.invest(agg_eq_val, p_nav_e, m)
                        if agg_oth_val > 0:
                            p_other_agg.invest(agg_oth_val, p_nav_o, m)

            # ── Grow NAVs (per-fund and per-category rates) ────────────────
            safe_fy = min(fy, horizon)

            # Per-fund NAVs: each fund grows at its own CAGR (personal AND HUF share these)
            # What is held is valued today, when this month's orders are due:
            # the growth up to them is in it
            if not (now_held and m == now_held.month):
                for fname, fentry in all_funds_map.items():
                    p_fund_navs[fname] *= self._fund_monthly_factor(
                        fentry, safe_fy, m)

            # Aggregate NAVs: grow at category-weighted rates (for aggregate bucket display)
            mf_d = self._category_monthly_factor(safe_fy, "debt")
            mf_e = self._category_monthly_factor(safe_fy, "equity")
            mf_o = self._category_monthly_factor(safe_fy, "other")
            p_nav_d *= mf_d;  p_nav_e *= mf_e;  p_nav_o *= mf_o
            h_nav_d *= mf_d;  h_nav_e *= mf_e;  h_nav_o *= mf_o

            # ── New money, personal ───────────────────────────────────────────
            got = invest_inflow("personal", m, fy, p_fund_buckets)
            wf_p_this = got.get("total", 0.0 if m else opening["personal"])
            if got:
                p_debt_agg.invest(got["debt"],     p_nav_d, m)
                p_equity_agg.invest(got["equity"], p_nav_e, m)
                p_other_agg.invest(got["other"],   p_nav_o, m)

            # ── April tax event ───────────────────────────────────────────────
            # Reporting only: last year's liability, settled this April.
            ind_tax_this = fd_tax_this = 0.0
            if cm == 4 and fy >= 2:
                pend = pending.get(fy, {})
                if pend:
                    raw_ind_tax   = pend["ind_tax"]
                    fd_tax_this   = pend["fd_tax"]
                    # Nothing moves to the HUF: income on money you give it
                    # is taxed as yours (s.64(2)). The tax saving stays in the
                    # personal corpus, which is where the money already is —
                    # tax not paid is simply tax not withdrawn. tax_saved and
                    # fd_tax_benchmark survive as reported comparisons only.

                    # NOTHING IS REDEEMED HERE. The solver already draws the
                    # tax as part of the year's withdrawal: net cash is
                    # withdrawal + other income - tax. This block used to
                    # redeem the same tax from the corpus again, so every
                    # rupee of tax cost two.
                    ind_tax_this = raw_ind_tax

            # ── Annual aggregate sync (every April) ─────────────────────────
            # The per-fund buckets grow at each fund's own CAGR; the aggregate
            # buckets grow at the blended category rate.  Over several years
            # these diverge, producing step-jumps in annual summaries at
            # rebalancing boundaries.  Syncing every April keeps the aggregate
            # accurate and eliminates those jumps.
            #
            # Re-derived EVERY month, not just in April. The aggregates are
            # derived state -- all reported principal/gain come from the
            # per-fund buckets, and the aggregate redeems below are explicitly
            # labelled "keep aggregate buckets in sync". But the aggregates
            # grow at a blended per-category rate while the per-fund buckets
            # grow at each fund's own CAGR, so between annual syncs the two
            # views drifted apart (~0.24L/month in scenario 0, 190 of 349
            # months beyond a 0.1% tolerance) and snapped back each April.
            # Syncing monthly bounds the divergence to zero.
            if True:
                _agg_sync_d = fsum(
                    bk.current_value(p_fund_navs[fn])
                    for fn, bk in p_fund_buckets.items()
                    if fn in p_fund_navs
                    and all_funds_map.get(fn) is not None
                    and all_funds_map[fn].fund_type == "debt"
                )
                _agg_sync_e = fsum(
                    bk.current_value(p_fund_navs[fn])
                    for fn, bk in p_fund_buckets.items()
                    if fn in p_fund_navs
                    and all_funds_map.get(fn) is not None
                    and all_funds_map[fn].fund_type == "equity"
                )
                _agg_sync_o = fsum(
                    bk.current_value(p_fund_navs[fn])
                    for fn, bk in p_fund_buckets.items()
                    if fn in p_fund_navs
                    and all_funds_map.get(fn) is not None
                    and all_funds_map[fn].fund_type == "other"
                )
                p_debt_agg   = FIFOBucket(); p_debt_agg.invest(_agg_sync_d,   p_nav_d, m)
                p_equity_agg = FIFOBucket(); p_equity_agg.invest(_agg_sync_e, p_nav_e, m)
                p_other_agg  = FIFOBucket(); p_other_agg.invest(_agg_sync_o,  p_nav_o, m)

            # ── Personal corpus snapshot ──────────────────────────────────────
            p_cd_s = p_debt_agg.current_value(p_nav_d)
            p_ce_s = p_equity_agg.current_value(p_nav_e)
            p_co_s = p_other_agg.current_value(p_nav_o)

            if m <= 1:
                _log.debug(f"  Month {m}: corpus snapshot D={p_cd_s:.2f}  E={p_ce_s:.2f}  O={p_co_s:.2f}"
                            f"  (nav_d={p_nav_d:.6f} nav_e={p_nav_e:.6f} nav_o={p_nav_o:.6f})")

            # ── Personal SWP withdrawal ───────────────────────────────────────
            wd_d = wd_e = wd_o = 0.0
            prin_d = gain_d = prin_e = gain_e = prin_o = gain_o = 0.0
            fund_details: List[FundWithdrawalDetail] = []

            if fy <= horizon:
                # The GROSS amount to withdraw. Since Phase B,
                # state.annual_requirements is a NET target -- cash the plan
                # must leave in hand -- and the schedule that delivers it is
                # solved outside the engine and passed in. With no schedule
                # the engine reads the requirement as gross, which is what it
                # did before Phase B.
                req_annual  = (self.gross_schedule.get(fy, 0.0)
                               if self.gross_schedule is not None
                               else state.get_requirement(fy))
                req_monthly = still_to_draw("personal", m, req_annual / 12)

                # Use ALL funds with non-zero bucket value (not just current chunk).
                # During glide-path transitions, retiring chunk funds still hold
                # value; including them lets the monthly SWP drain them naturally.
                _all_fy_funds = [
                    f for f in all_active
                    if p_fund_buckets.get(f.name) is not None
                    and p_fund_buckets[f.name].current_value(p_fund_navs.get(f.name, 1.0)) > DUST
                ]

                net_monthly_req = req_monthly

                # ── Bounded Smart Withdrawal (per-fund waterfall) ─────────
                # After month 18, use the waterfall to preferentially sell
                # overweighted high-return funds, capping effective return
                # drift at +0.15%.  Before month 18, use static allocation
                # ratios (corpus too young for meaningful drift).
                CORPUS_SPLIT_START = config.smart_withdrawal_start_month
                p_total_corpus = p_cd_s + p_ce_s + p_co_s

                if (m >= CORPUS_SPLIT_START or yearly_harvest()) \
                        and p_total_corpus > 0:
                    # Build per-fund value and return maps
                    _fv = {}   # fund_name → current value
                    _fr = {}   # fund_name → annual return
                    for f in _all_fy_funds:
                        nav_f = p_fund_navs.get(f.name, 1.0)
                        _fv[f.name] = p_fund_buckets[f.name].current_value(nav_f)
                        _fr[f.name] = self._fund_annual_return(f, fy, m)

                    # Target weights: glide path if available, else allocation ratios
                    if gp is not None and not gp.is_flat():
                        _tw = gp.weights_for_year(fy)
                    else:
                        # Derive from allocation chunk fund allocations
                        fy_funds_alloc = state.get_funds_for_year(fy)
                        _alloc_total = fsum(f.allocation for f in fy_funds_alloc
                                           if f.allocation > 0)
                        if _alloc_total > 0:
                            _tw = {f.name: f.allocation / _alloc_total
                                   for f in fy_funds_alloc if f.allocation > 0}
                        else:
                            _tw = {fn: v / p_total_corpus for fn, v in _fv.items()}

                    # Compute per-fund withdrawal amounts via waterfall
                    if yearly_harvest():
                        _wd_map = self._least_gain_withdrawal(
                            net_monthly_req, p_fund_buckets, p_fund_navs,
                            fund_types_map, self._equity_room(
                                "individual", fy, acc_get(p_acc, fy)), m)
                    else:
                        _wd_map = self._compute_smart_withdrawal(
                            fund_values=_fv,
                            fund_returns=_fr,
                            target_weights=_tw,
                            withdrawal_amt=net_monthly_req,
                            entity="personal",
                        )

                    # Execute redemptions per fund
                    for f in _all_fy_funds:
                        amt_f = _wd_map.get(f.name, 0.0)
                        if amt_f < DUST:
                            continue
                        nav_f  = p_fund_navs[f.name]
                        bk     = p_fund_buckets[f.name]
                        corp_s = bk.current_value(nav_f)
                        pr_f, gn_f = bk.redeem(amt_f, nav_f)
                        corp_e_f   = bk.current_value(nav_f)
                        wd_f_total = pr_f + gn_f
                        if f.fund_type == "debt":
                            prin_d += pr_f; gain_d += gn_f; wd_d += wd_f_total
                        elif f.fund_type == "equity":
                            prin_e += pr_f; gain_e += gn_f; wd_e += wd_f_total
                        else:
                            prin_o += pr_f; gain_o += gn_f; wd_o += wd_f_total
                        fund_details.append(FundWithdrawalDetail(
                            fund_name=f.name, fund_type=f.fund_type,
                            corpus_start=corp_s, withdrawal=wd_f_total,
                            principal=pr_f, gain=gn_f, corpus_end=corp_e_f))

                    # Keep aggregate buckets in sync
                    if wd_d > DUST:
                        p_debt_agg.redeem(wd_d, p_nav_d)
                    if wd_e > DUST:
                        p_equity_agg.redeem(wd_e, p_nav_e)
                    if wd_o > DUST:
                        p_other_agg.redeem(wd_o, p_nav_o)

                else:
                    # Before month 18: use static allocation ratios
                    fy_funds_alloc = state.get_funds_for_year(fy)
                    _td = fsum(f.allocation for f in fy_funds_alloc if f.fund_type == "debt")
                    _te = fsum(f.allocation for f in fy_funds_alloc if f.fund_type == "equity")
                    _to = fsum(f.allocation for f in fy_funds_alloc if f.fund_type == "other")
                    _tt = _td + _te + _to
                    split_d = (_td / _tt) if _tt > 0 else state.get_split(fy)
                    split_e = (_te / _tt) if _tt > 0 else (1 - state.get_split(fy))
                    split_o = (_to / _tt) if _tt > 0 else 0.0

                    debt_funds   = [f for f in _all_fy_funds if f.fund_type == "debt"]
                    equity_funds = [f for f in _all_fy_funds if f.fund_type == "equity"]
                    other_funds  = [f for f in _all_fy_funds if f.fund_type == "other"]

                    # Redeem from each debt fund pro-rata
                    _live_debt_corpus = fsum(
                        p_fund_buckets[f.name].current_value(p_fund_navs[f.name])
                        for f in debt_funds)
                    if debt_funds and _live_debt_corpus > 0:
                        debt_corpus = _live_debt_corpus
                        debt_target = net_monthly_req * split_d
                        for f in debt_funds:
                            nav_f  = p_fund_navs[f.name]
                            bk     = p_fund_buckets[f.name]
                            corp_s = bk.current_value(nav_f)
                            share  = (corp_s / debt_corpus) if debt_corpus > 0 else 0
                            amt_f  = debt_target * share
                            pr_f, gn_f = bk.redeem(amt_f, nav_f)
                            corp_e_f   = bk.current_value(nav_f)
                            wd_f_total = pr_f + gn_f
                            prin_d    += pr_f;  gain_d += gn_f
                            wd_d      += wd_f_total
                            fund_details.append(FundWithdrawalDetail(
                                fund_name=f.name, fund_type="debt",
                                corpus_start=corp_s, withdrawal=wd_f_total,
                                principal=pr_f, gain=gn_f, corpus_end=corp_e_f))
                        p_debt_agg.redeem(debt_target, p_nav_d)

                    # Redeem from each equity fund pro-rata
                    _live_equity_corpus = fsum(
                        p_fund_buckets[f.name].current_value(p_fund_navs[f.name])
                        for f in equity_funds)
                    if equity_funds and _live_equity_corpus > 0:
                        eq_corpus = _live_equity_corpus
                        eq_target = net_monthly_req * split_e
                        for f in equity_funds:
                            nav_f  = p_fund_navs[f.name]
                            bk     = p_fund_buckets[f.name]
                            corp_s = bk.current_value(nav_f)
                            share  = (corp_s / eq_corpus) if eq_corpus > 0 else 0
                            amt_f  = eq_target * share
                            pr_f, gn_f = bk.redeem(amt_f, nav_f)
                            corp_e_f   = bk.current_value(nav_f)
                            wd_f_total = pr_f + gn_f
                            prin_e    += pr_f;  gain_e += gn_f
                            wd_e      += wd_f_total
                            fund_details.append(FundWithdrawalDetail(
                                fund_name=f.name, fund_type="equity",
                                corpus_start=corp_s, withdrawal=wd_f_total,
                                principal=pr_f, gain=gn_f, corpus_end=corp_e_f))
                        p_equity_agg.redeem(eq_target, p_nav_e)

                    # Redeem from each 'other' fund pro-rata
                    _live_other_corpus = fsum(
                        p_fund_buckets[f.name].current_value(p_fund_navs[f.name])
                        for f in other_funds)
                    if other_funds and _live_other_corpus > 0:
                        oth_corpus = _live_other_corpus
                        oth_target = net_monthly_req * split_o
                        for f in other_funds:
                            nav_f  = p_fund_navs[f.name]
                            bk     = p_fund_buckets[f.name]
                            corp_s = bk.current_value(nav_f)
                            share  = (corp_s / oth_corpus) if oth_corpus > 0 else 0
                            amt_f  = oth_target * share
                            pr_f, gn_f = bk.redeem(amt_f, nav_f)
                            corp_e_f   = bk.current_value(nav_f)
                            wd_f_total = pr_f + gn_f
                            prin_o    += pr_f;  gain_o += gn_f
                            wd_o      += wd_f_total
                            fund_details.append(FundWithdrawalDetail(
                                fund_name=f.name, fund_type="other",
                                corpus_start=corp_s, withdrawal=wd_f_total,
                                principal=pr_f, gain=gn_f, corpus_end=corp_e_f))
                        p_other_agg.redeem(oth_target, p_nav_o)

            p_cd_e = p_debt_agg.current_value(p_nav_d)
            p_ce_e = p_equity_agg.current_value(p_nav_e)
            p_co_e = p_other_agg.current_value(p_nav_o)

            # ── Personal shortfall: topped up from HUF below ──────────────────
            # If the personal corpus was insufficient for the full monthly
            # requirement, record the gap so the HUF withdrawal block can fund it.
            # _topup_needed is consumed inside the HUF WD section below.
            if fy <= horizon:
                _personal_actual = wd_d + wd_e + wd_o
                _topup_needed    = max(0.0, req_monthly - _personal_actual - 1e-6)
            else:
                _topup_needed = 0.0

            a = acc_get(p_acc, fy)
            a["gain_d"] += gain_d;  a["gain_e"] += gain_e;  a["gain_o"] += gain_o
            a["wd_d"]   += wd_d;    a["wd_e"]   += wd_e;    a["wd_o"]   += wd_o
            a["corp_d"]  = p_cd_e;  a["corp_e"]  = p_ce_e;  a["corp_o"]  = p_co_e
            # topup_from_huf added to p_acc below, after HUF top-up executes

            # ── Tax-free LTCG harvesting (March of each FY) ──────────────
            if cm == 3 and 1 <= fy <= horizon and yearly_harvest():
                self._harvest_purse("personal", fy, m, a, fund_types_map,
                                    p_fund_buckets, p_fund_navs)
                # The trades moved money between types
                p_cd_e, p_ce_e, p_co_e = _by_type(p_fund_buckets, p_fund_navs,
                                                  fund_types_map)
                a["corp_d"], a["corp_e"], a["corp_o"] = p_cd_e, p_ce_e, p_co_e
            elif cm == 3 and 1 <= fy <= horizon:
                harvest_total = self._execute_ltcg_harvest(
                    state, fy, m, a, fund_types_map, p_fund_buckets, p_fund_navs, _log)

            p_rows.append(MonthlyRow(
                month_idx=m, calendar_month=cm, calendar_year=cy, fy_year=fy,
                corpus_debt_start=p_cd_s, corpus_equity_start=p_ce_s,
                corpus_other_start=p_co_s,
                wd_debt=wd_d, wd_equity=wd_e, wd_other=wd_o,
                principal_debt=prin_d, gain_debt=gain_d,
                principal_equity=prin_e, gain_equity=gain_e,
                principal_other=prin_o, gain_other=gain_o,
                corpus_debt_end=p_cd_e, corpus_equity_end=p_ce_e,
                corpus_other_end=p_co_e,
                windfall_personal=wf_p_this,
                ind_tax_paid=ind_tax_this,
                fd_tax_paid=fd_tax_this,
                fund_withdrawals=fund_details,
                sales=_month_sales(p_fund_buckets, all_funds_map, fund_details),
                buys=_month_buys(p_fund_buckets, all_funds_map),
                trades=_month_trades("personal", p_fund_buckets, all_funds_map),
            ))

            # ══════════════════════════════════════════════════════════════════
            # HUF simulation — per-fund buckets, same allocation and rebalancing
            # as the personal corpus.
            # ══════════════════════════════════════════════════════════════════

            # ── HUF chunk-boundary rebalancing ───────────────────────────────
            # Mirror the personal chunk-boundary rebalancing exactly.
            #
            # Phase 07, same shape as the personal site: the plan is
            # authoritative, so where one exists the hard cut never fires and
            # every window year moves an instalment. Without this the HUF
            # would keep dumping its whole turnover at the boundary while the
            # personal purse spread its own -- half a mechanism, and invisible
            # to any test reading only `rebalance_personal`.
            #
            # `p_fund_navs` is correct here: NAVs are shared across purses,
            # only the buckets differ. The HUF's own tax bands make its budget
            # a separate line in the plan, which is why headroom is not
            # fungible between the two.
            _wins_h = []
            if self.transition_plan is not None and fy not in h_rebalanced_set:
                _wins_h = [w for w in self.transition_plan.windows
                           if w.lo <= fy <= w.hi]
                if _wins_h or fy in rebalance_years:
                    h_rebalanced_set.add(fy)
            for _w_h in () if yearly_harvest() else _wins_h:
                _slice_h = self._transition_slice(
                    fy, m, "huf", h_fund_buckets, p_fund_navs,
                    all_funds_map, acc_get(h_acc, fy), target_fy=_w_h.fy, lo=_w_h.lo,
                    budget=_w_h.instalments.get("huf", {}).get(fy, 0.0))
                if any(_slice_h.values()):
                    _rgh = h_rebal_gains_by_fy.setdefault(
                        fy, {"d": 0.0, "e": 0.0, "o": 0.0})
                    for _k, _v in _slice_h.items():
                        _rgh[_k] = _rgh.get(_k, 0.0) + _v

            if fy in rebalance_years and fy not in h_rebalanced_set:
                h_rebalanced_set.add(fy)
                new_funds = state.get_funds_for_year(fy)
                new_active_h = [f for f in new_funds if f.allocation > 0]
                new_total_h  = fsum(f.allocation for f in new_active_h)
                if new_total_h > 0:
                    old_chunk_fy_h = fy - 1
                    old_funds_h    = state.get_funds_for_year(old_chunk_fy_h) if old_chunk_fy_h >= 1 else []
                    old_names_h    = {f.name for f in old_funds_h if f.allocation > 0}
                    new_names_h    = {f.name for f in new_active_h}
                    retiring_h     = old_names_h - new_names_h

                    curr_total_h = fsum(
                        h_fund_buckets[f.name].current_value(p_fund_navs[f.name])
                        for f in new_active_h if f.name in h_fund_buckets
                    )
                    curr_total_h += fsum(
                        h_fund_buckets[n].current_value(p_fund_navs[n])
                        for n in retiring_h if n in h_fund_buckets
                    )

                    if curr_total_h > 0.01:
                        h_rebal_gd = h_rebal_ge = h_rebal_go = 0.0
                        for rn in retiring_h:
                            if rn not in h_fund_buckets:
                                continue
                            bk  = h_fund_buckets[rn]
                            nav = p_fund_navs[rn]
                            val = bk.current_value(nav)
                            if val > 0.01:
                                pr, gn = bk.redeem(val, nav)
                                ftype  = all_funds_map[rn].fund_type if rn in all_funds_map else "debt"
                                if ftype == "equity":   h_rebal_ge += gn
                                elif ftype == "other":  h_rebal_go += gn
                                else:                   h_rebal_gd += gn

                        for f in new_active_h:
                            target_val = curr_total_h * (f.allocation / new_total_h)
                            if f.name not in h_fund_buckets:
                                h_fund_buckets[f.name] = new_folio_set(
                                    state.accounts_per_fund)
                                all_funds_map.setdefault(f.name, f)
                            bk        = h_fund_buckets[f.name]
                            nav       = p_fund_navs.get(f.name, 1.0)
                            curr_val  = bk.current_value(nav)
                            diff      = target_val - curr_val
                            if diff < -0.01:
                                pr, gn = bk.redeem(-diff, nav)
                                if f.fund_type == "equity":   h_rebal_ge += gn
                                elif f.fund_type == "other":  h_rebal_go += gn
                                else:                         h_rebal_gd += gn
                            elif diff > 0.01:
                                bk.invest(diff, nav, m)

                        a_h_rebal = acc_get(h_acc, fy)
                        a_h_rebal["gain_d"] += h_rebal_gd
                        a_h_rebal["gain_e"] += h_rebal_ge
                        a_h_rebal["gain_o"] += h_rebal_go
                        # Record HUF rebalancing gains for tax attribution
                        existing_h = h_rebal_gains_by_fy.get(fy, {})
                        h_rebal_gains_by_fy[fy] = {
                            'd': existing_h.get('d', 0.0) + h_rebal_gd,
                            'e': existing_h.get('e', 0.0) + h_rebal_ge,
                            'o': existing_h.get('o', 0.0) + h_rebal_go,
                        }

                        # Sync HUF aggregate buckets after rebalancing
                        _h_agg_d = fsum(
                            h_fund_buckets[fn].current_value(p_fund_navs[fn])
                            for fn in h_fund_buckets
                            if fn in p_fund_navs and all_funds_map.get(fn) is not None
                            and all_funds_map[fn].fund_type == "debt"
                        )
                        _h_agg_e = fsum(
                            h_fund_buckets[fn].current_value(p_fund_navs[fn])
                            for fn in h_fund_buckets
                            if fn in p_fund_navs and all_funds_map.get(fn) is not None
                            and all_funds_map[fn].fund_type == "equity"
                        )
                        _h_agg_o = fsum(
                            h_fund_buckets[fn].current_value(p_fund_navs[fn])
                            for fn in h_fund_buckets
                            if fn in p_fund_navs and all_funds_map.get(fn) is not None
                            and all_funds_map[fn].fund_type == "other"
                        )
                        h_debt   = FIFOBucket(); h_debt.invest(_h_agg_d,   h_nav_d, m)
                        h_equity = FIFOBucket(); h_equity.invest(_h_agg_e, h_nav_e, m)
                        h_other  = FIFOBucket(); h_other.invest(_h_agg_o,  h_nav_o, m)

            # ── New money, HUF ────────────────────────────────────────────────
            got = invest_inflow("huf", m, fy, h_fund_buckets)
            wf_h_this = got.get("total", 0.0 if m else opening["huf"])
            if got:
                h_debt.invest(got["debt"],     h_nav_d, m)
                h_equity.invest(got["equity"], h_nav_e, m)
                h_other.invest(got["other"],   h_nav_o, m)

            # ── HUF aggregate sync (EVERY month, not just April) ──────────────
            #
            # Issue #4. Mirrors the personal fix. The aggregates are derived
            # state: h_fund_buckets is the source of truth. Two things pushed
            # the two views apart between annual syncs --
            #
            #   1. the aggregates grow at a blended per-category rate while the
            #      per-fund buckets grow at each fund's own CAGR;
            #   2. inflows above are invested per-fund at fund-allocation
            #      weights but into the aggregates at the policy split, which
            #      are not the same weighting.
            #
            # Scenario 0: 217 diverging full-snapshot months, worst 4.3194L.
            # Re-deriving monthly bounds divergence to zero. Safe because the
            # inflow reaches h_fund_buckets above, so nothing is discarded.
            if True:
                _h_sync_d = fsum(
                    h_fund_buckets[fn].current_value(p_fund_navs[fn])
                    for fn in h_fund_buckets
                    if fn in p_fund_navs and all_funds_map.get(fn) is not None
                    and all_funds_map[fn].fund_type == "debt"
                )
                _h_sync_e = fsum(
                    h_fund_buckets[fn].current_value(p_fund_navs[fn])
                    for fn in h_fund_buckets
                    if fn in p_fund_navs and all_funds_map.get(fn) is not None
                    and all_funds_map[fn].fund_type == "equity"
                )
                _h_sync_o = fsum(
                    h_fund_buckets[fn].current_value(p_fund_navs[fn])
                    for fn in h_fund_buckets
                    if fn in p_fund_navs and all_funds_map.get(fn) is not None
                    and all_funds_map[fn].fund_type == "other"
                )
                h_debt   = FIFOBucket(); h_debt.invest(_h_sync_d,   h_nav_d, m)
                h_equity = FIFOBucket(); h_equity.invest(_h_sync_e, h_nav_e, m)
                h_other  = FIFOBucket(); h_other.invest(_h_sync_o,  h_nav_o, m)

            h_cd_s = h_debt.current_value(h_nav_d)
            h_ce_s = h_equity.current_value(h_nav_e)
            h_co_s = h_other.current_value(h_nav_o)

            # ── HUF SWP withdrawal + personal shortfall top-up ───────────────
            h_wd_d = h_wd_e = h_wd_o = 0.0
            h_prin_d = h_gain_d = h_prin_e = h_gain_e = h_prin_o = h_gain_o = 0.0
            h_topup_this = 0.0   # amount topped up to personal this month
            h_fund_details: List[FundWithdrawalDetail] = []
            if fy <= horizon:
                huf_req = still_to_draw("huf", m, self._huf_annual_wd(
                    fy, h_fund_buckets, p_fund_navs, horizon) / 12)
                # Add any personal shortfall (personal corpus insufficient).
                # _topup_needed is zero unless the personal SWP block raised less
                # than req_monthly this month.
                huf_total_req = huf_req + _topup_needed
                if huf_total_req > DUST:
                    h_total = h_cd_s + h_ce_s + h_co_s
                    if h_total > 0.01:
                        # Build per-fund value / target-weight maps for HUF
                        _h_all_funds = [
                            f for f in all_active
                            if h_fund_buckets.get(f.name) is not None
                            and h_fund_buckets[f.name].current_value(
                                p_fund_navs.get(f.name, 1.0)) > DUST
                        ]
                        _hfv = {f.name: h_fund_buckets[f.name].current_value(
                                    p_fund_navs.get(f.name, 1.0))
                                for f in _h_all_funds}
                        _hfr = {f.name: self._fund_annual_return(f, fy, m)
                                for f in _h_all_funds}
                        # Target weights: glide path or chunk allocations
                        if gp is not None and not gp.is_flat():
                            _htw = gp.weights_for_year(fy)
                        else:
                            fy_funds_tw   = state.get_funds_for_year(fy)
                            _alloc_tw_tot = fsum(f.allocation for f in fy_funds_tw
                                                if f.allocation > 0)
                            _htw = ({f.name: f.allocation / _alloc_tw_tot
                                     for f in fy_funds_tw if f.allocation > 0}
                                    if _alloc_tw_tot > 0
                                    else {fn: v / h_total for fn, v in _hfv.items()})

                        if yearly_harvest():
                            _hwd_map = self._least_gain_withdrawal(
                                min(huf_total_req, h_total), h_fund_buckets,
                                p_fund_navs, fund_types_map,
                                self._equity_room("huf", fy,
                                                  acc_get(h_acc, fy)), m)
                        else:
                            _hwd_map = self._compute_smart_withdrawal(
                                fund_values=_hfv, fund_returns=_hfr,
                                target_weights=_htw,
                                withdrawal_amt=huf_total_req, entity="huf")

                        for f in _h_all_funds:
                            amt_hf = _hwd_map.get(f.name, 0.0)
                            if amt_hf < DUST:
                                continue
                            nav_hf = p_fund_navs.get(f.name, 1.0)
                            corp_s_hf = h_fund_buckets[f.name].current_value(nav_hf)
                            pr_hf, gn_hf = h_fund_buckets[f.name].redeem(amt_hf, nav_hf)
                            corp_e_hf = h_fund_buckets[f.name].current_value(nav_hf)
                            wd_hf = pr_hf + gn_hf
                            if f.fund_type == "equity":
                                h_prin_e += pr_hf; h_gain_e += gn_hf; h_wd_e += wd_hf
                            elif f.fund_type == "other":
                                h_prin_o += pr_hf; h_gain_o += gn_hf; h_wd_o += wd_hf
                            else:
                                h_prin_d += pr_hf; h_gain_d += gn_hf; h_wd_d += wd_hf
                            h_fund_details.append(FundWithdrawalDetail(
                                fund_name=f.name, fund_type=f.fund_type,
                                corpus_start=corp_s_hf, withdrawal=wd_hf,
                                principal=pr_hf, gain=gn_hf,
                                corpus_end=corp_e_hf))

                        # Keep aggregate buckets in sync after redemptions
                        total_h_wd = h_wd_d + h_wd_e + h_wd_o
                        # Actual topup delivered (capped by what HUF could raise)
                        h_topup_this = min(_topup_needed,
                                           max(0.0, total_h_wd - huf_req))
                        if h_wd_d > DUST: h_debt.redeem(h_wd_d,   h_nav_d)
                        if h_wd_e > DUST: h_equity.redeem(h_wd_e, h_nav_e)
                        if h_wd_o > DUST: h_other.redeem(h_wd_o,  h_nav_o)

            h_cd_e = h_debt.current_value(h_nav_d)
            h_ce_e = h_equity.current_value(h_nav_e)
            h_co_e = h_other.current_value(h_nav_o)

            ha = acc_get(h_acc, fy)
            ha["gain_d"] += h_gain_d;  ha["gain_e"] += h_gain_e;  ha["gain_o"] += h_gain_o
            ha["wd_d"]   += h_wd_d;    ha["wd_e"]   += h_wd_e;    ha["wd_o"]   += h_wd_o
            ha["corp_d"]  = h_cd_e;    ha["corp_e"]  = h_ce_e;    ha["corp_o"]  = h_co_e

            # ── Book HUF top-up as personal income ────────────────────────────
            # The top-up amount was withdrawn from the HUF corpus; it now arrives
            # in the personal portfolio as additional monthly cash income.
            # We record it in p_acc["topup_from_huf"] so net_cash_personal includes it.
            # gains can be excluded from HUF's own SWP tax. Phase 3 deducts the
            # full HUF tax, so that exclusion has gone; the topup gain split is
            # kept because it is still reported.
            if h_topup_this > DUST:
                a_p = acc_get(p_acc, fy)
                a_p["topup_from_huf"] = a_p.get("topup_from_huf", 0.0) + h_topup_this
                # Attribute topup's share of gains to a separate bucket for exclusion
                _total_h_wd_this = h_wd_d + h_wd_e + h_wd_o
                if _total_h_wd_this > 1e-6:
                    _topup_frac = min(1.0, h_topup_this / _total_h_wd_this)
                    ha_this = acc_get(h_acc, fy)
                    ha_this["topup_gain_d"] = ha_this.get("topup_gain_d", 0.0) + h_gain_d * _topup_frac
                    ha_this["topup_gain_e"] = ha_this.get("topup_gain_e", 0.0) + h_gain_e * _topup_frac
                    ha_this["topup_gain_o"] = ha_this.get("topup_gain_o", 0.0) + h_gain_o * _topup_frac

            if cm == 3 and 1 <= fy <= horizon and yearly_harvest():
                self._harvest_purse("huf", fy, m, ha, fund_types_map,
                                    h_fund_buckets, p_fund_navs)
                h_cd_e, h_ce_e, h_co_e = _by_type(h_fund_buckets, p_fund_navs,
                                                  fund_types_map)
                ha["corp_d"], ha["corp_e"], ha["corp_o"] = h_cd_e, h_ce_e, h_co_e

            h_rows.append(MonthlyRow(
                month_idx=m, calendar_month=cm, calendar_year=cy, fy_year=fy,
                corpus_debt_start=h_cd_s, corpus_equity_start=h_ce_s,
                corpus_other_start=h_co_s,
                wd_debt=h_wd_d, wd_equity=h_wd_e, wd_other=h_wd_o,
                principal_debt=h_prin_d, gain_debt=h_gain_d,
                principal_equity=h_prin_e, gain_equity=h_gain_e,
                principal_other=h_prin_o, gain_other=h_gain_o,
                corpus_debt_end=h_cd_e, corpus_equity_end=h_ce_e,
                corpus_other_end=h_co_e,
                windfall_huf=wf_h_this,
                fund_withdrawals=h_fund_details,
                sales=_month_sales(h_fund_buckets, all_funds_map, h_fund_details),
                buys=_month_buys(h_fund_buckets, all_funds_map),
                trades=_month_trades("huf", h_fund_buckets, all_funds_map),
            ))

        # ── Filter ────────────────────────────────────────────────────────────
        p_rows = [r for r in p_rows if r.fy_year <= horizon]
        h_rows = [r for r in h_rows if r.fy_year <= horizon]

        # ── Yearly summaries ──────────────────────────────────────────────────
        yearly = self._build_yearly_summaries(
            p_acc, h_acc, pending_by_fy, rebal_gains_by_fy,
            h_rebal_gains_by_fy, glide_costs_by_fy, acc_get,
        )
        self._attach_sales(yearly, p_rows, h_rows)

        # ── Realised-gain ledger, for measurement only ────────────────────────
        # `p_acc`/`h_acc` carry gain_d/gain_e/gain_o per FY and are the only
        # record of how much of each year's tax-free headroom the ordinary
        # withdrawal has already consumed. They were locals, so every probe
        # that needed them had to re-derive them and none could -- which is
        # half of why the §14 harness was rebuilt three times (§20.3).
        #
        # Phase 07 sizes its transition windows against headroom NET of the
        # withdrawal's own gain (Part I §5.3: cash first, transition second).
        # Sizing against gross headroom would over-commit the window, which is
        # the B1d-ii shape -- a scheduler reporting success while breaching the
        # constraint it exists to satisfy.
        #
        # Written after every computation is complete and read by nothing on
        # the live path, so no snapshot can move. Deliberately a snapshot copy,
        # not a live reference, so a caller cannot mutate engine state.
        self.gain_ledger = {
            "personal": {fy: dict(a) for fy, a in p_acc.items()},
            "huf":      {fy: dict(a) for fy, a in h_acc.items()},
            "rebalance_personal": {fy: dict(g)
                                   for fy, g in rebal_gains_by_fy.items()},
            "rebalance_huf": {fy: dict(g)
                              for fy, g in h_rebal_gains_by_fy.items()},
        }

        h_yearly = yearly   # same combined YearSummary list; named separately for clarity
        return p_rows, yearly, h_rows, h_yearly

    # ── Extracted from run(): LTCG harvesting ───────────────────────────

    @staticmethod
    def _attach_sales(yearly, p_rows, h_rows) -> None:
        """Each year's sales and purchases, and each month's share of the tax on them.

        Tax is worked out on a whole year, so a month carries the share that
        its gains are of the year's gains of the same kind.
        """
        for purse, rows in (("personal", p_rows), ("huf", h_rows)):
            months: Dict[int, List[MonthlyRow]] = {}
            if rows:
                used = {t.account for r in rows for t in r.trades}
                rows[0].accounts = [
                    a for a in (account_name(purse, f"F{i}")
                                for i in range(1, MAX_ACCOUNTS + 1))
                    if a in used]
            for r in rows:
                months.setdefault(r.fy_year, []).append(r)
            for y in yearly:
                mine = months.get(y.year, [])
                y.sales[purse] = _add_up([s for r in mine for s in r.sales])
                y.buys[purse] = _add_up_buys([b for r in mine for b in r.buys])
                y.trades[purse] = _add_up_trades(
                    [t for r in mine for t in r.trades])
                y.accounts[purse] = [a for r in mine for a in r.accounts]
                for kind, tax in y.sales_tax.get(purse, {}).items():
                    gains = [max(0.0, fsum(s.gain for s in r.sales
                                           if s.fund_type == kind))
                             for r in mine]
                    total = fsum(gains)
                    for r, g in zip(mine, gains):
                        r.sales_tax[kind] = tax * g / total if total else 0.0

    def _equity_room(self, entity: str, fy: int, acc: dict) -> float:
        ec = self.state.get_equity_tax_chunk(fy, entity)
        return max(0.0, (ec.exempt_limit if ec else 0.0) 
                   - gain_so_far(acc)["e"])

    def _mix_ahead(self, fy: int):
        """Shares to buy in during `fy`, and the funds of the year they are
        for.

        Next year's allocation. In the years a transition plan gives to a
        change of period, next year's step on the way to it.
        """
        horizon = self.state.horizon
        ahead = [w for w in (self.transition_plan.windows
                             if self.transition_plan else ())
                 if w.lo <= fy <= w.hi and w.fy > fy]
        now, then = ({f.name: f for f in self.state.get_funds_for_year(y)
                      if f.allocation > 0}
                     for y in (fy, min([w.fy for w in ahead]
                                       or [min(fy + 1, horizon)])))
        weights = normalise({n: f.allocation for n, f in then.items()})
        if ahead:
            w = min(ahead, key=lambda x: x.fy)
            weights = glide({n: f.allocation for n, f in now.items()},
                            weights, fy + 1, w.lo, w.fy)
        return weights, then

    def _harvest_purse(self, purse: str, fy: int, m: int, acc: dict,
                       fund_types: Dict[str, str], buckets, navs) -> None:
        """Use up what is left of the year's tax-free gains, each March.

        Equity first, inside its own exemption, then debt inside the slab
        limit: s.87A for the individual, the nil slab for the HUF.

        Equity and other gains are taken off the slab limit too. For the
        individual that is the cautious reading of s.87A, where total income
        decides whether the rebate is due; for the HUF, gains above the
        exemption use the nil slab. Runs after the year's withdrawals, which
        come first, and does the work of the transition windows itself.
        """
        entity = "individual" if purse == "personal" else "huf"
        dc = self.state.get_debt_tax_chunk(fy, entity)
        ec = self.state.get_equity_tax_chunk(fy, entity)
        assessable = self.state.other_income(purse, fy).assessable
        months = config.stcg_holding_months
        exempt = ec.exempt_limit if ec else 0.0

        def slab_room():
            g = gain_so_far(acc)
            other = g["o"] + (max(0.0, g["e"]) if entity == "individual"
                              else max(0.0, g["e"] - exempt))
            return free_gain_capacity(dc, entity, assessable, g["d"] + other)

        weights, then = self._mix_ahead(fy)
        for n, f in then.items():
            if n not in buckets:
                buckets[n] = new_folio_set(self.state.accounts_per_fund)
                navs.setdefault(n, 1.0)
                fund_types.setdefault(n, f.fund_type)
        held = {n: b.current_value(navs[n]) for n, b in buckets.items()}
        total = fsum(held.values())
        excess = {n: v - total * weights.get(n, 0.0) for n, v in held.items()}
        # Funds taxed at a flat rate go down to their target whether or not
        # it is free: waiting for the exemption would leave the plan in equity
        # for decades after it was meant to be out.
        sells: Dict[str, dict] = {}
        for kind in ("equity", "other", "debt"):
            names = [n for n in buckets if fund_types.get(n) == kind]
            key = "gain_" + kind[0]
            over = {n: v for n, v in excess.items() if v > 0}
            room = slab_room()
            if kind != "debt" and room <= 0.0:
                room = float("inf")     # no tax-free limit left to protect
            if kind == "equity" and entity == "huf":
                room += max(0.0, exempt - gain_so_far(acc)["e"])
            acc[key] += harvest(buckets, navs, names, room, m, months, sells,
                                over)
            if kind != "other":
                room = slab_room()
                if kind == "equity":
                    free = max(0.0, exempt - gain_so_far(acc)["e"])
                    room = min(free, room) if entity == "individual" else free
                acc[key] += harvest(buckets, navs, names, room, m, months,
                                    sells)
            for n in names:
                if n in sells:
                    sells[n]["type"] = kind
        if not sells:
            return
        cash = fsum(d["value"] for d in sells.values())
        values = {n: b.current_value(navs[n]) for n, b in buckets.items()}
        buys = buy_towards(values, weights, cash)
        for n, v in buys.items():
            buckets[n].invest(v, navs[n], m)
        self.harvest_ledger[purse][fy] = dict(sells=sells, buys=buys)

    def _least_gain_withdrawal(self, amount: float, buckets, navs,
                               fund_types: Dict[str, str],
                               equity_room: float, month: int) -> Dict[str, float]:
        """Cash from the units with the least gain in them, whichever fund.

        Used instead of the drift waterfall when yearly_harvest is on. That
        rule sells what is over its target weight, which is what has grown
        most and so what is taxed most. The harvest puts the weights right
        each March instead.

        Equity gains past `equity_room`, the exemption left this year, are
        taxed at once, so equity then comes last. So does equity held for
        up to `stcg_holding_months`: its gains have no exemption and a higher
        rate, however small they are. Units leave a fund in a fixed order, so
        that goes for all units behind the first such one.
        """
        out: Dict[str, float] = {}
        queue = []
        too_young = set()               # positions in `queue`
        for n in sorted(buckets):
            blocked = False
            for lot in _cash_consumption_order(buckets[n], navs.get(n, 1.0)):
                nav = navs.get(n, 1.0)
                blocked = blocked or (
                    fund_types.get(n) in ("equity", "other")
                    and not long_term(month, lot, config.stcg_holding_months))
                if blocked:
                    too_young.add(len(queue))
                queue.append((max(0.0, 1.0 - lot.purchase_nav / nav), n,
                              lot.units * nav))
        # Lots come out of a fund in queue order, so a cheap lot behind a dear
        # one costs what the dear one does.
        worst: Dict[str, float] = {}
        ranked = []
        for i, (frac, n, value) in enumerate(queue):
            worst[n] = max(worst.get(n, 0.0), frac)
            ranked.append((worst[n], i, frac, n, value))
        ranked.sort()
        for last_resort in (False, True):
            for k, (cost, i, frac, n, value) in enumerate(ranked):
                if amount <= 1e-9:
                    return out
                if value <= 0.0 or (i in too_young and not last_resort):
                    continue
                take = min(value, amount)
                if fund_types.get(n) == "equity" and not last_resort:
                    if frac > 1e-9:
                        take = min(take, equity_room / frac)
                    equity_room -= take * frac
                if take <= 1e-9:
                    continue
                out[n] = out.get(n, 0.0) + take
                amount -= take
                ranked[k] = (cost, i, frac, n, value - take)
        return out

    @staticmethod
    def _execute_ltcg_harvest(
        state, fy, m, accumulator, fund_types_map,
        p_fund_buckets, p_fund_navs, _log,
    ) -> float:
        """
        Tax-free LTCG harvesting (March of each FY).

        Sell equity lots up to the remaining annual LTCG exemption and
        immediately re-buy at the same NAV.  This steps up the cost basis,
        preventing a large taxable event when the glide path eventually
        forces selling.  Gains booked here fall within the exemption so
        no additional tax is generated.

        Returns the total gains harvested (already booked into accumulator).
        """
        ec_harvest = state.get_equity_tax_chunk(fy, "individual")
        if not ec_harvest:
            return 0.0
        already_realised_eq = accumulator["gain_e"]
        harvest_budget = max(0.0, ec_harvest.exempt_limit - already_realised_eq)
        if harvest_budget <= 0.01:
            return 0.0

        harvest_total = 0.0
        eq_fund_names = [
            fn for fn, ft in fund_types_map.items()
            if ft == "equity" and fn in p_fund_buckets
        ]
        for fn in eq_fund_names:
            if harvest_total >= harvest_budget - 0.001:
                break
            bk  = p_fund_buckets[fn]
            nav = p_fund_navs[fn]

            # Multi-folio: harvest orders folios the OPPOSITE way to a cash
            # draw -- highest front-lot gain fraction first (HANDOVER 4.5) --
            # and steps up basis in place rather than selling an amount, which
            # is why neither sell_ordered nor a `prefer` argument can serve it.
            #
            # Unreachable while folio_cohort_threshold = 0.0 opens exactly one
            # folio per fund, so this commit moves no snapshot.
            if len(bk.order) > 1:
                harvest_total += bk.harvest_to_budget(
                    harvest_budget - harvest_total, nav, m,
                    config.stcg_holding_months, prefer="harvest")
                continue

            new_lots = []
            for lot in bk.lots:
                remaining_budget = harvest_budget - harvest_total
                if remaining_budget < 0.001:
                    new_lots.append(lot)
                    continue
                if not long_term(m, lot, config.stcg_holding_months):
                    new_lots.append(lot)
                    continue
                unrealised_gain = lot.units * (nav - lot.purchase_nav)
                if unrealised_gain <= 0.001:
                    new_lots.append(lot)
                    continue
                if unrealised_gain <= remaining_budget:
                    harvest_total += unrealised_gain
                    bk._note_reset(lot.units * nav, unrealised_gain, nav)
                    new_lots.append(Lot(lot.units, nav, m))
                else:
                    fraction = remaining_budget / unrealised_gain
                    harvest_units = lot.units * fraction
                    keep_units    = lot.units - harvest_units
                    harvest_total += remaining_budget
                    bk._note_reset(harvest_units * nav, remaining_budget, nav)
                    new_lots.append(Lot(harvest_units, nav, m))
                    if keep_units > 1e-12:
                        new_lots.append(Lot(keep_units, lot.purchase_nav, lot.purchase_month))
            bk.lots = new_lots

        if harvest_total > 0.001:
            accumulator["gain_e"] += harvest_total
            _log.debug(
                f"  [LTCG Harvest] FY{fy} Mar: harvested "
                f"{harvest_total:.4f}L equity gains "
                f"(budget was {harvest_budget:.4f}L, "
                f"exempt_limit={ec_harvest.exempt_limit}L)"
            )
        return harvest_total

    # ── Extracted from run(): yearly summary computation ──────────────────

    def _fd_tax(self, purse: str, fy: int) -> float:
        """Tax in `fy` had this purse kept its money in fixed deposits.

        The deposit is the money that the purse was given, each amount from
        the month it is invested. The deposit neither grows nor shrinks, because the interest is taken to be
        spent. The interest comes on top of the purse's other taxable income,
        at its own slabs, for the months the year actually spans.
        """
        state, huf = self.state, purse == "huf"
        entity = "huf" if huf else "individual"
        dc = state.get_debt_tax_chunk(fy, entity)
        if dc is None:
            return 0.0
        first, months = state._first_month(fy), self.months_in_fy(fy)
        parts = [0.0 if huf or state.schedule_only
                 else state.total_allocation() * months]
        for w in state.windfalls:
            if (w.target != "personal") == huf:
                late = max(0, state.inflow_month(w) - first)
                parts.append(w.amount * max(0, months - late))
        interest = fsum(parts) / 12 * state.get_fd_rate(fy)
        return compute_slab_tax(
            interest + state.other_income(purse, fy).assessable, dc, entity)

    def _build_yearly_summaries(
        self,
        p_acc: Dict,
        h_acc: Dict,
        pending_by_fy: Dict,
        rebal_gains_by_fy: Dict,
        h_rebal_gains_by_fy: Dict,
        glide_costs_by_fy: Dict,
        acc_get,
    ) -> List[YearSummary]:
        """Build per-FY summary rows from accumulated monthly data."""
        state = self.state
        yearly: List[YearSummary] = []
        for fy in state.fy_range():
            a  = acc_get(p_acc, fy)
            ha = acc_get(h_acc, fy)

            pi = state.other_income("personal", fy)
            hi = state.other_income("huf", fy)
            # Cash received -- what reaches the bank, and what net cash adds.
            taxable_other     = pi.taxable
            non_taxable_other = pi.non_taxable
            huf_taxable_other = hi.taxable
            huf_nontax_other  = hi.non_taxable
            # Assessable -- what a slab is applied to, net of s.16(ia) and
            # s.24(a).  One variable used to serve both; they diverge the
            # moment deductions exist, and using cash as the tax base
            # overstates the tax.  An HUF has no salary head, so no s.16(ia).
            assessable_other     = pi.assessable
            huf_assessable_other = hi.assessable

            this_fy_pend  = pending_by_fy.get(fy, {})
            this_fy_tax   = this_fy_pend.get("ind_tax",   0.0)
            this_fy_saved = this_fy_pend.get("tax_saved", 0.0)

            # ── Personal rebalancing tax attribution ──────────────────────────
            rebal_tax_fy = 0.0
            rg = rebal_gains_by_fy.get(fy, {})
            if rg and this_fy_tax > 0:
                total_gains = a["gain_d"] + a["gain_e"] + a["gain_o"]
                rebal_gains = rg.get("d", 0.0) + rg.get("e", 0.0) + rg.get("o", 0.0)
                if total_gains > 1e-9 and rebal_gains > 0:
                    rebal_frac = min(1.0, rebal_gains / total_gains)
                    rebal_tax_fy = this_fy_tax * rebal_frac

            ann_wd_p      = a["wd_d"]  + a["wd_e"]  + a["wd_o"]
            ann_topup_p   = a.get("topup_from_huf", 0.0)
            # HUF total WD includes both scheduled and any personal top-up.
            # For net_cash_huf we use total WD (top-up reduces HUF available cash too).
            ann_wd_h      = ha["wd_d"] + ha["wd_e"] + ha["wd_o"]

            glide_cost = glide_costs_by_fy.get(fy)
            glide_exit_loads = glide_cost.exit_loads_paid if glide_cost else 0.0

            # ann_topup_p: cash received from HUF when personal corpus was exhausted.
            # Included in personal net_cash as it supplements the monthly income.
            #
            # Phase 3: the FULL tax is deducted, rebalancing tax included. It
            # is real cash leaving the plan, so the solver must redeem more to
            # cover it. And there is no longer a transfer to the HUF to net off.
            net_p = (ann_wd_p + ann_topup_p
                     + taxable_other + non_taxable_other
                     - this_fy_tax)

            # ── HUF tax ───────────────────────────────────────────────────────
            taxed_h, _ = set_off(ha)
            huf_debt_income = huf_assessable_other + taxed_h["d"]
            hdc = state.get_debt_tax_chunk(fy, "huf")
            hec = state.get_equity_tax_chunk(fy, "huf")
            hoc = state.get_other_tax_chunk(fy, "huf")
            huf_debt_tax  = compute_slab_tax(huf_debt_income, hdc, "huf") if hdc else 0.0
            huf_eq_tax    = (compute_ltcg_huf(taxed_h["e"], hec, huf_debt_income, hdc)
                             if (hec and hdc) else 0.0)
            huf_other_tax = (compute_ltcg_other_huf(taxed_h["o"], hoc, huf_debt_income, hdc)
                             if (hoc and hdc) else 0.0)
            huf_total_tax = huf_debt_tax + huf_eq_tax + huf_other_tax
            huf_on_sales = dict(
                debt=max(0.0, huf_debt_tax - (compute_slab_tax(
                    huf_assessable_other, hdc, "huf") if hdc else 0.0)),
                equity=huf_eq_tax, other=huf_other_tax)

            # Subtract top-up transferred to personal — that is not HUF's own income.
            ann_topup_h = a.get("topup_from_huf", 0.0)  # same FY's topup
            # Phase 3: the FULL HUF tax is deducted, rebalancing included,
            # symmetrically with personal above. The SWP-only exclusion that
            # used to sit here has gone with it.
            net_h = (ann_wd_h - ann_topup_h) + huf_taxable_other + huf_nontax_other - huf_total_tax

            yearly.append(YearSummary(
                year=fy,
                corpus_debt_personal=a["corp_d"],
                corpus_equity_personal=a["corp_e"],
                corpus_other_personal=a.get("corp_o", 0.0),
                corpus_debt_huf=ha["corp_d"],
                corpus_equity_huf=ha["corp_e"],
                corpus_other_huf=ha.get("corp_o", 0.0),
                tax_personal=this_fy_tax,
                tax_huf=huf_total_tax,
                net_cash_personal=net_p,
                net_cash_huf=net_h,
                net_cash_total=net_p + net_h,
                fd_tax_benchmark=this_fy_pend.get("fd_tax", 0.0),
                tax_saved=this_fy_saved,
                fd_tax_huf=(fd_huf := self._fd_tax("huf", fy)),
                tax_saved_huf=max(0.0, fd_huf - huf_total_tax),
                rebalance_tax_paid=rebal_tax_fy,
                rebalance_exit_loads=glide_exit_loads,
                swp_cash_personal=ann_wd_p + ann_topup_p,
                topup_from_huf=ann_topup_p,
                other_income_personal=taxable_other + non_taxable_other,
                march_trades={p: led[fy] for p, led
                              in self.harvest_ledger.items() if fy in led},
                sales_tax={"personal": this_fy_pend.get("on_sales", {}),
                           "huf": huf_on_sales},
                income={purse: dict(taxable=cash, non_taxable=free,
                                    assessable=taxed, debt=acc["gain_d"],
                                    equity=acc["gain_e"], other=acc["gain_o"])
                        for purse, cash, free, taxed, acc in (
                            ("personal", taxable_other, non_taxable_other,
                             assessable_other, a),
                            ("huf", huf_taxable_other, huf_nontax_other,
                             huf_assessable_other, ha))},
            ))

        return yearly


def run_sensitivity(state: AppState, scenarios: list,
                    conservative_mode: bool = False,
                    glide_path=None) -> Dict[str, List[YearSummary]]:
    """The plan as Run Calculations projects it, then under each scenario.

    Each scenario solves its own withdrawals to meet the same cash target,
    over the transitions planned for the base case: nobody knows in advance
    which returns will come.
    """
    from swp_planner.core.net_income_plan import project_plan
    kw = dict(conservative_mode=conservative_mode, glide_path=glide_path)
    _, base, _, _, solution = project_plan(state, **kw)
    results = {"Base Case": base}
    for sc in scenarios:
        _, results[sc["name"]], _, _, _ = project_plan(
            state, alt_return_chunks=sc["return_chunks"],
            transition_plan=solution.transition_plan, **kw)
    return results


# ─── Tax-Optimal HUF–Personal Withdrawal Split Optimizer ──────────────────────

def _nil_slab_upper_from_chunk(dc) -> float:
    """Return the upper boundary of the 0% (nil) slab from a TaxChunk."""
    for s in dc.slabs:
        if s.rate == 0:
            return s.upper
    return 0.0


def held_gain_fraction(rows: List[MonthlyRow]) -> Dict[int, float]:
    """FY -> the share of a purse's value that is gain not yet taxed.

    For a purse that starts empty, as the HUF does. Its cost is what came in
    (the windfalls), plus gains already realised, less what was paid out, so
    a year before the first windfall has no entry.
    """
    value: Dict[int, float] = {}
    paid: Dict[int, float] = {}
    cost = 0.0
    for r in rows:
        cost += r.windfall_huf              # already in this month's start
        start = r.corpus_debt_start + r.corpus_equity_start + r.corpus_other_start
        value[r.fy_year] = value.get(r.fy_year, 0.0) + start
        paid[r.fy_year] = paid.get(r.fy_year, 0.0) + cost
        cost += (fsum(s.gain for s in r.sales)
                 - (r.wd_debt + r.wd_equity + r.wd_other))
    return {fy: max(0.0, 1.0 - paid[fy] / v)
            for fy, v in value.items() if v > 0.01}


def optimize_withdrawal_split(
    state: AppState,
    p_monthly: List[MonthlyRow],
    h_monthly: List[MonthlyRow],
    p_yearly: List[YearSummary],
    solution=None,
    user_cap: float = 7.5,
    min_personal_frac: float = 0.25,
    max_huf_corpus_drain: float = 0.03,
    iterations: int = 2,
    conservative_mode: bool = False,
    glide_path=None,
):
    """
    Try moving withdrawal from Personal to HUF, and keep it if tax falls.

    Two ways of choosing the HUF's draws are tried: year by year, moving just
    enough to lower that year's tax; and an even ration of what the HUF holds
    over the years left (see Engine._huf_ration), which suits a large HUF
    corpus better. After each the plan is solved again, so the cash target is
    still met every year and chunk transitions stay spread. The best run is
    returned, the baseline included: asking for less tax can never return
    more.

    Parameters
    ----------
    state : AppState, not modified
    p_monthly, h_monthly, p_yearly, solution : baseline, from project_plan
    user_cap : maximum extra HUF withdrawal per FY (₹ lakhs)
    min_personal_frac : keep at least this fraction of personal SWP
    max_huf_corpus_drain : max fraction of HUF corpus to withdraw per FY
    iterations : number of optimise→re-run cycles (2 is usually sufficient)
    conservative_mode, glide_path : passed through to engine re-runs

    Returns
    -------
    (p_monthly, p_yearly, h_monthly, solution, huf_draws) of the best run.
    huf_draws is FY -> HUF withdrawal, empty if the baseline was best.
    """
    import copy as _copy

    from swp_planner.core.net_income_plan import project_plan

    def _rank(yearly, sol):
        """Lower is better: shortfall, then tax, then a larger corpus."""
        last = yearly[-1]
        return (round(sol.total_shortfall, 2) if sol else 0.0,
                round(fsum(y.tax_personal + y.tax_huf for y in yearly), 2),
                -(last.corpus_debt_personal + last.corpus_equity_personal
                  + last.corpus_other_personal + last.corpus_debt_huf
                  + last.corpus_equity_huf + last.corpus_other_huf))

    best = (p_monthly, p_yearly, h_monthly, solution, {})

    def _try(draws):
        """Solve the plan with these HUF draws; keep it if it is the best."""
        nonlocal best
        trial = _copy.copy(state)
        trial.huf_annual_requirements = dict(draws)
        pm, py, hm, _, sol = project_plan(
            trial, conservative_mode=conservative_mode, glide_path=glide_path)
        if best[3] is None or _rank(py, sol) < _rank(best[1], best[3]):
            best = (pm, py, hm, sol, dict(draws))
        return pm, py, hm

    horizon = state.horizon
    original_huf_base = {}
    for fy in state.fy_range():
        for c in state.huf_withdrawal_chunks:
            if c.year_from <= fy <= c.year_to:
                original_huf_base[fy] = c.annual_withdrawal
                break
        if fy not in original_huf_base:
            original_huf_base[fy] = 0.0

    huf_shift: Dict[int, float] = {}    # FY -> extra HUF draw in this run
    for iteration in range(iterations):
        # ── Extract per-FY gain fractions from latest engine output ────────
        # Personal: aggregate debt gains & debt withdrawals per FY
        p_fy_gain_d = {}; p_fy_wd_d = {}; p_fy_wd_all = {}
        p_fy_gain_e = {}; p_fy_gain_o = {}
        for r in p_monthly:
            fy = r.fy_year
            if fy < 1 or fy > horizon:
                continue
            p_fy_gain_d[fy] = p_fy_gain_d.get(fy, 0.0) + r.gain_debt
            p_fy_wd_d[fy]   = p_fy_wd_d.get(fy, 0.0)   + r.wd_debt
            p_fy_wd_all[fy] = (p_fy_wd_all.get(fy, 0.0)
                               + r.wd_debt + r.wd_equity + r.wd_other)
            p_fy_gain_e[fy] = p_fy_gain_e.get(fy, 0.0) + r.gain_equity
            p_fy_gain_o[fy] = p_fy_gain_o.get(fy, 0.0) + r.gain_other

        # HUF: same extraction
        h_fy_gain_d = {}; h_fy_wd_d = {}
        for r in h_monthly:
            fy = r.fy_year
            if fy < 1 or fy > horizon:
                continue
            h_fy_gain_d[fy] = h_fy_gain_d.get(fy, 0.0) + r.gain_debt
            h_fy_wd_d[fy]   = h_fy_wd_d.get(fy, 0.0)   + r.wd_debt

        h_held_gain = held_gain_fraction(h_monthly)

        # HUF corpus per FY (from yearly summaries)
        huf_corpus = {}
        for ys in p_yearly:
            huf_corpus[ys.year] = (ys.corpus_debt_huf
                                   + ys.corpus_equity_huf
                                   + ys.corpus_other_huf)

        # ── Compute optimal δ for each FY ─────────────────────────────────
        opt_huf: Dict[int, float] = {}

        for fy in state.fy_range():
            assessable_other = state.other_income("personal", fy).assessable
            # What the personal purse actually withdraws, before any shift
            req = p_fy_wd_all.get(fy, 0.0) + huf_shift.get(fy, 0.0)

            # Original HUF base withdrawal (from chunks, NOT overrides)
            huf_base = original_huf_base[fy]

            # Get tax chunks for this FY
            dc_p = state.get_debt_tax_chunk(fy, "individual")
            dc_h = state.get_debt_tax_chunk(fy, "huf")
            ec_p = state.get_equity_tax_chunk(fy, "individual")
            oc_p = state.get_other_tax_chunk(fy, "individual")
            ec_h = state.get_equity_tax_chunk(fy, "huf")
            oc_h = state.get_other_tax_chunk(fy, "huf")

            if not dc_p or not dc_h:
                opt_huf[fy] = huf_base
                continue

            # Gain fractions (from baseline run)
            p_wd_total = p_fy_wd_d.get(fy, 0.0)
            gf_p = (p_fy_gain_d.get(fy, 0.0) / p_wd_total
                    if p_wd_total > 0.01 else 0.0)
            h_wd_total = h_fy_wd_d.get(fy, 0.0)
            gf_h = (h_fy_gain_d.get(fy, 0.0) / h_wd_total
                    if h_wd_total > 0.01 else 0.0)

            # Skip if no real benefit possible:
            # - FY1 (investment month, no SWP yet)
            # - Personal gain fraction ≈ 0 (nothing to save)
            # - HUF corpus too small
            # - Personal has no actual withdrawals in the baseline
            h_corp = huf_corpus.get(fy, 0.0)
            if (fy <= 1 or gf_p < 0.01 or h_corp < 1.0
                    or req < 0.01 or p_wd_total < 0.01):
                opt_huf[fy] = huf_base
                continue

            # Non-debt gains (unchanged by the shift — only debt withdrawal changes)
            gain_e = p_fy_gain_e.get(fy, 0.0)
            gain_o = p_fy_gain_o.get(fy, 0.0)

            # No HUF withdrawal this year to learn from: a draw would realise
            # gain in about the proportion that its units hold
            if h_wd_total <= 0.01:
                gf_h = h_held_gain.get(fy, 0.0)

            # HUF nil slab upper
            nil_h = _nil_slab_upper_from_chunk(dc_h)

            # ── Constraints on δ ──────────────────────────────────────────
            # C1: keep minimum personal SWP
            c1 = req * (1.0 - min_personal_frac)
            # C2: keep HUF debt gains within nil slab
            huf_current_gains = huf_base * gf_h
            huf_headroom = max(0.0, nil_h - huf_current_gains)
            c2 = (huf_headroom / gf_h) if gf_h > 0.01 else 999.0
            # C3: don't drain HUF corpus too fast
            c3 = h_corp * max_huf_corpus_drain
            # C4: user cap
            c4 = user_cap

            delta_max = max(0.0, min(c1, c2, c3, c4))

            # ── Grid search ───────────────────────────────────────────────
            best_delta = 0.0
            best_combined = float('inf')
            step = 0.25  # ₹0.25L granularity

            delta = 0.0
            while delta <= delta_max + 1e-9:
                # Personal tax with reduced withdrawal
                personal_gains_d = max(0.0,
                    p_fy_gain_d.get(fy, 0.0)
                    - (delta - huf_shift.get(fy, 0.0)) * gf_p)
                personal_slab = assessable_other + personal_gains_d
                p_debt_tax = compute_slab_tax(personal_slab, dc_p, "individual")
                p_eq_tax = (compute_ltcg_individual(gain_e, ec_p)
                            if ec_p else 0.0)
                p_oth_tax = compute_ltcg_other_individual(gain_o, oc_p)
                p_total = p_debt_tax + p_eq_tax + p_oth_tax

                # HUF tax with increased withdrawal
                huf_gains_d = (huf_base + delta) * gf_h
                h_debt_tax = compute_slab_tax(huf_gains_d, dc_h, "huf")
                # HUF equity/other gains are unchanged by shift
                h_eq_tax = 0.0  # HUF equity gains from baseline (tiny/zero)
                h_oth_tax = 0.0
                h_total = h_debt_tax + h_eq_tax + h_oth_tax

                combined = p_total + h_total

                if combined < best_combined - 1e-6:
                    best_combined = combined
                    best_delta = delta

                delta += step

            # Record optimised values
            opt_huf[fy] = huf_base + best_delta

        p_monthly, p_yearly, h_monthly = _try(opt_huf)
        huf_shift = {fy: opt_huf[fy] - original_huf_base[fy] for fy in opt_huf}

    # The ration is worked out inside a run, from what the HUF holds that year.
    # Read the draws back and solve with them fixed, so that anything which
    # projects the plan later needs only the numbers.
    base = _copy.copy(state)
    base.huf_annual_requirements = {}
    _, _, h_ration, _, _ = project_plan(
        base, conservative_mode=conservative_mode, glide_path=glide_path,
        huf_ration_k=1.0)
    draws = {fy: 0.0 for fy in state.fy_range()}
    for r in h_ration:
        if r.fy_year in draws:
            draws[r.fy_year] += r.wd_debt + r.wd_equity + r.wd_other
    # A requirement is an annual rate, spent a twelfth a month
    _try({fy: v * 12.0 / months_in_fy(state.investment_date, fy)
          for fy, v in draws.items()})
    return best
