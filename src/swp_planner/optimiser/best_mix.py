# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""best_mix.py -- the least risk that earns the return asked for.

Four of the numbers in Allocate Capital are limits on risk: volatility and
worst fall, of the whole portfolio and of any one fund. Once a return is asked
for they are not choices but results: some mix earns it with the least risk,
and its figures are the tightest limits that can be met. Anything looser is
risk that earns nothing, and anything tighter has no solution. So:

1. For each period, find the lowest volatility and the lowest worst fall at
   which the return can be earned, one at a time. Usually no mix has both.
   Each, with the other's figure there, spans the range worth considering.
2. Take the mix that gives up the least of either, as a share of its range
   (compromise programming, Chebyshev distance to the ideal point; the ranges
   are the payoff table of the epsilon-constraint method). No weights to set.
3. Without adding to either, make the riskiest single fund as calm as it can
   be: first its volatility, then its worst fall.
4. Do 1 to 3 again without that riskiest fund and any as risky, then without
   the next, and so on. Keep the mix for which the riskiest fund is calm for
   what it costs: 1% more risk in the mix is accepted for each 10% less in
   that fund (CALMER). Otherwise 2% in an equity fund that can fall by a fifth
   is chosen to save a few hundredths of a point overall.
5. Within all of those, choose the mixes of all the periods together so that
   the least money has to move from fund to fund between them.

The return asked for is met on the average of the whole plan, which is what
the funds are compared on. The plan pays each year's own return, and a period
of a few years can come to less. So it must also earn OWN_YEARS of the return
asked for in its own years.

Two rules hold throughout. Neither names a figure for volatility or worst fall,
because no figure suits debt, equity and gold alike: a Sharpe ratio above 1 is
usual for a money market fund, and no equity fund here has it over ten years.

* Against its own kind: a fund must have beaten the risk-free rate, and neither
  its volatility nor its worst fall may be over OUTLIER times the median of its
  AMFI category. Its rank there does not matter: leaving out a calm fund for
  being below the middle of a good category only makes room for a riskier one
  from another.
* Against the rest of the mix: no fund may carry more than SHARE times its
  fair share of the risk, fair being the most that may be put in one fund.
  With 8% a fund, that is 16% of all volatility and worst fall. A few percent
  of an equity fund can carry a third of a debt mix's risk, and is cut back or
  left out; in a mix of equity funds it is one among equals.

