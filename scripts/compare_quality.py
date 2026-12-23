#!/usr/bin/env python3
# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Run the last saved plan with category quality off, then on, and compare.

    python3 scripts/compare_quality.py
    python3 scripts/compare_quality.py --params outputs/allocation_params.json

Uses the settings the app saved the last time Allocate Capital was run
(allocation_params.json), and the metrics file beside it, which is the one the
app reads. Changes nothing: both runs write to --out, not to the plan.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import pathlib
import sys

import numpy as np

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

import pandas as pd  # noqa: E402

from swp_planner.fund_filters.fund_score import sharpe_percentiles  # noqa: E402
from swp_planner.optimiser import allocate_funds as A  # noqa: E402

SKIP = {".git", ".venv", "venv", "node_modules", "quality_comparison"}


def newest_params(root=_ROOT):
    found = [p for p in root.rglob("allocation_params.json")
             if not SKIP & set(p.relative_to(root).parts)]
    return max(found, key=lambda p: p.stat().st_mtime, default=None)


def run(params, metrics, out, on, min_credit=None):
    """allocate_chunks as the app calls it; its long printout goes to a log."""
    out.mkdir(parents=True, exist_ok=True)
    pulp = params.get("pulp_commonality", True)
    with open(out / "log.txt", "w", encoding="utf-8") as log, \
            contextlib.redirect_stdout(log):
        return A.allocate_chunks(
            input_csv=str(metrics), chunks=params["chunks"],
            total_money=params.get("total_money", 100.0), output_dir=str(out),
            mode=params.get("mode", "coarse"), pulp_commonality=pulp,
            frontier_walk=not pulp, category_quality=on,
            min_credit=min_credit)


def summary(result, quality):
    """What a period's portfolio looks like, on the figures the plan uses."""
    df, w = result["df_input"], result["weights"]
    q = df["Fund Name"].map(quality).fillna(0.5).to_numpy()
    ranked = df["Fund Type"].astype(str).str.contains("Debt|Hybrid").to_numpy()
    share = w[ranked].sum()
    return {
        "return %": np.dot(w, df["adj_ret"]) * 100,
        "worst std %": np.dot(w, df["adj_std"]) * 100,
        "worst drawdown %": np.dot(w, df["adj_dd"]) * 100,
        "quality 0-100": (np.dot(w[ranked], q[ranked]) / share * 100
                          if share > 0 else np.nan),
        "funds": int((w > 1e-4).sum())}


def amounts(result, total):
    names = result["df_input"]["Fund Name"]
    return {n: x * total for n, x in zip(names, result["weights"]) if x > 1e-4}


def compare(off, on, quality, total):
    for a, b in zip(off, on):
        c = a["chunk"]
        print(f"\n{'=' * 78}\nYEARS {c['year_from']}-{c['year_to']}")
        bad = [lab for lab, r in (("off", a), ("on", b)) if not r["success"]]
        if bad:
            print(f"  no plan found with quality {' or '.join(bad)}")
            continue
        t = pd.DataFrame({"off (now)": summary(a, quality),
                          "on": summary(b, quality)})
        t["change"] = t["on"] - t["off (now)"]
        print(t.round(2).to_string())
        x, y = amounts(a, total), amounts(b, total)
        moved = sum(max(0.0, y.get(n, 0) - x.get(n, 0)) for n in x | y)
        print(f"\n  money that moves: {moved:,.1f} of {total:,.1f} lakh "
              f"({moved / total:.0%})")
        for n in sorted(x | y, key=lambda n: y.get(n, 0) - x.get(n, 0)):
            d = y.get(n, 0) - x.get(n, 0)
            if abs(d) >= total * 0.0005:
                tag = "OUT" if n not in y else "IN" if n not in x else ""
                print(f"  {tag:<4}{n[:50]:<51}{x.get(n, 0):>8.1f} ->"
                      f"{y.get(n, 0):>8.1f}   quality "
                      f"{quality.get(n, .5) * 100:>3.0f}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--params", type=pathlib.Path)
    ap.add_argument("--metrics", type=pathlib.Path)
    ap.add_argument("--out", type=pathlib.Path,
                    default=_ROOT / "outputs" / "quality_comparison")
    ap.add_argument("--min-credit", type=float,
                    help="credit filter for both runs (default: as configured)")
    a = ap.parse_args(argv)
    path = a.params or newest_params()
    if path is None or not path.exists():
        print("no allocation_params.json found; run Allocate Capital in the "
              "app once, or give --params", file=sys.stderr)
        return 1
    beside = path.parent / "Fund_Metrics_Output.csv"
    metrics = a.metrics or (beside if beside.exists()
                            else pathlib.Path(A.DEFAULT_INPUT))
    if not metrics.exists():
        print(f"no metrics file at {metrics}; give --metrics", file=sys.stderr)
        return 1
    params = json.loads(path.read_text(encoding="utf-8"))
    for label, p in (("settings", path), ("metrics", metrics)):
        when = dt.datetime.fromtimestamp(p.stat().st_mtime)
        print(f"{label:<9}{p}  ({when:%d %b %Y %H:%M})")
    pulp = params.get("pulp_commonality", True)
    print(f"method   {'PuLP' if pulp else 'frontier walk'}, "
          f"{params.get('mode', 'coarse')}")
    floor = A.min_credit_score(a.min_credit)
    print(f"credit   {f'{floor:g} or better' if floor else 'not filtered'}")

    m = pd.read_csv(metrics)
    m.columns = [c.strip() for c in m.columns]
    quality = dict(zip(m["Fund Name"], sharpe_percentiles(m.to_dict("records"))))
    results = []
    for label, on in (("off", False), ("on", True)):
        print(f"running with category quality {label} ...", flush=True)
        results.append(run(params, metrics, a.out / label, on, a.min_credit))
    print("\nreturn, std and drawdown are the plan's own cautious figures "
          "(lowest average\nreturn, worst volatility and drawdown). quality: "
          "Sharpe percentile within\ncategory, over the debt and hybrid part.")
    compare(*results, quality, params.get("total_money", 100.0))
    print(f"\nboth plans in full: {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
