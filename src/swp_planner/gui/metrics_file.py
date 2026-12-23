# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Which Fund_Metrics_Output.csv a plan uses, and how old it is.

The app reads the copy in the user's own output folder; get_funds_data run from
a terminal writes to data/funds. Nothing linked the two, so a plan could be
built on metrics months older than the last refresh without a word.
"""
from __future__ import annotations

import csv
import datetime as dt
import os
import shutil
from pathlib import Path

from swp_planner.paths import FUNDS_DIR

METRICS = "Fund_Metrics_Output.csv"
ROLLING = "rolling_data.json"           # written beside it; feeds the charts


def describe(path: Path) -> str:
    """'saved 23 Dec 2026 10:56, 1,421 funds'"""
    when = dt.datetime.fromtimestamp(path.stat().st_mtime)
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = max(0, sum(1 for _ in csv.reader(f)) - 1)
    return f"saved {when:%d %b %Y %H:%M}, {rows:,} funds"


def lacks_low_and_high(path: Path) -> bool:
    """True for a file made before the 36-month low and high were separate."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        columns = {c.strip() for c in next(csv.reader(f), [])}
    return not {"Trough_CAGR_3Y", "Peak_CAGR_3Y"} <= columns


def newer_metrics(current: Path, shared: Path | None = None) -> Path | None:
    """The data/funds file if it is newer than `current`, or `current` is
    missing; else None."""
    shared = FUNDS_DIR / METRICS if shared is None else shared
    if not shared.exists():
        return None
    if not current.exists():
        return shared
    if (current.samefile(shared)
            or shared.stat().st_mtime <= current.stat().st_mtime):
        return None
    return shared


def use_metrics(shared: Path, current: Path) -> None:
    """Copy `shared` and its rolling series over the user's, keeping the old
    ones as *.previous. The copy keeps its date, so its age stays true."""
    current.parent.mkdir(parents=True, exist_ok=True)
    # The metrics go last: until they are in place the offer is made again.
    for src, dst in ((shared.with_name(ROLLING), current.with_name(ROLLING)),
                     (shared, current)):
        if not src.exists():
            continue
        tmp = dst.with_name(dst.name + ".tmp")
        shutil.copy2(src, tmp)
        if dst.exists():
            shutil.copy2(dst, dst.with_name(dst.name + ".previous"))
        os.replace(tmp, dst)
