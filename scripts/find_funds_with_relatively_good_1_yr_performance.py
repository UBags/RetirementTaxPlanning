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
COLUMNS = ["Fund Type", "Fund Name", *CAGRS, "gap5", "gap7", "vs_peers5",
           "keeping_up", "good_long_run", "peers"]


def compare(metrics):
    """One row per fund with 5 years of history, returns in percent."""
    df = metrics.copy()
    df[CAGRS] = df[CAGRS].apply(pd.to_numeric, errors="coerce") * 100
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
    print(f"\nall {len(df):,} funds written to {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
