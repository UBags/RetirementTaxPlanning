#!/usr/bin/env python3
# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""One score for return, stability, risk-adjusted return, losses and credit.

    python3 scripts/combined_score.py              # score today's funds
    python3 scripts/combined_score.py --backtest   # did the formula work before?

FIVE PILLARS, each 0-100, the first four as percentiles among funds of the same
type (debt, equity, hybrid, other):

    stability   spread of rolling 24/36/60-month returns, and, except for debt
                funds, the worst of them                         COUNTS DOUBLE
    return      mean of those returns above risk-free
    ratio       Sharpe and Sortino, 10 years
    loss        Calmar and Max_DD, 10 years
    credit      ratings (70%) and issuer concentration (30%), as in fund_score

A DEBT FUND'S WORST RETURN IS LEFT OUT OF STABILITY: it is mostly a past
default, and credit judges the same risk from the paper held now.

SHARPE AND SORTINO SHARE ONE VOTE, and so do Calmar and Max_DD, because they
rank funds almost identically (Eling and Schuhmacher, 2007). As separate terms
one opinion would be counted twice.

THE PILLARS ARE MULTIPLIED, NOT ADDED: the score is their weighted geometric
mean, so a very good return cannot buy off a very bad loss record.

THE WEIGHTS WERE FIXED BEFORE THE BACKTEST WAS EVER RUN on real funds. Changing
them to suit its results would turn it from a test into a fit.

CREDIT COUNTS IN PROPORTION TO THE DEBT A FUND HOLDS, and it is here because
NAVs cannot show it. Paper that rarely trades has smooth prices, which flatters
every ratio above until the default (Getmansky, Lo and Makarov, 2004).

"top%" says how often a fund stays in the top tenth of its type when the
weights are varied at random. A fund that needs one particular set of weights
is not a robust choice.

THE BACKTEST scores funds every three months, from the 12 years before each
date, and looks at the 12 months after it (--forward for another period).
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
HISTORY = 24 + 120                      # months a fund must have
RATIO_MONTHS = 120
NAV_PILLARS = ["return", "stability", "ratio", "loss"]
FLOOR = 10.0            # a pillar's lowest value, so that one bad rank hurts
#                         a great deal without making the others irrelevant
MIN_GROUP = 10
WEIGHTS = {"return": 1.0, "stability": 2.0, "ratio": 1.0, "loss": 1.0,
           "credit": 1.0}
FORWARD = 12            # months over which a backtest cohort is judged
STEP = 3                # months between cohorts
SAME_SCHEME = 0.9995    # correlation of monthly returns, within a fund house
BLOW_UP = -0.05         # a debt fund's drawdown that is no rate move
DRAWS = 500
BOOT = 1000


# ── measures, all from month-end NAVs ───────────────────────────────────────

def measures(nav, rf, at):
    """One row per fund, using nothing later than `at`.

    nav: month ends x schemes. rf: monthly risk-free returns, same index.
    A fund with any month missing in the last HISTORY months is left out.
    """
    past = nav.loc[:at].iloc[-(HISTORY + 1):]
    if len(past) < HISTORY + 1:
        return pd.DataFrame()
    past = past.dropna(axis=1)
    r = rf.reindex(past.index)
    level = (1 + r).cumprod()
    out = pd.DataFrame(index=past.columns)
    for w, ends in WINDOWS.items():
        roll = ((past / past.shift(w)) ** (12 / w) - 1).iloc[-ends:]
        free = ((level / level.shift(w)) ** (12 / w) - 1).iloc[-ends:]
        out[f"mean_{w}"] = roll.mean()
        out[f"excess_{w}"] = roll.mean() - free.mean()
        out[f"std_{w}"] = roll.std()
        out[f"worst_{w}"] = roll.min()
    out = out.join(ratios(past.iloc[-(RATIO_MONTHS + 1):], r))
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
        / dd.abs().clip(lower=1e-3),
        "max_dd": dd})


# ── pillars and score ───────────────────────────────────────────────────────

def pillars(m, group, debt_worst=False):
    """The four NAV pillars, as percentiles within `group`.

    m["type"] says which funds are debt; `debt_worst` keeps their worst return
    in stability, only so that the backtest can compare.
    """
    def pct(col, high=True):
        return m[col].groupby(group).rank(pct=True, ascending=high) * 100

    def mean(*cols):
        return sum(cols) / len(cols)
    w = list(WINDOWS)
    spread = mean(*(pct(f"std_{x}", high=False) for x in w))
    worst = mean(*(pct(f"worst_{x}") for x in w))
    if not debt_worst:
        worst = worst.where(m["type"] != "debt", spread)
    return pd.DataFrame({
        "return": mean(*(pct(f"excess_{x}") for x in w)),
        "stability": mean(spread, worst),
        "ratio": mean(pct("sharpe"), pct("sortino")),
        "loss": mean(pct("calmar"), pct("max_dd"))})