Volatility and worst fall are weighted averages of the funds' own figures. As
funds do not all fall on the same day this overstates both, and errs on the
safe side. It needs no covariances, which are the part of such a calculation
that a few years of returns pin down worst.
"""
from __future__ import annotations

import copy
import math
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from swp_planner.core.forward_return import over_years

#: In percentage points: what counts as no more risk, to the solver
SAME = 0.005
#: See above
SHARE = 2.0
OUTLIER = 3.0
CALMER = 0.1
OWN_YEARS = 0.9925
#: In percentage points: the least gain for which better_mix() moves money
WORTH = 0.05
LIMITS = ("max_std_dev", "max_dd", "max_fund_std", "max_fund_dd")


def _up(x: float) -> float:
    """To two decimals and never below."""
    return math.ceil(x * 100 - 1e-6) / 100


def _in_years(ret: dict, ahead: dict, c) -> dict:
    """The funds' yearly returns in the period's own years, percent."""
    return {i: r if ahead.get(i) is None
            else over_years(ahead[i], c.year_from, c.year_to)
            for i, r in ret.items()}


def _ahead(df: pd.DataFrame) -> dict:
    return df["_ahead"].to_dict() if "_ahead" in df else {}


class _Universe:
    """The funds to choose from, in percent."""

    def __init__(self, df: pd.DataFrame, is_equity):
        from swp_planner.optimiser.allocate_funds import (
            _counted_risk,
            _latest_risk,
        )
        df = df[good_of_its_kind(df)]
        std, fall = _latest_risk(df)
        self.names = dict(zip(df.index, df["Fund Name"].astype(str)))
        self.ret = (df["adj_ret"] * 100).to_dict()
        self.ahead = _ahead(df)
        self.std = (std * 100).to_dict()
        self.fall = (fall * 100).to_dict()
        # With category quality on, a better fund's volatility counts for less
        self.counted = (pd.Series(np.asarray(_counted_risk(df, std)),
                                  index=df.index) * 100).to_dict()
        house = (df["AMC"].astype(str) if "AMC" in df.columns
                 else df["Fund Name"].str.split().str[0].str.title())
        self.types = [list(i) for i in df.groupby("Fund Type").groups.values()]
        self.houses = [list(i) for i in df.groupby(house).groups.values()]
        self.equity = [i for i in df.index if is_equity(str(df.at[i, "Fund Type"]))]


def good_of_its_kind(df: pd.DataFrame) -> pd.Series:
    """Which funds pass the first of the two rules at the top."""
    from swp_planner.fund_filters.fund_score import MIN_PEERS
    from swp_planner.optimiser.allocate_funds import _latest_risk
    had = [c for c in ("Sharpe_10Y", "Sharpe_5Y", "Sharpe_3Y") if c in df]
    if not had:
        return pd.Series(True, index=df.index)
    sharpe = df[had].apply(pd.to_numeric, errors="coerce").bfill(axis=1).iloc[:, 0]
    kind = df["Fund Type"].astype(str)
    few = kind.map(kind.value_counts()) < MIN_PEERS
    kind = kind.where(~few, kind.str.split(" - ").str[0])
    std, fall = _latest_risk(df)
    usual_std = std.groupby(kind).transform("median")
    # Most money market funds have never fallen, and three times nothing is
    # nothing: a fall is not odd while it is in line with usual volatility.
    usual_fall = fall.groupby(kind).transform("median").clip(lower=usual_std)
    return ((sharpe > 0) & (std <= OUTLIER * usual_std)
            & (fall <= OUTLIER * usual_fall))


def _shares(prob, u: _Universe, c, tag: str = "", only=None):
    """({fund: share}, {fund: whether held}), within the period's limits on
    concentration. `only`: the funds allowed."""
    import pulp
    funds = list(u.names) if only is None else only
    w = pulp.LpVariable.dicts(f"w{tag}", funds, 0, c.max_per_fund)
    z = pulp.LpVariable.dicts(f"z{tag}", funds, cat="Binary")
    prob += pulp.lpSum(w.values()) == 1
    for i in funds:
        prob += w[i] >= c.min_per_fund * z[i]
        prob += w[i] <= c.max_per_fund * z[i]
    for groups, cap in ((u.types, c.max_per_type), (u.houses, c.max_per_amc)):
        if cap < 1:
            for g in groups:
                prob += pulp.lpSum(w[i] for i in g if i in w) <= cap
    if c.min_equity_frac > 0:
        prob += pulp.lpSum(w[i] for i in u.equity if i in w) >= c.min_equity_frac
    if SHARE * c.max_per_fund < 1:
        risk = pulp.LpVariable(f"risk{tag}", 0)
        prob += risk == _total(w, u.std) + _total(w, u.fall)
        for i in funds:
            prob += w[i] * (u.std[i] + u.fall[i]) <= SHARE * c.max_per_fund * risk
    return w, z


def _total(w: dict, figure: dict):
    import pulp
    return pulp.lpSum(w[i] * figure[i] for i in w)


def _solved(prob, seconds: int, gap: float = 1e-5) -> bool:
    import pulp
    prob.solve(pulp.PULP_CBC_CMD(msg=0, threads=1, timeLimit=seconds,
                                 gapRel=gap))
    return prob.sol_status in (pulp.LpSolutionOptimal,
                               pulp.LpSolutionIntegerFeasible)


def _values(w: dict) -> Dict[int, float]:
    got = {i: v.varValue or 0.0 for i, v in w.items()}
    got = {i: v for i, v in got.items() if v > 1e-6}
    return {i: v / sum(got.values()) for i, v in got.items()}


def _find(u: _Universe, c, goal: str, ret: Optional[float] = None,
          std=None, fall=None, fund_std=None, ranges=None) -> Optional[dict]:
    """{fund: share} that is best at `goal`, None if there is none. std, fall
    and fund_std are the most allowed; `ranges` is for the goal "both"."""
    import pulp
    p = pulp.LpProblem("Mix", pulp.LpMaximize if goal == "return"
                       else pulp.LpMinimize)
    w, z = _shares(p, u, c)
    vol, dip = _total(w, u.counted), _total(w, u.fall)
    own = _total(w, _in_years(u.ret, u.ahead, c))
    worst = pulp.LpVariable("worst", 0)
    if goal == "return":
        most = pulp.LpVariable("most")
        p += most
        p += most <= _total(w, u.ret)
        p += OWN_YEARS * most <= own
    elif goal in ("std", "fall"):
        # The other one, just enough to choose between equals
        p += (vol + 1e-4 * dip) if goal == "std" else (dip + 1e-4 * vol)
    elif goal == "both":
        p += worst + 1e-4 * (vol + dip)
        for x, (least, most) in ((vol, ranges[0]), (dip, ranges[1])):
            p += x - least <= worst * max(most - least, 1e-6)
    else:
        p += worst
        for i in w:
            p += (u.std if goal == "fund_std" else u.fall)[i] * z[i] <= worst
    if ret is not None:
        p += _total(w, u.ret) >= ret
        p += own >= OWN_YEARS * ret
    if std is not None:
        p += vol <= std
    if fall is not None:
        p += dip <= fall
    if fund_std is not None:
        for i in w:
            if u.std[i] > fund_std:
                p += z[i] == 0
    return _values(w) if _solved(p, 30) else None


def _at(x: Dict[int, float], figure: dict) -> float:
    return sum(v * figure[i] for i, v in x.items())


def earns(x: Dict[int, float], u: _Universe, c) -> float:
    """The highest return that can be asked for and `x` still meets."""
    return min(_at(x, u.ret),
               _at(x, _in_years(u.ret, u.ahead, c)) / OWN_YEARS)


def least_risk(u: _Universe, c, ret: Optional[float]) -> Optional[Tuple[dict, dict]]:
    """(the mix of steps 1 to 4, what it needs): None if `ret` is too high.
    Without `ret`, the calmest mix there is, by steps 1 to 3."""
    got = best = _least_risk(u, c, ret)
    lowest = math.inf
    while got and ret is not None:
        x = got[0]
        worst = max(u.std[i] + u.fall[i] for i in x)
        cost = (math.log(max(_at(x, u.std) + _at(x, u.fall), SAME))
                + CALMER * math.log(max(worst, SAME)))
        if cost < lowest - 1e-6:
            lowest, best = cost, got
        u = copy.copy(u)
        u.names = {i: n for i, n in u.names.items()
                   if u.std[i] + u.fall[i] < worst - 1e-6}
        got = _least_risk(u, c, ret) if u.names else None
    return best


def _least_risk(u: _Universe, c, ret: Optional[float]) -> Optional[Tuple[dict, dict]]:
    """Steps 1 to 3."""
    calm = _find(u, c, "std", ret)
    level = _find(u, c, "fall", ret) if calm else None
    if not calm or not level:
        return None
    x = _find(u, c, "both", ret, ranges=(
        (_at(calm, u.counted), _at(level, u.counted)),
        (_at(level, u.fall), _at(calm, u.fall)))) or calm
    need = dict(std=_at(x, u.counted) + SAME, fall=_at(x, u.fall) + SAME)
    x = _find(u, c, "fund_std", ret, **need) or x
    need["fund_std"] = max(u.std[i] for i in x) + 1e-6
    x = _find(u, c, "fund_fall", ret, **need) or x
    need["fund_fall"] = max(u.fall[i] for i in x) + 1e-6
    return x, need


def _together(u: _Universe, periods: list, seconds: int = 60) -> Optional[list]:
    """Step 5: [{fund: share}] for [(period, return, what it needs)]."""
    import pulp
    p = pulp.LpProblem("Periods", pulp.LpMinimize)
    all_w, moved, risk = [], [], []
    for k, (c, ret, need) in enumerate(periods):
        funds = [i for i in u.names if u.std[i] <= need["fund_std"]
                 and u.fall[i] <= need["fund_fall"]]
        w, _ = _shares(p, u, c, str(k), funds)
        p += _total(w, u.ret) >= ret
        p += _total(w, _in_years(u.ret, u.ahead, c)) >= OWN_YEARS * ret
        p += _total(w, u.counted) <= need["std"]
        p += _total(w, u.fall) <= need["fall"]
        risk += [_total(w, u.counted), _total(w, u.fall)]
        if all_w:
            before = all_w[-1]
            for i in w:         # what has to be bought
                t = pulp.LpVariable(f"t{k}_{i}", 0)
                p += t >= w[i] - before.get(i, 0)
                moved.append(t)
        all_w.append(w)
    p += pulp.lpSum(moved) + 1e-3 * pulp.lpSum(risk)
    return [_values(w) for w in all_w] if _solved(p, seconds, 1e-3) else None


def better_mix(held: Dict[int, float], df: pd.DataFrame, is_equity,
               c) -> Optional[Dict[int, float]]:
    """A mix that beats `held` ({row of df: share}), or None.

    It returns no less and is no more volatile, and has the lowest worst fall
    there is; where that is not lower, the highest return at no more risk. All
    the funds are chosen together: replacing them one by one stops as soon as
    no single swap helps, though several at once still would. Of the mixes
    that good, the one that moves the least money. The limits of the period
    and the two rules at the top hold, and no more of the money is taxed as
    debt than before, as returns here are before tax."""
    import pulp

    from swp_planner.core.models import tax_category
    from swp_planner.optimiser.allocate_funds import (
        _latest_risk,
        _within_fund_limits,
    )
    u = _Universe(df[_within_fund_limits(df, c.max_fund_std, c.max_fund_dd)],
                  is_equity)
    if not u.names:
        return None
    std, fall = _latest_risk(df)
    returns = [(df[k] * 100).to_dict() for k in ("adj_ret", "plan_ret") if k in df]
    returns.append(_in_years(returns[0], _ahead(df), c))
    debt = df["Fund Type"].map(
        lambda t: float(tax_category(str(t)) == "debt")).to_dict()
    now_std = _at(held, (std * 100).to_dict())
    now_fall = _at(held, (fall * 100).to_dict())
    now_ret = _at(held, returns[0])

    def solve(goal: str, most_fall: float, least_ret: float = 0.0):
        p = pulp.LpProblem("Better", pulp.LpMinimize)
        w, _ = _shares(p, u, c)
        dip, ret = _total(w, u.fall), _total(w, returns[0])
        if goal == "fall":
            p += dip + 1e-4 * _total(w, u.std)
        elif goal == "return":
            p += -ret
        else:
            bought = pulp.LpVariable.dicts("b", list(w), 0)
            for i in w:
                p += bought[i] >= w[i] - held.get(i, 0.0)
            p += pulp.lpSum(bought.values()) + 1e-3 * dip
        for r in returns:
            p += _total(w, r) >= _at(held, r) - 1e-6
        p += ret >= least_ret
        p += _total(w, u.std) <= now_std + 1e-6
        p += dip <= most_fall + 1e-6
        p += _total(w, debt) <= _at(held, debt) + 1e-6
        return _values(w) if _solved(p, 30, 1e-4) else None

    best = solve("fall", now_fall)
    if best is None:
        return None
    if now_fall - _at(best, u.fall) >= WORTH:
        return solve("least moved", _at(best, u.fall) + SAME) or best
    best = solve("return", now_fall)
    if best and _at(best, returns[0]) - now_ret >= WORTH:
        return solve("least moved", now_fall,
                     _at(best, returns[0]) - SAME) or best
    return None


def trade_off(u: _Universe, c, asked: List[float], best: float) -> List[tuple]:
    """[(return, volatility, worst fall, riskiest fund's volatility and fall)]
    from below the lowest return asked for to above the highest: what each
    step of return costs, under the limits on concentration of `c`."""
    steps = {round(min(asked) - 0.3 + 0.1 * k, 2)
             for k in range(round((max(asked) - min(asked)) * 10) + 9)}
    rows = []
    for ret in sorted(steps | {round(r, 4) for r in asked}):
        got = least_risk(u, c, ret) if 0 < ret <= best else None
        if got:
            x, _ = got
            rows.append((ret, _at(x, u.std), _at(x, u.fall),
                         max(u.std[i] for i in x), max(u.fall[i] for i in x)))
    return rows


def best_mixes(periods: list, df: pd.DataFrame, is_equity,
               say=print, table: bool = True) -> List[dict]:
    """For each period either {"weights", "limits"} or {"error"}. Limits are
    in percent, rounded up, under the names in LIMITS. `table`: whether to say
    what other returns cost, which takes most of the time."""
    u = _Universe(df, is_equity)
    out: List[dict] = [{} for _ in periods]
    ready, same = [], {}
    for k, c in enumerate(periods):
        ret = c.min_return * 100
        years = f"Years {c.year_from}-{c.year_to}"
        top = _find(u, c, "return")
        if top is None:
            out[k]["error"] = (
                f"{len(df)} funds are too few to share the money out. Raise "
                "the most allowed per fund, type or AMC, or lower Min Hist Y or "
                "Min Eq%.")
            continue
        best = earns(top, u, c)
        got = least_risk(u, c, ret)
        if got is None:
            out[k]["error"] = (
                f"{ret:.2f}% was asked for, but these funds can return at most "
                f"{math.floor(best * 100 + 1e-6) / 100:.2f}% a year with this "
                "much allowed per fund, type and AMC. Lower Min Ret%, or raise "
                "those.")
            continue
        ready.append((k, c, ret, *got))
        # Periods with the same limits on concentration share one table
        key = (c.max_per_fund, c.min_per_fund, c.max_per_type,
               c.max_per_amc, c.min_equity_frac)
        same.setdefault(key, (c, best, {}))[2].setdefault(
            round(ret, 4), []).append(years)
    for c, best, asked in same.values() if table else ():
        say("\n  What a higher or lower return costs")
        say("    Min Ret%    Vol%   Fall%   Riskiest fund: Vol%   Fall%")
        whole = copy.copy(c)            # one table for all, over the whole plan
        whole.year_from, whole.year_to = 1, 30
        for r, *x in trade_off(u, whole, list(asked), best):
            mark = f"  <- {', '.join(asked[r])}" if r in asked else ""
            say(f"    {r:7.2f} {x[0]:7.2f} {x[1]:7.2f} {x[2]:20.2f} "
                f"{x[3]:7.2f}{mark}")
    if not ready:
        return out
    mixes = (_together(u, [(c, ret, need) for _, c, ret, _, need in ready])
             if len(ready) > 1 else None) or [x for *_, x, _ in ready]
    say("")
    before = None
    for (k, c, *_), x in zip(ready, mixes, strict=True):
        found = (_at(x, u.std), _at(x, u.fall),
                 max(u.std[i] for i in x), max(u.fall[i] for i in x))
        out[k]["weights"] = {u.names[i]: v for i, v in x.items()}
        out[k]["limits"] = dict(zip(LIMITS, map(_up, found), strict=True))
        moves = "" if before is None else (
            f"; {100 * sum(max(0.0, v - before.get(i, 0)) for i, v in x.items()):.0f}%"
            " of the money changes funds from the period before")
        say(f"  Years {c.year_from}-{c.year_to}: {len(x)} funds, return "
            f"{_at(x, u.ret):.2f}%, volatility {found[0]:.2f}%, worst fall "
            f"{found[1]:.2f}%{moves}")
        before = x
    return out
