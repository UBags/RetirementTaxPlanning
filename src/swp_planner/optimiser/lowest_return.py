# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""lowest_return.py -- the lowest Min Ret% with which the plan still works.

Allocate Capital finds the least risk for a return; this finds the return. The
plan works if every year's income requirement is met, after tax, and at least
the amount asked for is left at the end. Each return is tried on the plan
itself: the least-risk mixes for it, the investment schedule, other income,
the tax rules and the March selling, as Run Calculations has them.

With several periods they move together and keep the differences between them.
No period goes below the return of its calmest mix: asking for less would not
lower the risk.
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import sys
from dataclasses import dataclass
from typing import Callable, List, Optional

#: Percentage points between the returns tried
STEP = 0.05


@dataclass
class Trial:
    returns: List[float]            # Min Ret% of each period
    limits: List[dict]              # what best_mixes() found for each
    left: float                     # Rs lakh at the end of the plan
    short: List[int]                # the years whose requirement is not met

    def works(self, leave: float) -> bool:
        return not self.short and self.left >= leave


def _down(x: float) -> float:
    return math.floor(x * 100 + 1e-6) / 100


def run_plan(state) -> tuple:
    """(what is left at the end, the years not met)."""
    from swp_planner.core.net_income_plan import project_plan
    _, yearly, _, _, solution = project_plan(state)
    last = yearly[-1]
    left = sum(getattr(last, f"corpus_{kind}_{purse}")
               for kind in ("debt", "equity", "other")
               for purse in ("personal", "huf"))
    return left, sorted(solution.shortfalls)


class Search:
    """Tries returns on one plan. `periods` are the chunks of Allocate
    Capital, in percent."""

    def __init__(self, state, periods: List[dict], df, metrics_csv: str):
        from swp_planner.optimiser.allocate_funds import (
            _ChunkProxy,
            _is_equity,
        )
        from swp_planner.optimiser.best_mix import (
            _find,
            _Universe,
            earns,
            least_risk,
        )
        self.state, self.periods, self.df = state, periods, df
        self.metrics_csv = metrics_csv
        self.types = dict(zip(df["Fund Name"].astype(str), df["Fund Type"]))
        u = _Universe(df, _is_equity)
        self.floor, self.top = [], []
        for c in map(_ChunkProxy, periods):
            calm, most = least_risk(u, c, None), _find(u, c, "return")
            if calm is None or most is None:
                raise ValueError(
                    f"Years {c.year_from}-{c.year_to}: too few funds to share "
                    "the money out. Raise the most allowed per fund, type or "
                    "AMC, or lower Min Hist Y or Min Eq%.")
            self.floor.append(_down(earns(calm[0], u, c)))
            self.top.append(_down(earns(most, u, c)))
        self._tried = {}

    def returns(self, first: float) -> List[float]:
        """Every period's return when the highest one asked for is `first`."""
        asked = [p["min_return"] for p in self.periods]
        return [min(max(round(r + first - max(asked), 2), low), high)
                for r, low, high in zip(asked, self.floor, self.top)]

    def planned(self, mixes: List[dict]):
        """The plan holding these mixes, as it is after Allocate Capital."""
        from swp_planner.core.models import (
            AllocationChunk,
            FundEntry,
            ReturnChunk,
            tax_category,
        )
        s = copy.deepcopy(self.state)
        total = s.money_in() if s.schedule_only else s.total_allocation()
        s.allocation_chunks = [
            AllocationChunk(p["year_from"], p["year_to"], [
                FundEntry(n, tax_category(self.types[n]), w * total,
                          amfi_fund_type=self.types[n])
                for n, w in m["weights"].items()])
            for p, m in zip(self.periods, mixes, strict=True)]
        s.funds = copy.deepcopy(s.allocation_chunks[-1].funds)
        s.glide_path = None
        s.huf_annual_requirements = {}
        s.allocation_params = dict(s.allocation_params or {}, chunks=[
            dict(p, **m["limits"])
            for p, m in zip(self.periods, mixes, strict=True)])
        s.import_fund_metrics(self.metrics_csv)
        s.return_chunks = [
            ReturnChunk(c.year_from, c.year_to, round(c.portfolio_yield(), 5))
            for c in s.allocation_chunks]
        return s

    def mixes(self, returns: List[float]) -> List[dict]:
        from swp_planner.optimiser.allocate_funds import (
            _ChunkProxy,
            _is_equity,
        )
        from swp_planner.optimiser.best_mix import best_mixes
        got = best_mixes([_ChunkProxy(dict(p, min_return=r)) for p, r in
                          zip(self.periods, returns, strict=True)],
                         self.df, _is_equity, say=lambda _: None, table=False)
        for m in got:
            if "error" in m:
                raise ValueError(m["error"])
        return got

    def trial(self, first: float) -> Trial:
        returns = self.returns(first)
        key = tuple(returns)
        if key not in self._tried:
            mixes = self.mixes(returns)
            self._tried[key] = Trial(
                returns, [m["limits"] for m in mixes],
                *run_plan(self.planned(mixes)))
        return self._tried[key]

    def lowest(self, leave: float, say: Callable = print) -> Optional[Trial]:
        """The trial with the lowest returns that works; None if none does."""
        asked = [p["min_return"] for p in self.periods]
        # From where every period is at its calmest, to where all are at the top
        low = max(asked) + min(f - a for f, a in zip(self.floor, asked))
        high = max(asked) + max(t - a for t, a in zip(self.top, asked))
        if (t := self.trial(low)).works(leave):
            return t
        # Upwards in growing steps, rather than from the top, which is all in
        # the funds with the highest returns
        step, bad = 0.4, low
        while True:
            good = min(bad + step, high)
            say(f"  Trying {_shown(self.returns(good))}% ...")
            t = self.trial(good)
            if t.works(leave):
                break
            if good >= high - 1e-9:
                return None
            bad, step = good, step * 2
        while good - bad > STEP + 1e-9:
            a, b = self.trial(bad), self.trial(good)
            part = 0.5
            if not a.short and b.left > a.left:     # only the amount is lacking
                part = (leave - a.left) / (b.left - a.left)
            most = round((good - bad) / STEP) - 1
            middle = bad + STEP * min(max(round(part * (most + 1)), 1), most)
            say(f"  Trying {_shown(self.returns(middle))}% ...")
            if self.trial(middle).works(leave):
                good = middle
            else:
                bad = middle
        return self.trial(good)

    def breaks_at(self, t: Trial, leave: float) -> float:
        """If all the funds earned the same every year, the lowest return, to
        a quarter of a point, at which the plan with this mix still works."""
        s = self.planned(self.mixes(t.returns))

        def works(ret):
            for c in s.allocation_chunks:
                c.funds = [type(f)(f.name, f.fund_type, f.allocation,
                                   amfi_fund_type=f.amfi_fund_type,
                                   pctile_cagr_3=ret, nav=f.nav)
                           for f in c.funds]
            left, short = run_plan(s)
            return not short and left >= leave
        bad, good = 0, 4 * math.ceil(max(t.returns) + 1)    # in quarters
        while good - bad > 1:
            middle = (bad + good) // 2
            if works(middle / 4):
                good = middle
            else:
                bad = middle
        return good / 4


