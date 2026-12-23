#!/usr/bin/env python3
# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Rolling 24, 36 and 60-month returns of every fund, and the steadiest funds.

    python3 scripts/rolling_returns.py                    # rebuild, then rank
    python3 scripts/rolling_returns.py --rank-only
    python3 scripts/rolling_returns.py --rank-only --type equity

THE TABLE, india.fund_rolling_return, holds one row per scheme, window and
month end: the annualised return over the window ending there, and the
risk-free return over the same months. It covers every direct and regular
scheme from its first NAV. IDCW plans are left out, because their NAVs drop
with each payout. It is rebuilt whole, since a split found today changes every
earlier NAV of that scheme.

THE RANKING covers the Direct Growth funds in india.fund. At every month end a
fund has one rolling return per window; the mean and the standard deviation are
of those, over a look-back of --years:

    24-month returns at each month end of the last 10 years
    36-month returns at each month end of the last  7 years
    60-month returns at each month end of the last  5 years

EVERY FUND IS JUDGED ON THE SAME MONTHS. A fund launched two years ago has only
seen one kind of market, so its rolling returns hardly vary and it would win on
being young. The cost is history: 12 years for the first line, 10 for the
others. Direct plans began in January 2013, so longer look-backs leave nothing.
"""
from __future__ import annotations

import argparse
import pathlib
import sys

import pandas as pd

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from swp_planner.funddata.amfi_format import canonical_category  # noqa: E402
from swp_planner.ingest.nav_store import NavReader, default_dsn  # noqa: E402
from swp_planner.paths import FUNDS_DIR  # noqa: E402

WINDOWS = (24, 36, 60)
YEARS = (10, 7, 5)       # look-back for each window, in the same order
# Ranked high to low. pervar punishes variance hardest; retstd ignores what a
# risk-free fund would have earned, which flatters funds that barely beat one.
MEASURES = {"ratio": "(mean - risk-free) / std",
            "pervar": "(mean - risk-free) / variance",
            "retstd": "mean / std"}
MONTH_END_SLACK = 7     # days: a month counts if its last NAV is this near its end

SCHEMA = """
CREATE SCHEMA IF NOT EXISTS india;
CREATE TABLE IF NOT EXISTS india.fund_rolling_return (
    scheme_code     INTEGER          NOT NULL,
    window_months   SMALLINT         NOT NULL,
    month_end       DATE             NOT NULL,
    ret             DOUBLE PRECISION NOT NULL,   -- annualised, 0.07 is 7%
    rf              DOUBLE PRECISION,            -- risk-free, same months
    PRIMARY KEY (scheme_code, window_months, month_end)
)"""


def build(conn, rf_monthly, upto):
    """Rebuild the table from india.nav_adjusted. Returns the rows written.

    `rf_monthly` is a Series of monthly returns on month ends; `upto` is the
    last date the NAVs were loaded to, so an unfinished month is not used.
    """
    from psycopg2.extras import execute_values
    level = (1 + rf_monthly.sort_index()).cumprod()
    with conn, conn.cursor() as cur:
        cur.execute(SCHEMA)
        cur.execute("SET LOCAL work_mem = '256MB'")
        cur.execute("CREATE TEMP TABLE rf_level (m date PRIMARY KEY, "
                    "level float8) ON COMMIT DROP")
        execute_values(cur, "INSERT INTO rf_level VALUES %s",
                       [(d.date().replace(day=1), float(v))
                        for d, v in level.items()])
        # m is the first of the month, so that adding months is exact.
        cur.execute("""
            CREATE TEMP TABLE month_nav ON COMMIT DROP AS
            SELECT a.scheme_code, a.kind, x.m, a.nav::float8 AS nav
              FROM (SELECT scheme_code, kind,
                           date_trunc('month', nav_date)::date AS m,
                           max(nav_date) AS d
                      FROM india.nav_adjusted
                     WHERE kind IN ('direct', 'regular') AND nav > 0
                     GROUP BY 1, 2, 3) x
              JOIN india.nav_adjusted a
                ON a.scheme_code = x.scheme_code AND a.kind = x.kind
               AND a.nav_date = x.d
             WHERE x.m + interval '1 month' - interval '1 day' <= %s
               AND x.d >= x.m + interval '1 month' - %s * interval '1 day'
            """, (upto, MONTH_END_SLACK + 1))
        cur.execute("CREATE UNIQUE INDEX ON month_nav (scheme_code, m)")
        cur.execute("ANALYZE month_nav")
        cur.execute("TRUNCATE india.fund_rolling_return")
        cur.execute("""
            INSERT INTO india.fund_rolling_return
            SELECT e.scheme_code, w.n,
                   (e.m + interval '1 month' - interval '1 day')::date,
                   power(e.nav / s.nav, 12.0 / w.n) - 1,
                   power(re.level / rs.level, 12.0 / w.n) - 1
              FROM unnest(%s::int[]) AS w(n)
              JOIN month_nav e ON TRUE
              JOIN month_nav s ON s.scheme_code = e.scheme_code
               AND s.m = (e.m - w.n * interval '1 month')::date
              LEFT JOIN rf_level re ON re.m = e.m
              LEFT JOIN rf_level rs
                ON rs.m = (e.m - w.n * interval '1 month')::date
            """, (list(WINDOWS),))
        return cur.rowcount


def read(conn, years=YEARS):
    """Each india.fund fund's figures over each window's look-back."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT f.fund, f.category, r.scheme_code, r.window_months,
                   count(*), avg(r.ret), avg(r.rf), stddev_samp(r.ret),
                   min(r.ret), max(r.ret)
              FROM (SELECT DISTINCT ON (amfi_scheme_code) amfi_scheme_code,
                           COALESCE(amfi_name, label) AS fund, category
                      FROM india.fund WHERE amfi_scheme_code IS NOT NULL
                     ORDER BY amfi_scheme_code, last_fetched_date DESC) f
              JOIN india.fund_rolling_return r
                ON r.scheme_code = f.amfi_scheme_code
              JOIN unnest(%s::int[], %s::int[]) AS w(n, ends)
                ON w.n = r.window_months
             WHERE r.month_end > (date_trunc('month', (SELECT max(month_end)
                                  FROM india.fund_rolling_return))
                                  - (w.ends - 1) * interval '1 month'
                                  - interval '1 day')::date
             GROUP BY 1, 2, 3, 4""",
                    (list(WINDOWS), [12 * y for y in years]))
        return pd.DataFrame(cur.fetchall(), columns=[
            "fund", "category", "code", "window", "n", "mean", "rf", "std",
            "worst", "best"])


def rank(stats, years=YEARS):
    """One row per fund that has every month end in every window.

    Each rank_ column averages the fund's percentile (100 is best) across the
    three windows: the ratios themselves are not on one scale, since longer
    windows always vary less.
    """
    ends = stats["window"].map({w: 12 * y for w, y in zip(WINDOWS, years)})
    df = stats[(stats["n"] == ends) & (stats["std"] > 0)].copy()
    df["category"] = df["category"].map(canonical_category)
    for c in ("mean", "rf", "std", "worst", "best"):
        df[c] = df[c].astype(float) * 100
    df["ratio"] = (df["mean"] - df["rf"]) / df["std"]
    df["pervar"] = (df["mean"] - df["rf"]) / df["std"] ** 2
    df["retstd"] = df["mean"] / df["std"]
    wide = df.pivot(index=["fund", "category", "code"], columns="window",
                    values=["mean", "rf", "std", "worst", "best", "ratio",
                            "pervar", "retstd"])
    wide.columns = [f"{a}_{b}" for a, b in wide.columns]
    need = [f"ratio_{w}" for w in WINDOWS]
    if not set(need) <= set(wide.columns):
        return pd.DataFrame(columns=["fund", "category", "code"])
    wide = wide.dropna(subset=need).reset_index()
    for m in MEASURES:
        wide[f"rank_{m}"] = wide[[f"{m}_{w}" for w in WINDOWS]].rank(
            pct=True).mean(axis=1) * 100
    wide["rank_std"] = wide[[f"std_{w}" for w in WINDOWS]].rank(
        pct=True, ascending=False).mean(axis=1) * 100
    return wide.sort_values("rank_ratio", ascending=False)


def show(title, df, by, top, measure="ratio"):
    print(f"\n{title}")
    cols = [f"{a}_{w}" for a in (measure, "std", "mean") for w in WINDOWS]
    out = df.sort_values(by, ascending=False).head(top)
    print(out.assign(
        fund=out["fund"].str[:40],
        category=out["category"].fillna("").str.split(" - ").str[-1].str[:22])
        [["fund", "category", by, *cols, "worst_24"]]
        .round(2).to_string(index=False))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dsn", default=default_dsn())
    ap.add_argument("--rank-only", action="store_true",
                    help="use the table as it is")
    ap.add_argument("--type", default="",
                    help="only categories containing this, e.g. equity, "
                         "hybrid, 'corporate bond'")
    ap.add_argument("--years", type=int, nargs=3, default=YEARS,
                    metavar=("Y24", "Y36", "Y60"),
                    help="years of month ends averaged for the 24, 36 and "
                         "60-month returns (default 10 7 5)")
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--out", default=str(FUNDS_DIR / "rolling_returns.csv"))
    a = ap.parse_args(argv)

    import psycopg2
    conn = psycopg2.connect(a.dsn)
    if not a.rank_only:
        from swp_planner.funddata import get_funds_data as G
        G._nav_db = NavReader(a.dsn)
        upto = G._nav_db.loaded_to()
        if upto is None:
            print("the NAV tables are missing or half loaded; run "
                  "scripts/nav_update.py", file=sys.stderr)
            return 1
        rf = G.get_rf_monthly()
        print(f"NAVs up to {upto}; building india.fund_rolling_return ...")
        print(f"{build(conn, rf, upto):,} rolling returns stored")
        # A monthly rate past 1.5% (18% a year) is a data error, and it would
        # move every ratio.
        if not rf[rf.index >= "2010-01-01"].between(-0.001, 0.015).all():
            print("WARNING: the risk-free series has an implausible month")
    with conn.cursor() as cur:
        cur.execute("""SELECT window_months, count(DISTINCT scheme_code),
                       count(*), min(month_end), max(month_end)
                       FROM india.fund_rolling_return GROUP BY 1 ORDER BY 1""")
        for w, funds, n, lo, hi in cur.fetchall():
            print(f"  {w} months: {funds:>6,} schemes, {n:>9,} returns, "
                  f"{lo} to {hi}")

    stats = read(conn, a.years)
    conn.close()
    pick = stats["category"].fillna("").str.contains(a.type, case=False,
                                                     regex=False)
    df = rank(stats[pick], a.years)
    df.round(4).to_csv(a.out, index=False)
    print(f"\n{len(df):,} of {stats[pick]['code'].nunique():,} funds have "
          "the history needed"
          + (f"  (type: {a.type})" if a.type else ""))
    if df.empty:
        return 0
    for w, y in zip(WINDOWS, a.years):
        print(f"{w}-month returns: averaged over the {12 * y} month ends of "
              f"the last {y} years")
    print("mean and std are of the rolling returns; std, mean, worst in % a "
          "year\nrank = average percentile over the three windows, 100 is best")
    print("risk-free over these windows: " + ", ".join(
        f"{w}m {df[f'rf_{w}'].median():.2f}%" for w in WINDOWS))
    show(f"BEST {a.top} BY ROLLING SHARPE", df, "rank_ratio", a.top)
    for m in ("pervar", "retstd"):
        show(f"BEST {a.top} BY {MEASURES[m]}", df, f"rank_{m}", a.top, m)
    show(f"{a.top} WITH THE LEAST VARIANCE", df, "rank_std", a.top)
    print(f"\nall {len(df):,} written to {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
