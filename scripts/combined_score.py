#!/usr/bin/env python3
# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""One score for return, stability and losses, after a credit filter.

    python3 scripts/combined_score.py              # score today's funds
    python3 scripts/combined_score.py --backtest   # did the formula work before?

    score     = Sharpe x Sortino x Calmar / |Max_DD| x stability
    stability = (mean 36m rolling return - risk-free) / variance of the 36m
                x  mean 24m rolling return / std of the 24m

stability12 is the same stability with 12-month returns in both halves. It is
not in the score; the backtest and --rank-by can use it.

Sharpe, Sortino, Calmar and Max_DD cover 10 years; rolling returns are averaged
over 10 years (24m) and 7 (36m). Drawdowns under 0.1% count as 0.1%, because
most liquid funds have none and would divide by zero.

A FUND WITH ANY FACTOR AT OR BELOW ZERO RANKS UNDER ALL THE OTHERS, on its
lowest factor. Without this rule a negative Sharpe times a negative Sortino is
positive, and funds that lost to cash would look good.

ONLY THE ORDER MATTERS. The size of the score means nothing: it is a product of
six numbers on different scales. Compare within a category.

CREDIT IS A FILTER, NOT PART OF THE SCORE: 70% ratings and 30% issuer
concentration, as in fund_score. Below --min-credit a fund is removed, and so
is one whose debt nobody has rated. It applies to funds holding at least 15%
debt; less than that is mostly an equity fund's cash.
MIN_CREDIT is 65 because an all-AAA fund over the issuer cap can still reach
70 and a well-spread all-AA one 72, so only weaker paper than that fails.

THE BACKTEST scores funds every three months, from the 12 years before each
date (--lookback for fewer), and looks at the 12 months after it (--forward for another period).
  - Regular plans, whose NAVs go back to 2006, including schemes that closed.
    Money from one that closes within the period earns the median of its type
    from then on, so no fund is dropped for what happened to it.
  - Plans of one scheme count once.
  - The main test is WITHIN A CATEGORY. Across a whole type it is easy to look
    clever by knowing that liquid funds are calmer than gilt funds.
  - Intervals come from resampling fund houses and blocks of time together:
    funds of one house, and periods that overlap, are not separate evidence.
    They are widened because there are few separate periods.
  - It cannot test credit: no holdings are stored for those years. Categories
    are the latest ones, not those of the time.