def _shown(values: List[float]) -> str:
    return " / ".join(f"{v:.2f}" for v in values)


def report(search: Search, leave: float, say: Callable = print
           ) -> Optional[Trial]:
    """Search, and say what was found and what more return would give."""
    goal = "every year's income requirement is met" + (
        f" and at least ₹{leave:,.0f} L is left at the end" if leave else "")
    say(f"\n─── The lowest Min Ret% at which {goal} ───")
    found = search.lowest(leave, say)
    if found is None:
        most = search.trial(max(search.top) + 100)
        why = (f"the requirement is not met in year"
               f"{'s' if len(most.short) > 1 else ''} "
               f"{', '.join(map(str, most.short[:6]))}"
               f"{' and more' if len(most.short) > 6 else ''}"
               if most.short else f"only ₹{most.left:,.0f} L is left")
        say(f"  ✗  No return is enough: even at {_shown(most.returns)}% a year "
            f"{why}. Change the income requirement, the investment schedule "
            "or the amount to leave.")
        return None
    say(f"\n  Min Ret% {_shown(found.returns)}: ₹{found.left:,.0f} L is left "
        "at the end")
    if found.returns == search.floor:
        say("  This is the calmest mix there is. A lower return would not "
            "lower the risk.")
    edge = search.breaks_at(found, leave)
    say(f"  Margin: with this mix the plan would still work if the funds "
        f"earned only about {edge:g}% every year.")
    asked = [p["min_return"] for p in search.periods]
    top = max(max(asked), max(found.returns) + 0.5)
    first = max(asked) + min(f - a for f, a in zip(found.returns, asked))
    steps = [first + (top - first) * k / 4 for k in range(1, 5)]
    say("\n  What a higher one gives")
    say("    Left (L)     Min Ret% / Vol% / Fall%, by period")
    trials = {tuple(t.returns): t for t in (
        found, search.trial(max(asked)),
        *(search.trial(round(x, 2)) for x in steps))}
    for _, t in sorted(trials.items()):
        mark = (" <- lowest" if t is found else
                " <- entered" if t.returns == asked else "")
        say(f"    {t.left:8,.0f}     " + "    ".join(
            f"{r:.2f} / {x['max_std_dev']:.2f} / {x['max_dd']:.2f}"
            for r, x in zip(t.returns, t.limits, strict=True)) + mark + (
                f"  income not met from year {t.short[0]}" if t.short else ""))
    return found


def main():
    from swp_planner.core.models import AppState
    from swp_planner.optimiser.allocate_funds import (
        load_and_filter,
        min_credit_score,
        use_category_quality,
    )
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--input", required=True, help="Fund_Metrics_Output.csv")
    ap.add_argument("--plan", required=True, help="one option of a project")
    ap.add_argument("--chunks-file", required=True,
                    help="the periods; their returns and limits are updated")
    ap.add_argument("--leave", type=float, default=0.0, help="Rs lakh")
    ap.add_argument("--min-credit", type=float, default=None)
    a = ap.parse_args()
    with open(a.plan, encoding="utf-8") as f:
        state = AppState.from_dict(json.load(f))
    with open(a.chunks_file, encoding="utf-8") as f:
        periods = json.load(f)
    df = load_and_filter(
        a.input, max(int(c["min_history"]) * 12 for c in periods),
        use_category_quality(None), min_credit_score(a.min_credit),
        state.conservative_36m, state.trough_weight)
    if len(df) == 0:
        print("  ✗  No fund has that much history. Lower Min Hist Y.")
        sys.exit(1)
    try:
        found = report(Search(state, periods, df, a.input), a.leave,
                       lambda x: print(x, flush=True))
    except ValueError as exc:
        print(f"  ✗  {exc}")
        sys.exit(1)
    if found is None:
        sys.exit(1)
    for c, r, limits in zip(periods, found.returns, found.limits, strict=True):
        c.update(limits, min_return=r)
    with open(a.chunks_file, "w", encoding="utf-8") as f:
        json.dump(periods, f, indent=2)


if __name__ == "__main__":
    main()
