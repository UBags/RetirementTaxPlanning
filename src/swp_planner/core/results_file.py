# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""results_file.py -- calculated cash flows, kept next to the project file.

`User1_project.swp.json` gets `User1_project.option1.results.json.gz`, and so
on for the other options. The CSVs cannot do this job: they are rounded, and
hold neither the funds behind each figure nor what the charts need.

A file remembers the fingerprint of what it was calculated from. If the plan,
the configuration or the engine has changed since, the figures still load, and
the window says that they are out of date.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import gzip
import hashlib
import json
from pathlib import Path
from typing import Optional

from swp_planner.config.configuration import get_config_path
from swp_planner.core import engine

_ROW_LISTS = {"fund_withdrawals": engine.FundWithdrawalDetail,
              "sales": engine.FundSale, "buys": engine.FundBuy,
              "trades": engine.FundTrade}
_SOURCES = ("engine.py", "inflow_allocator.py", "net_income_plan.py",
            "forward_return.py", "models.py", "pro_rated_utils.py",
            "transition_plan.py", "transition_driver.py", "tax_allocator.py")


@dataclasses.dataclass
class Results:
    p_monthly: list
    p_yearly: list
    h_monthly: list
    huf_draws: dict
    minimise: bool
    saved_at: str
    print_: str             # fingerprint() at the time


def path_for(project, option: int) -> Path:
    """`option` counts from 0."""
    project = Path(project)
    stem = project.name
    for ending in (".json", ".swp"):
        stem = stem.removesuffix(ending)
    return project.with_name(f"{stem}.option{option + 1}.results.json.gz")


def fingerprint(plan: dict) -> str:
    """Of everything a calculation depends on; `plan` is AppState.to_dict()."""
    h = hashlib.sha256(json.dumps(plan, sort_keys=True, default=str).encode())
    here = Path(__file__).parent
    for p in (get_config_path(), *(here / name for name in _SOURCES)):
        h.update(p.read_bytes())
    return h.hexdigest()


def save(path: Path, print_: str, minimise: bool, p_monthly, p_yearly,
         h_monthly, huf_draws: dict, saved_at: Optional[str] = None) -> None:
    data = dict(
        fingerprint=print_, minimise=minimise,
        saved_at=saved_at or dt.datetime.now().isoformat(timespec="minutes"),
        huf_draws=huf_draws,
        p_monthly=[dataclasses.asdict(r) for r in p_monthly],
        p_yearly=[dataclasses.asdict(r) for r in p_yearly],
        h_monthly=[dataclasses.asdict(r) for r in h_monthly])
    part = path.with_name(path.name + ".part")
    with gzip.open(part, "wt", encoding="utf-8", compresslevel=3) as f:
        json.dump(data, f)
    part.replace(path)                  # never a half-written file


def _month(d: dict) -> engine.MonthlyRow:
    for name, cls in _ROW_LISTS.items():
        d[name] = [cls(**x) for x in d[name]]
    return engine.MonthlyRow(**d)


def _year(d: dict) -> engine.YearSummary:
    for name in ("sales", "buys", "trades"):
        d[name] = {purse: [_ROW_LISTS[name](**x) for x in xs]
                   for purse, xs in d[name].items()}
    return engine.YearSummary(**d)


def load(path: Path) -> Optional[Results]:
    """None if there is no such file, or one from a version whose rows were
    different: then the plan has to be calculated again."""
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            d = json.load(f)
        return Results(
            [_month(r) for r in d["p_monthly"]],
            [_year(y) for y in d["p_yearly"]],
            [_month(r) for r in d["h_monthly"]],
            {int(fy): v for fy, v in d["huf_draws"].items()},
            d["minimise"], d["saved_at"], d["fingerprint"])
    except (OSError, EOFError, ValueError, KeyError, TypeError):
        return None