"""
from __future__ import annotations

import argparse
import importlib.util
import pathlib
import sys

import numpy as np
import pandas as pd
from scipy.stats import t as student_t

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from swp_planner.fund_filters import fund_score as FS  # noqa: E402
from swp_planner.funddata.amfi_format import canonical_category  # noqa: E402
from swp_planner.ingest.nav_store import NavReader, default_dsn  # noqa: E402
from swp_planner.paths import FUNDS_DIR  # noqa: E402

WINDOWS = {24: 120, 36: 84, 60: 60}     # window: month ends averaged
ROLLS = {12: 120, **WINDOWS}            # 12 is only for stability12
LOOKBACK = 12           # years of history a fund must have
RATIO_MONTHS = 120
RATIO_WINDOWS = (12, 24, 36, 60)         # months; tested in the backtest only
FLOOR = 10.0            # a pillar's lowest value, so that one bad rank hurts
#                         a great deal without making the others irrelevant
MIN_GROUP = 10
PILLAR_WEIGHTS = {"return": 1.0, "stability": 2.0, "ratio": 1.0, "loss": 1.0}
FORWARD = 12            # months over which a backtest cohort is judged
STEP = 3                # months between cohorts
SAME_SCHEME = 0.9995    # correlation of monthly returns, within a fund house
BLOW_UP = -0.05         # a debt fund's drawdown that is no rate move
MIN_CREDIT = 65.0
CREDIT_DEBT_SHARE = 0.15
MIN_DRAWDOWN = 1e-3
BOOT = 1000


# ── measures, all from month-end NAVs ───────────────────────────────────────

def spans(lookback=LOOKBACK):
    """months of history, {window: month ends averaged}, months for ratios.

    A shorter look-back shortens every span to what fits.
    """
    h = 12 * lookback
    return h, {w: min(n, h - w) for w, n in ROLLS.items()}, min(
        RATIO_MONTHS, h - 24)


def measures(nav, rf, at, lookback=LOOKBACK):
    """One row per fund, using nothing later than `at`.

    nav: month ends x schemes. rf: monthly risk-free returns, same index.
    A fund with any month missing in the look-back is left out.
    """
    history, windows, months = spans(lookback)
    past = nav.loc[:at].iloc[-(history + 1):]
    if len(past) < history + 1:
        return pd.DataFrame()
    past = past.dropna(axis=1)
    r = rf.reindex(past.index)
    level = (1 + r).cumprod()
    out = pd.DataFrame(index=past.columns)
    for w, ends in windows.items():
        roll = ((past / past.shift(w)) ** (12 / w) - 1).iloc[-ends:]
        free = ((level / level.shift(w)) ** (12 / w) - 1).iloc[-ends:]
        out[f"mean_{w}"] = roll.mean()
        out[f"excess_{w}"] = roll.mean() - free.mean()
        out[f"std_{w}"] = roll.std()
        out[f"worst_{w}"] = roll.min()
    out = out.join(ratios(past.iloc[-(months + 1):], r))
    for w in RATIO_WINDOWS:
        out = out.join(ratios(past.iloc[-(w + 1):], r)[
            ["sharpe", "sortino", "calmar"]].add_suffix(f"_{w}"))
    return out


def ratios(nav, rf):
    """Sharpe, Sortino, Calmar and Max_DD of each column of month-end NAVs."""
    ret = nav.pct_change().iloc[1:]
    ex = ret.sub(rf.reindex(ret.index), axis=0)
    years = len(ret) / 12
    dd = (nav / nav.cummax() - 1).min()
    down = np.sqrt((ex.clip(upper=0) ** 2).mean() * 12)
    return pd.DataFrame({
        "sharpe": ex.mean() * 12 / (ex.std() * np.sqrt(12)).clip(lower=1e-4),
        "sortino": ex.mean() * 12 / down.clip(lower=1e-4),
        # Liquid funds never have a losing month; 0.1% stands in for theirs.
        "calmar": ((nav.iloc[-1] / nav.iloc[0]) ** (1 / years) - 1)
        / dd.abs().clip(lower=MIN_DRAWDOWN),
        "max_dd": dd, "vol": ex.std() * np.sqrt(12)})


# ── the score ───────────────────────────────────────────────────────────────

def factors(m):
    """The six numbers that are multiplied."""
    return pd.DataFrame({
        "sharpe": m["sharpe"], "sortino": m["sortino"], "calmar": m["calmar"],
        "per_dd": 1 / m["max_dd"].abs().clip(lower=MIN_DRAWDOWN),
        "excess36_var": m["excess_36"] / m["std_36"] ** 2,
        "ret24_std": m["mean_24"] / m["std_24"]})


def product(f):
    """Product of the factors; the lowest one where any is not positive."""
    low = f.min(axis=1)
    return f.prod(axis=1).where(low > 0, low.clip(upper=0))


def stability_part(m):
    return product(factors(m)[["excess36_var", "ret24_std"]])


def stability12(m):
    """The same formula with 12-month rolling returns in both halves.

    Ten years hold ten separate 12-month periods but only three of 36 months,
    so its spread is measured on more evidence.
    """
    return product(pd.DataFrame({
        "excess_var": m["excess_12"] / m["std_12"] ** 2,
        "ret_std": m["mean_12"] / m["std_12"]}))


def pillar_score(m, group):
    """The earlier score, kept for the backtest to compare with: a weighted
    geometric mean of four percentile pillars. Returns it and the pillars."""
    def pct(col, high=True):
        return m[col].groupby(group).rank(pct=True, ascending=high) * 100

    def mean(*cols):
        return sum(cols) / len(cols)
    w = list(WINDOWS)
    spread = mean(*(pct(f"std_{x}", high=False) for x in w))
    worst = mean(*(pct(f"worst_{x}") for x in w)).where(
        m["type"] != "debt", spread)
    p = pd.DataFrame({
        "return": mean(*(pct(f"excess_{x}") for x in w)),
        "stability": mean(spread, worst),
        "ratio": mean(pct("sharpe"), pct("sortino")),
        "loss": mean(pct("calmar"), pct("max_dd"))})
    w = pd.Series(PILLAR_WEIGHTS)
    logs = np.log(p.clip(lower=FLOOR))
    return np.exp((logs * w).sum(axis=1) / w.sum()), p


def app_score(m):
    """The mix fund_rank.py used for every fund until Dec 2026, and still uses
    for equity, without its credit multiplier.

    Its history term is the same for every fund here, so it is left out.
    """
    small = m.groupby("category")["type"].transform("size") < FS.MIN_PEERS
    group = m["category"].where(~small, m["type"])

    def pct(col, high=True):
        return m[col].groupby(group).rank(pct=True, ascending=high)
    w = FS.WEIGHTS
    return (w["risk_adjusted"] * pct("sortino") + w["drawdown"] * pct("calmar")
            + w["volatility"] * pct("vol", high=False)).round(9)


def kind_of(category):
    head = (canonical_category(category) or "").split(" - ")[0]
    return {"Debt Scheme": "debt", "Equity Scheme": "equity",
            "Hybrid Scheme": "hybrid", "Income": "debt", "Gilt": "debt",
            "Liquid": "debt", "Money Market": "debt", "Floating Rate": "debt",
            "Growth": "equity", "ELSS": "equity", "Balanced": "hybrid",
            }.get(head, "other")


# ── reading ─────────────────────────────────────────────────────────────────

def month_navs(conn, kind, upto, lookback=LOOKBACK):
    """Month-end NAVs of growth plans: months x scheme codes."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT x.scheme_code, x.m, a.nav::float8
              FROM (SELECT n.scheme_code,
                           date_trunc('month', n.nav_date)::date AS m,
                           max(n.nav_date) AS d
                      FROM india.nav_adjusted n
                      JOIN india.nav_scheme s USING (scheme_code)
                     WHERE n.kind = %s AND n.nav > 0
                       AND concat_ws(' ', s.option, s.alt_name, s.plan, s.name)
                           ~* 'growth|cumulative|appreciation|etf'
                       AND concat_ws(' ', s.option, s.alt_name) !~* 'bonus'
                       AND s.last_date - s.first_date > %s
                     GROUP BY 1, 2) x
              JOIN india.nav_adjusted a ON a.scheme_code = x.scheme_code
               AND a.nav_date = x.d AND a.kind = %s
             WHERE x.m + interval '1 month' - interval '1 day' <= %s
               AND x.d >= x.m + interval '1 month' - interval '8 days'
            """, (kind, 365 * (lookback - 1), kind, upto))
        df = pd.DataFrame(cur.fetchall(), columns=["code", "m", "nav"])
    wide = df.pivot(index="m", columns="code", values="nav")
    wide.index = pd.to_datetime(wide.index) + pd.offsets.MonthEnd(0)
    return wide.asfreq("ME")


def schemes(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT scheme_code, name, category, first_date, "
                    "coalesce(amc, split_part(name, ' ', 1)) "
                    "FROM india.nav_scheme")
        return pd.DataFrame(cur.fetchall(), columns=[
            "code", "fund", "category", "first", "amc"]).set_index("code")


def credit(conn):
    """code -> fund, category, credit 0-100, debt share, whether it is known."""
    spec = importlib.util.spec_from_file_location(
        "fund_rank", _ROOT / "scripts" / "fund_rank.py")
    rank = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rank)
    rows = {}
    for f in rank.stored_funds(conn):
        code = f["amfi_scheme_code"]
        if not code or (code in rows and rows[code]["as_on"] >= f["as_on"]):
            continue
        share = f["debt_share"]
        rows[code] = dict(
            as_on=f["as_on"], fund=f["amfi_name"] or f["label"],
            category=canonical_category(f["category"]) or "Unknown",
            # Unrated paper has no known issuers either. That is not the same
            # as having none over the cap, so it earns nothing for it.
            credit=0.7 * FS.credit_quality(f["bands"])
            + 0.3 * FS.breach_penalty(f["issuer_exposures"])
            if f["has_credit"] else 0.0,
            debt=1.0 if share is None else min(1.0, max(0.0, share)),
            rated=f["has_credit"])
    return pd.DataFrame.from_dict(rows, orient="index")


# ── today ───────────────────────────────────────────────────────────────────

def score_today(nav, rf, info, min_credit=MIN_CREDIT, by="score"):
    """Every fund in `info` with enough history, best first in its category.

    Funds that fail the credit filter are kept, unranked, with passed=False.
    """
    m = measures(nav, rf, nav.index[-1]).join(info, how="inner")
    m["type"] = m["category"].map(kind_of)
    m["stability"] = stability_part(m)
    m["stability12"] = stability12(m)
    m["score"] = product(factors(m))
    m["passed"] = ((m["debt"] < CREDIT_DEBT_SHARE)
                   | (m["rated"] & (m["credit"].round(1) >= min_credit)))
    ok = m[m["passed"]]
    for col, group in (("rank", "type"), ("cat_rank", "category")):
        m[col] = ok.groupby(group)[by].rank(ascending=False, method="min")
    return m.sort_values(["type", "category", "cat_rank", by],
                         ascending=[True, True, True, False])


def show_today(m, top, min_credit=MIN_CREDIT, by="score"):
    out = m[~m["passed"]]
    print(f"\nREMOVED for a credit score under {min_credit:g}, or none: "
          f"{len(out)} of {len(m)}")
    for kind, g in out.groupby("type"):
        print(f"\n{kind}")
        for r in g.sort_values("credit").itertuples():
            why = f"{r.credit:5.1f}" if r.rated else "    ?"
            print(f"{why}  {r.fund[:50]:50}  {r.category.split(' - ')[-1]}")
    print(f"\nBEST {top} IN EACH CATEGORY, by {by}. 'of' = funds left in it")
    for kind, g in m[m["passed"]].groupby("type"):
        g = g.assign(of=g.groupby("category")["score"].transform("size"))
        t = g[g["cat_rank"] <= top]
        print(f"\n{kind.upper()}\n" + pd.DataFrame({
            "category": t["category"].str.split(" - ").str[-1].str[:22],
            "rank": t["cat_rank"].astype(int), "of": t["of"],
            "fund": t["fund"].str[:44],
            "score": t["score"].map("{:.3g}".format),
            "stability": t["stability"].map("{:.3g}".format),
            "stab_12m": t["stability12"].map("{:.3g}".format),
            "sharpe": t["sharpe"].round(2), "sortino": t["sortino"].round(2),
            "calmar": t["calmar"].round(2),
            "max_dd": (t["max_dd"] * 100).round(1),
            "avg_24m": (t["mean_24"] * 100).round(1),
            "worst_24m": (t["worst_24"] * 100).round(1),
            "credit": [f"{c:.0f}" if d >= CREDIT_DEBT_SHARE else "-"
                       for c, d in zip(t["credit"], t["debt"])]}
        ).to_string(index=False))


# ── backtest ────────────────────────────────────────────────────────────────

def one_per_scheme(ret, info):
    """Codes to keep: the oldest of each set of plans of one scheme, which
    share its name or move as one."""
    keep = []
    for _, g in info.groupby("amc"):
        g = g.sort_values("first")
        codes, name = list(g.index), list(g["fund"].str.lower().str.strip())
        c = np.atleast_2d(np.corrcoef(ret[codes].to_numpy().T))
        kept = []
        for i in range(len(codes)):
            if not any(c[i, j] > SAME_SCHEME or name[i] == name[j]
                       for j in kept):
                kept.append(i)
        keep += [codes[i] for i in kept]
    return keep


def outcome(nav, rf, at, kinds, forward=FORWARD):
    """What happened over the `forward` months after `at`, for every fund in
    `kinds` (code -> type). See the module docstring on schemes that closed."""
    after = nav.loc[at:, kinds.index].iloc[:forward + 1]
    ret = after.ffill().pct_change().where(after.notna()).iloc[1:]
    gone = after.iloc[1:].bfill().isna()        # nothing from here on
    median = ret.T.groupby(kinds).median().T
    fill = pd.DataFrame({c: median[k] for c, k in kinds.items()})
    # A missing month inside a life is flat; the next NAV catches up.
    ret = ret.where(~gone, fill).fillna(0.0)
    path = pd.concat([pd.DataFrame(1.0, [at], ret.columns), (1 + ret).cumprod()])
    k = ratios(path, rf)
    free = (1 + rf.reindex(ret.index)).prod() ** (12 / forward)
    return pd.DataFrame({
        "fwd_sharpe": k["sharpe"],
        "fwd_excess": path.iloc[-1] ** (12 / forward) - free,
        "fwd_std": ret.std() * np.sqrt(12),
        "fwd_max_dd": k["max_dd"], "closed": gone.any()})


def add_scores(m):
    """Every predictor the backtest compares, from the measures in `m`."""
    old, p = pillar_score(m, m["type"])
    m = m.drop(columns=p.columns, errors="ignore").join(p)
    m["pillars"] = old
    m["combined"] = product(factors(m))
    m["stability_part"] = stability_part(m)
    m["stability12"] = stability12(m)
    m["app"] = app_score(m)
    m["pervar"] = sum((m[f"excess_{w}"] / m[f"std_{w}"] ** 2).groupby(
        m["type"]).rank(pct=True) for w in WINDOWS)
    return m


def backtest(nav, rf, info, forward=FORWARD, step=STEP, lookback=LOOKBACK):
    """One row per fund and cohort: predictors known then, and what followed."""
    out = []
    history, _, months = spans(lookback)
    for i in range(len(nav.index) - 1 - forward, history - 1, -step):
        at = nav.index[i]
        m = measures(nav, rf, at, lookback)
        if m.empty:
            continue
        m = m.join(info, how="inner")
        past = nav.loc[:at, m.index].iloc[-(months + 1):].pct_change()
        m = m.loc[one_per_scheme(past.iloc[1:], m)]
        m["type"] = m["category"].map(kind_of)
        m = m[m.groupby("type")["fund"].transform("size") >= MIN_GROUP]
        if m.empty:
            continue
        m = add_scores(m)
        res = m.join(outcome(nav, rf, at, m["type"], forward))
        res["cohort"] = at.date()
        out.append(res)
    return pd.concat(out[::-1]) if out else pd.DataFrame()


SIMPLE = {"sharpe": "Sharpe", "sortino": "Sortino", "calmar": "Calmar",
          "max_dd": "Max_DD", "stability": "low spread alone",
          "return": "past return alone", "pervar": "excess / variance"}
VARIANTS = {"stability_part": "stability, 24m & 36m",
            "stability12": "stability, 12m",
            "pillars": "earlier pillar score",
            "app": "older fund_rank mix"}
RATIOS = {f"{k}_{w}": f"{k.capitalize()} {w}m"
          for k in ("sharpe", "sortino", "calmar") for w in RATIO_WINDOWS}
PREDICTORS = {"combined": "COMBINED SCORE", **SIMPLE, **VARIANTS}
MARKET = ("combined", "stability_part", "stability12", "sharpe", "max_dd")
OUTCOMES = {"fwd_sharpe": "Sharpe", "fwd_excess": "return",
            "fwd_std": "calmness", "fwd_max_dd": "Max_DD"}


def rank_correlations(b, by, forward=FORWARD, step=STEP, boot=BOOT, seed=1,
                      predictors=None):
    """type -> (cohorts x predictors x outcomes, boot x predictors x outcomes).

    Rank correlations of predictor with outcome. `by` is what funds are ranked
    within: their type, or their category. The second array holds the mean over
    cohorts in each resampling of fund houses and of blocks of cohorts.
    """
    predictors = predictors or PREDICTORS
    keys = ["cohort", *by]
    b = b.assign(fwd_std=-b["fwd_std"])         # so that more is better
    b = b[b.groupby(keys)["fund"].transform("size") >= 5]
    if b.empty:
        return {}
    cols = [*predictors, *OUTCOMES]
    g = b.groupby(keys)
    r = g[cols].rank(pct=True)
    r = r - r.groupby([b[k] for k in keys]).transform("mean")
    rng = np.random.default_rng(seed)
    block = -(-forward // step)
    out = {}
    for kind, idx in b.groupby("type").indices.items():
        sub, rk = b.iloc[idx], r.iloc[idx].to_numpy()
        house, names = pd.factorize(sub["amc"])
        w = rng.multinomial(len(names), np.full(len(names), 1 / len(names)),
                            size=boot).astype(float)
        w = np.vstack([np.ones(len(names)), w])     # row 0: as observed
        cohorts = sorted(sub["cohort"].unique())
        ic = np.stack([_corr(rk[(sub["cohort"] == c).to_numpy()],
                             w[:, house[(sub["cohort"] == c).to_numpy()]])
                       for c in cohorts], axis=1)
        n = len(cohorts)
        length = min(block, n)
        starts = rng.integers(0, n, (boot, -(-n // length)))
        pick = ((starts[:, :, None] + np.arange(length)) % n).reshape(
            boot, -1)[:, :n]
        boots = np.nanmean(ic[1:][np.arange(boot)[:, None], pick], axis=1)
        # Resampling a handful of periods understates the doubt. Widen as
        # Student's t would for the periods that do not overlap.
        k = max(2, separate(n, forward, step))
        wider = student_t.ppf(0.95, k - 1) / 1.645 * np.sqrt(k / (k - 1))
        centre = np.nanmean(ic[0], axis=0)
        out[kind] = (ic[0], centre + (boots - centre) * wider)
    return out


def separate(dates, forward, step):
    """How many of `dates` evenly spaced periods do not overlap."""
    return 1 + (dates - 1) * step // forward


def _corr(rk, w):
    """Weighted correlations: weightings x predictors x outcomes."""
    k = rk.shape[1] - len(OUTCOMES)
    w = w / np.maximum(w.sum(axis=1, keepdims=True), 1e-12)
    mean = w @ rk
    var = w @ rk ** 2 - mean ** 2
    cov = np.stack([w @ (rk[:, :k] * rk[:, [k + j]])
                    for j in range(len(OUTCOMES))], axis=2)
    cov -= mean[:, :k, None] * mean[:, None, k:]
    sd = np.sqrt(np.clip(var, 0, None))
    with np.errstate(divide="ignore", invalid="ignore"):
        c = cov / (sd[:, :k, None] * sd[:, None, k:])
    return np.where(np.isfinite(c), c, np.nan)


def _table(ic, boots):
    """Every predictor's correlations, and its lead over plain Sharpe."""
    names = list(PREDICTORS)
    base = names.index("sharpe")
    lo, hi = np.nanpercentile(boots, [5, 95], axis=0)
    lead = boots[:, :, 0] - boots[:, [base], 0]
    llo, lhi = np.nanpercentile(lead, [5, 95], axis=0)
    mean = np.nanmean(ic, axis=0)
    rows = {}
    for i, n in enumerate(names):
        row = {"Sharpe": f"{mean[i, 0]:+.2f} [{lo[i, 0]:+.2f},{hi[i, 0]:+.2f}]",
               "dates>0": f"{np.nanmean(ic[:, i, 0] > 0) * 100:.0f}%"}
        for j, o in list(enumerate(OUTCOMES.values()))[1:]:
            row[o] = f"{mean[i, j]:+.2f}"
        row["lead over Sharpe"] = "" if i == base else (
            f"{mean[i, 0] - mean[base, 0]:+.2f} [{llo[i]:+.2f},{lhi[i]:+.2f}]")
        rows[PREDICTORS[n]] = row
    return pd.DataFrame.from_dict(rows, orient="index")