def weight_frame(p):
    return pd.DataFrame({c: WEIGHTS[c] for c in p.columns}, index=p.index)


def combine(p, weights):
    """Weighted geometric mean. p and weights: funds x pillars, 0 weight = n/a."""
    logs = np.log(p.clip(lower=FLOOR).fillna(FLOOR))
    return np.exp((logs * weights).sum(axis=1) / weights.sum(axis=1))


def robustness(p, base, group, seed=1):
    """% of random weightings that leave a fund in the top tenth of its type."""
    rng = np.random.default_rng(seed)
    hits = pd.Series(0, index=p.index)
    for draw in rng.dirichlet(np.ones(p.shape[1]), DRAWS):
        s = combine(p, base * draw)
        hits += s.groupby(group).rank(pct=True) > 0.9
    return hits / DRAWS * 100


def kind_of(category):
    head = (canonical_category(category) or "").split(" - ")[0]
    return {"Debt Scheme": "debt", "Equity Scheme": "equity",
            "Hybrid Scheme": "hybrid", "Income": "debt", "Gilt": "debt",
            "Liquid": "debt", "Money Market": "debt", "Floating Rate": "debt",
            "Growth": "equity", "ELSS": "equity", "Balanced": "hybrid",
            }.get(head, "other")


# ── reading ─────────────────────────────────────────────────────────────────

