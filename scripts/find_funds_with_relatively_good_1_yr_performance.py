#!/usr/bin/env python3
# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Which funds' latest 1-year return keeps up with their 5Y and 7Y CAGR?

    python3 scripts/find_funds_with_relatively_good_1_yr_performance.py
    python3 scripts/find_funds_with_relatively_good_1_yr_performance.py --top 10

Reads the metrics CSV that get_funds_data.py writes; no database, no network.

THE GAP IS JUDGED TWICE: in its own right, and against the median gap of the
fund's category. In a weak year a whole category falls short of its long run
together, and only the second figure says which funds slipped least.

A SECOND TABLE RANKS THE RETURNS THEMSELVES. The gap counts a high 5-year
return against a fund, so a strong one having an ordinary year looks worse than
a weak one doing the same. The top-third table asks instead which funds are in
the best third of their category over 1, 5 AND 7 years.

A THIRD TABLE, DEBT FUNDS ONLY, RANKS RETURNS WITHOUT ONE-DAY JUMPS. A bond
written off and later recovered can put years of return into one day. Those
returns are right but will not repeat; get_funds_data.py measures both.
Leaving jumps out also leaves out real losses, so a fund must be in the top
third on its actual returns as well.

TARGET-MATURITY FUNDS ARE LEFT OUT. They wind down into cash, so their last
year describes the calendar and not the fund.
"""
from __future__ import annotations

import argparse
import pathlib
import sys

import pandas as pd

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from swp_planner.fund_filters.maturity import maturity  # noqa: E402
from swp_planner.paths import FUNDS_DIR  # noqa: E402

CAGRS = ["1Y_CAGR", "5Y_CAGR", "7Y_CAGR"]
RANKS = ["1Y_rank", "5Y_rank", "7Y_rank"]     # percentile in category, 100 best
CLEAN = [f"{c}_No_Jumps" for c in CAGRS]      # debt funds only
CLEAN_RANKS = ["1Y_clean_rank", "5Y_clean_rank", "7Y_clean_rank"]
COLUMNS = ["Fund Type", "Fund Name", *CAGRS, "gap5", "gap7", "vs_peers5",
           "keeping_up", "good_long_run", "peers", *RANKS, "top_third_all",
           *CLEAN, *CLEAN_RANKS, "top_third_no_jumps", "NAV_Flags"]
TOP_THIRD = 100 * 2 / 3
MIN_PEERS = 8       # a third of fewer funds than this is one or two of them


def compare(metrics):
    """One row per fund with 5 years of history, returns in percent."""
    df = metrics.copy()
    for col in [*CLEAN, "NAV_Flags"]:           # a metrics file from before
        if col not in df.columns:               # these columns existed
            df[col] = None
    df[CAGRS + CLEAN] = df[CAGRS + CLEAN].apply(
        pd.to_numeric, errors="coerce") * 100
    dated = df["Fund Name"].map(lambda n: maturity(n) is not None)
    df = df[~dated & df["1Y_CAGR"].notna() & df["5Y_CAGR"].notna()].copy()

    df["gap5"] = df["1Y_CAGR"] - df["5Y_CAGR"]
    df["gap7"] = df["1Y_CAGR"] - df["7Y_CAGR"]
    by = df.groupby("Fund Type")
    df["vs_peers5"] = df["gap5"] - by["gap5"].transform("median")
    df["peers"] = by["gap5"].transform("size")
    # Without seven years of history a fund is judged on five.
    df["keeping_up"] = (df["gap5"] >= 0) & (
        (df["gap7"] >= 0) | df["gap7"].isna())
    df["good_long_run"] = df["5Y_CAGR"] >= by["5Y_CAGR"].transform("median")
    for cagr, rank in zip(CAGRS + CLEAN, RANKS + CLEAN_RANKS):
        df[rank] = by[cagr].rank(pct=True) * 100
    # A fund without seven years of history has no 7Y rank and cannot qualify.
    df["top_third_all"] = ((df[RANKS] >= TOP_THIRD).all(axis=1)
                           & (df["peers"] >= MIN_PEERS))
    df["top_third_no_jumps"] = (df["top_third_all"]
                                & (df[CLEAN_RANKS] >= TOP_THIRD).all(axis=1))
    return df.sort_values(["Fund Type", "keeping_up", "5Y_CAGR"],
                          ascending=[True, False, False])[COLUMNS]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--metrics",
                    default=str(FUNDS_DIR / "Fund_Metrics_Output.csv"))
    ap.add_argument("--out", default=str(
        FUNDS_DIR / "funds_with_relatively_good_1_yr_performance.csv"))
    ap.add_argument("--top", type=int, default=5,
                    help="funds shown per category")
    a = ap.parse_args(argv)

    metrics = pd.read_csv(a.metrics)
    df = compare(metrics)
    df.round(2).to_csv(a.out, index=False)
    print(f"{len(metrics):,} funds; {len(metrics) - len(df):,} left out "
          f"(target-maturity, or under 5 years of history)")
    print(f"{int(df.keeping_up.sum()):,} of {len(df):,} are keeping up\n")

    print(df.groupby("Fund Type").agg(
        funds=("gap5", "size"), keeping_up=("keeping_up", "sum"),
        med_1Y=("1Y_CAGR", "median"), med_5Y=("5Y_CAGR", "median"),
        med_7Y=("7Y_CAGR", "median")).round(1).to_string())

    print(f"\nKEEPING UP, with a 5Y return at or above the category median "
          f"(top {a.top} each, by 5Y)")
    best = df[df.keeping_up & df.good_long_run].groupby("Fund Type").head(a.top)
    for category, m in best.groupby("Fund Type"):
        print(f"\n{category}")
        print(m[["Fund Name", *CAGRS, "vs_peers5"]]
              .assign(**{"Fund Name": m["Fund Name"].str[:46]})
              .round(1).to_string(index=False, na_rep="-"))

    third = df[df.top_third_all].sort_values(
        ["Fund Type", "5Y_CAGR"], ascending=[True, False])
    print(f"\n\nTOP THIRD OF THE CATEGORY OVER 1, 5 AND 7 YEARS: "
          f"{len(third):,} funds (top {a.top} each, by 5Y)")
    print("rank = percentile within the category, 100 is best; categories "
          f"under {MIN_PEERS} funds and funds without 7 years are left out")
    for category, m in third.groupby("Fund Type"):
        print(f"\n{category}")
        print(m.head(a.top)[["Fund Name", *CAGRS, *RANKS]]
              .assign(**{"Fund Name": m["Fund Name"].str[:46]})
              .round(dict.fromkeys(CAGRS, 1) | dict.fromkeys(RANKS, 0))
              .to_string(index=False, na_rep="-"))

    clean = df[df.top_third_no_jumps].sort_values(
        ["Fund Type", CLEAN[1]], ascending=[True, False])
    print(f"\n\nDEBT FUNDS, TOP THIRD WITH AND WITHOUT ONE-DAY JUMPS: {len(clean):,} "
          f"funds (top {a.top} each)")
    if df[CLEAN[0]].isna().all():
        print("no such returns in this metrics file; run get_funds_data.py")
    else:
        print("nj = moves of 1.5% or more in a day left out")
    for category, m in clean.groupby("Fund Type"):
        print(f"\n{category}")
        print(m.head(a.top)[["Fund Name", *CLEAN, *CAGRS]]
              .assign(**{"Fund Name": m["Fund Name"].str[:46]})
              .rename(columns=dict(zip(CLEAN, ["1Y_nj", "5Y_nj", "7Y_nj"])))
              .round(1).to_string(index=False, na_rep="-"))

    lost = df[df.top_third_all & df[CLEAN[0]].notna() & ~df.top_third_no_jumps]
    if len(lost):
        print("\n\nTOP THIRD ONLY BECAUSE OF JUMPS")
        print(lost[["Fund Name", *CAGRS, *CLEAN]]
              .assign(**{"Fund Name": lost["Fund Name"].str[:46]})
              .rename(columns=dict(zip(CLEAN, ["1Y_nj", "5Y_nj", "7Y_nj"])))
              .round(1).to_string(index=False, na_rep="-"))
    print(f"\nall {len(df):,} funds written to {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