def by_market(b):
    """Mean rank correlation with the following return, for dates followed by
    a period in which the median fund of the type beat cash, and the others.

    A rising market lifts risky funds most, so a measure that prefers calm
    ones can look bad for no fault of its own.
    """
    rows = {}
    for kind, (ic, _) in rank_correlations(b, ["type", "category"],
                                           boot=2).items():
        g = b[b["type"] == kind]
        size = g.groupby(["cohort", "category"])["fund"].transform("size")
        dates = sorted(g.loc[size >= 5, "cohort"].unique())
        rose = (g.groupby("cohort")["fwd_excess"].median() > 0).reindex(dates)
        for label, pick in (("rose", rose), ("fell", ~rose)):
            if pick.any():
                got = np.nanmean(ic[pick.to_numpy()], axis=0)
                rows[(kind, label)] = {"dates": int(pick.sum()), **{
                    PREDICTORS[p]: round(got[i, 1], 2)
                    for i, p in enumerate(PREDICTORS) if p in MARKET}}
    return pd.DataFrame.from_dict(rows, orient="index")


def windows_table(b, forward=FORWARD, step=STEP):
    """Sharpe, Sortino and Calmar over several windows, against the usual one.

    With a dozen tries the best looks good by luck. So the brackets hold for
    ALL of them together: in nine tests out of ten, not one of the dozen would
    show a lead that is not there.
    """
    names = {"sharpe": "usual Sharpe", **RATIOS}
    out = {}
    for kind, (ic, boots) in rank_correlations(
            b, ["type", "category"], forward, step, predictors=names).items():
        mean = np.nanmean(ic[:, :, 0], axis=0)
        lead = mean - mean[0]
        dev = boots[:, :, 0] - boots[:, [0], 0] - lead
        se = np.nanstd(dev, axis=0)
        real = se > 1e-9                        # the usual one is among them
        c = np.nanquantile((np.abs(dev[:, real]) / se[real]).max(axis=1), 0.9)
        out[kind] = pd.DataFrame({
            "rank corr": [f"{x:+.2f}" for x in mean],
            "dates>0": [f"{x * 100:.0f}%" for x in np.nanmean(
                ic[:, :, 0] > 0, axis=0)],
            "lead over usual Sharpe": [
                f"{x:+.2f} [{x - c * e:+.2f},{x + c * e:+.2f}]" if ok
                else "same" for x, e, ok in zip(lead, se, real)],
            "": ["BETTER" if ok and x - c * e > 0 else
                 "worse" if ok and x + c * e < 0 else ""
                 for x, e, ok in zip(lead, se, real)]},
            index=list(names.values()))
    return out