def month_navs(conn, kind, upto):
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
                       AND s.last_date - s.first_date > 4000
                     GROUP BY 1, 2) x
              JOIN india.nav_adjusted a ON a.scheme_code = x.scheme_code
               AND a.nav_date = x.d AND a.kind = %s
             WHERE x.m + interval '1 month' - interval '1 day' <= %s
               AND x.d >= x.m + interval '1 month' - interval '8 days'
            """, (kind, kind, upto))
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

def score_today(nav, rf, info):
    """Every fund in `info` with enough history, best first within its type."""
    m = measures(nav, rf, nav.index[-1])
    m = m.join(info, how="inner")
    m["type"] = m["category"].map(kind_of)
    p = pillars(m, m["type"])
    p["credit"] = m["credit"]
    weights = weight_frame(p)
    weights["credit"] *= m["debt"]
    m = m.drop(columns="credit").join(p)
    m["score"] = combine(p, weights)
    m["top%"] = robustness(p, weights, m["type"])
    m["rank"] = m["score"].groupby(m["type"]).rank(ascending=False,
                                                   method="min").astype(int)
    m["cat_rank"] = m["score"].groupby(m["category"]).rank(
        ascending=False, method="min").astype(int)
    return m.sort_values(["type", "rank"])


def show_today(m, top):
    print("score = geometric mean of the pillars; top% = share of random "
          "weightings that keep the fund in the top tenth of its type\n"
          "credit ? = holds debt we have no ratings for, scored as the worst; "
          "- = holds almost none")
    for kind, g in m.groupby("type"):
        print(f"\n{kind.upper()}: {len(g)} funds with 12 years of history")
        t = g.head(top)
        c = [("-" if d < FS.CREDIT_MATERIAL_SHARE else "?" if not r
              else f"{v:.0f}") for v, d, r in zip(t["credit"], t["debt"],
                                                  t["rated"])]
        show = pd.DataFrame({
            "rank": t["rank"], "fund": t["fund"].str[:42],
            "category": t["category"].str.split(" - ").str[-1].str[:20],
            "score": t["score"].round(0), "top%": t["top%"].round(0),
            **{k: t[k].round(0) for k in NAV_PILLARS}})
        show[["score", "top%", *NAV_PILLARS]] = show[
            ["score", "top%", *NAV_PILLARS]].astype(int)
        show["credit"] = c
        show["avg_24m"] = (t["mean_24"] * 100).round(1)
        show["worst_24m"] = (t["worst_24"] * 100).round(1)
        show["max_dd"] = (t["max_dd"] * 100).round(1)
        print(show.to_string(index=False))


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
    p = pillars(m, m["type"])
    first = pillars(m, m["type"], debt_worst=True)
    m = m.join(p)
    m["combined"] = combine(p, weight_frame(p))
    m["equal"] = combine(p, weight_frame(p) * 0 + 1)
    m["worst_in"] = combine(first, weight_frame(first))
    no_loss = p.drop(columns="loss")
    m["no_loss"] = combine(no_loss, weight_frame(no_loss))
    m["pervar"] = sum((m[f"excess_{w}"] / m[f"std_{w}"] ** 2).groupby(
        m["type"]).rank(pct=True) for w in WINDOWS)
    return m


def backtest(nav, rf, info, forward=FORWARD, step=STEP):
    """One row per fund and cohort: predictors known then, and what followed."""
    out = []
    for i in range(len(nav.index) - 1 - forward, HISTORY - 1, -step):
        at = nav.index[i]
        m = measures(nav, rf, at)
        if m.empty:
            continue
        m = m.join(info, how="inner")
        past = nav.loc[:at, m.index].iloc[-(RATIO_MONTHS + 1):].pct_change()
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
          "max_dd": "Max_DD", "stability": "stability alone",
          "return": "past return alone", "pervar": "excess / variance"}
VARIANTS = {"equal": "equal weights", "worst_in": "debt: worst kept in",
            "no_loss": "no loss pillar"}
PREDICTORS = {"combined": "COMBINED SCORE", **SIMPLE, **VARIANTS}
OUTCOMES = {"fwd_sharpe": "Sharpe", "fwd_excess": "return",
            "fwd_std": "calmness", "fwd_max_dd": "Max_DD"}


def rank_correlations(b, by, forward=FORWARD, step=STEP, boot=BOOT, seed=1):
    """type -> (cohorts x predictors x outcomes, boot x predictors x outcomes).

    Rank correlations of predictor with outcome. `by` is what funds are ranked
    within: their type, or their category. The second array holds the mean over
    cohorts in each resampling of fund houses and of blocks of cohorts.
    """
    keys = ["cohort", *by]
    b = b.assign(fwd_std=-b["fwd_std"])         # so that more is better
    b = b[b.groupby(keys)["fund"].transform("size") >= 5]
    if b.empty:
        return {}
    cols = [*PREDICTORS, *OUTCOMES]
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
    k = len(PREDICTORS)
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
    """Every predictor's correlations, and the combined score's lead over it."""
    names = list(PREDICTORS)
    lo, hi = np.nanpercentile(boots, [5, 95], axis=0)
    lead = boots[:, [0], 0] - boots[:, :, 0]
    llo, lhi = np.nanpercentile(lead, [5, 95], axis=0)
    mean = np.nanmean(ic, axis=0)
    rows = {}
    for i, n in enumerate(names):
        row = {"Sharpe": f"{mean[i, 0]:+.2f} [{lo[i, 0]:+.2f},{hi[i, 0]:+.2f}]",
               "dates>0": f"{np.nanmean(ic[:, i, 0] > 0) * 100:.0f}%"}
        for j, o in list(enumerate(OUTCOMES.values()))[1:]:
            row[o] = f"{mean[i, j]:+.2f}"
        row["score's lead on Sharpe"] = "" if i == 0 else (
            f"{mean[0, 0] - mean[i, 0]:+.2f} [{llo[i]:+.2f},{lhi[i]:+.2f}]")
        rows[PREDICTORS[n]] = row
    return pd.DataFrame.from_dict(rows, orient="index")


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


def show_backtest(b, forward=FORWARD, step=STEP):
    if b.empty:
        print("no cohort has enough history")
        return
    dates = sorted(b["cohort"].unique())
    apart = separate(len(dates), forward, step)
    print(f"{len(dates)} dates from {dates[0]} to {dates[-1]}, each scored on "
          f"the 12 years before it and judged on the {forward} months after.\n"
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
    print(f"\nBY FIFTH of the measure within its category, 5 = best: median of "
          f"what followed, % a year\nblow-ups: % of funds that fell more than "
          f"{-BLOW_UP:.0%} (debt only)")
    for col in ("combined", "sharpe"):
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
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    out = a.out or str(FUNDS_DIR / ("combined_score_backtest.csv" if a.backtest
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
        res = backtest(month_navs(conn, "regular", upto), rf, schemes(conn),
                       a.forward)
        show_backtest(res, a.forward)
    else:
        res = score_today(month_navs(conn, "direct", upto), rf, credit(conn))
        show_today(res, a.top)
    conn.close()
    res.round(4).to_csv(out, index_label="code")
    print(f"\n{len(res):,} rows written to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