def verdict(ic, boots):
    """Plain words, by a rule fixed before any real result was seen."""
    lo, hi = np.nanpercentile(boots[:, 0, 0], [5, 95])
    if lo <= 0:
        return ("NOT SHOWN TO WORK: the interval for the combined score "
                "includes zero" if hi >= 0 else "MISLEADING: it pointed the "
                "wrong way")
    lead = boots[:, [0], 0] - boots[:, 1:1 + len(SIMPLE), 0]
    llo, lhi = np.nanpercentile(lead, [5, 95], axis=0)
    names = list(SIMPLE.values())
    worse = [n for n, h in zip(names, lhi) if h < 0]
    better = [n for n, x in zip(names, llo) if x > 0]
    if worse:
        return "WORKS, BUT A SIMPLER MEASURE IS BETTER: " + ", ".join(worse)
    return "WORKS. Clearly better than: " + (", ".join(better) or "none of "
                                             "the simple measures")


def show_backtest(b, forward=FORWARD, step=STEP, lookback=LOOKBACK):
    if b.empty:
        print("no cohort has enough history")
        return
    dates = sorted(b["cohort"].unique())
    apart = separate(len(dates), forward, step)
    print(f"{len(dates)} dates from {dates[0]} to {dates[-1]}, each scored on "
          f"the {lookback} years before it and judged on the {forward} months after.\n"
          f"Only {apart} of those periods do not overlap: that is how much "
          "independent evidence there is.")
    if apart < 6:
        print("TOO FEW for a verdict that can be relied on.")
    n = b.groupby(["type", "cohort"]).agg(funds=("fund", "size"))
    print("\nfunds per date (min-max), and how many different ones closed")
    n = n.groupby("type").agg(fewest=("funds", "min"), most=("funds", "max"))
    n["closed"] = b[b["closed"].astype(bool)].groupby("type")["fund"].nunique()
    print(n.fillna(0).astype(int).to_string())
    print("\nRANK CORRELATION with what followed: 1 perfect, 0 useless, "
          "negative misleading.\nBrackets: 90% interval. The main test is the "
          "following Sharpe, within each category.")
    for by, title in ((["type", "category"], "WITHIN EACH CATEGORY"),
                      (["type"], "within each type (easier; see --help)")):
        for kind, (ic, boots) in rank_correlations(b, by, forward,
                                                   step).items():
            print(f"\n{kind.upper()}, {title}\n{_table(ic, boots).to_string()}")
            if len(by) == 2:
                print("=> " + verdict(ic, boots))
    print("\nWHICH WINDOW FOR THE RATIOS? Rank correlation with the following "
          "Sharpe, within a\ncategory. Brackets allow for trying "
          f"{len(RATIOS)} at once; only BETTER counts as a finding.\nThe usual "
          f"Sharpe covers {spans(lookback)[2]} months.")
    for kind, t in windows_table(b, forward, step).items():
        print(f"\n{kind.upper()}\n{t.to_string()}")
    print("\nBY MARKET: rank correlation with the following RETURN, within a "
          "category,\nwhen the median fund of the type beat cash (rose) or did "
          "not (fell)")
    print(by_market(b).to_string())
    print(f"\nBY FIFTH of the measure within its category, 5 = best: median of "
          f"what followed, % a year\nblow-ups: % of funds that fell more than "
          f"{-BLOW_UP:.0%} (debt only)")
    for col in ("combined", "stability_part", "stability12", "sharpe"):
        print(f"\nby {PREDICTORS[col]}\n{fifths(b, col).to_string()}")


def fifths(b, col):
    keys = ["cohort", "type", "category"]
    b = b[b.groupby(keys)["fund"].transform("size") >= 5]
    f = np.ceil(b.groupby(keys)[col].rank(pct=True) * 5).astype(int)
    d = pd.DataFrame({
        "type": b["type"], "fifth": f, "cohort": b["cohort"],
        "return": b["fwd_excess"] * 100, "std": b["fwd_std"] * 100,
        "Max_DD": b["fwd_max_dd"] * 100,
        "blow-ups": (b["fwd_max_dd"] < BLOW_UP).where(b["type"] == "debt")
        * 100.0})
    # Medians, since one wound-up fund's repayment can show as +200%. Each
    # date counts once, however many funds it has.
    g = d.groupby(["type", "fifth", "cohort"])
    t = g[["return", "std", "Max_DD"]].median().assign(**{"blow-ups": g["blow-ups"].mean()}).groupby(
        ["type", "fifth"]).mean()
    return t.round(2)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dsn", default=default_dsn())
    ap.add_argument("--backtest", action="store_true")
    ap.add_argument("--forward", type=int, default=FORWARD, metavar="MONTHS",
                    help="backtest: months each date is judged on")
    ap.add_argument("--top", type=int, default=3,
                    help="funds to show in each category")
    ap.add_argument("--rank-by", default="score",
                    choices=["score", "stability", "stability12", "sharpe"])
    ap.add_argument("--lookback", type=int, default=LOOKBACK, metavar="YEARS",
                    help="backtest: history used, 7 to 12. A shorter one lets "
                    "it start judging earlier: 7 starts in 2013")
    ap.add_argument("--min-credit", type=float, default=MIN_CREDIT)
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    if not 7 <= a.lookback <= LOOKBACK:
        ap.error("--lookback must be 7 to 12")
    out = a.out or str(FUNDS_DIR / (f"combined_score_backtest_{a.lookback}y.csv"
                                    if a.backtest
                                    else "combined_score.csv"))

    import psycopg2

    from swp_planner.funddata import get_funds_data as G
    G._nav_db = NavReader(a.dsn)
    upto = G._nav_db.loaded_to()
    if upto is None:
        print("the NAV tables are missing or half loaded; run "
              "scripts/nav_update.py", file=sys.stderr)
        return 1
    rf = G.get_rf_monthly()
    conn = psycopg2.connect(a.dsn)
    print(f"NAVs up to {upto}; reading month ends ...")
    if a.backtest:
        res = backtest(month_navs(conn, "regular", upto, a.lookback), rf,
                       schemes(conn), a.forward, lookback=a.lookback)
        show_backtest(res, a.forward, lookback=a.lookback)
    else:
        res = score_today(month_navs(conn, "direct", upto), rf, credit(conn),
                          a.min_credit, a.rank_by)
        show_today(res, a.top, a.min_credit, a.rank_by)
    conn.close()
    res.round(4).to_csv(out, index_label="code")
    print(f"\n{len(res):,} rows written to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
