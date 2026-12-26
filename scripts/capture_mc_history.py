#!/usr/bin/env python3
# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
"""
capture_mc_history.py — freeze what the Monte Carlo tests draw from.

    python scripts/capture_mc_history.py

writes tests/golden/fixtures/mc_history.json: the Nifty 50 (NIFTY_50_MARCH in
monte_carlo.py) and the debt index (embedded in get_funds_data.py; before 2016
from the overnight rate, which is downloaded where it can be), by financial
year, named by the year in which it begins.

Frozen, so that a figure added in April does not move the snapshots by itself.
Run it on purpose, look at the diff, and regenerate them in the same commit:

    pytest tests/golden/test_mc_isolation.py --regen-golden -q
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "tests" / "golden" / "fixtures" / "mc_history.json"


def main() -> int:
    sys.path.insert(0, str(ROOT / "src"))
    from swp_planner.simulation import monte_carlo as mc

    found = {"equity": mc.nifty_history(), "debt": mc.debt_history()}
    if not found["debt"]:
        print("No debt history. Nothing written.", file=sys.stderr)
        return 1
    OUT.write_text(json.dumps({k: {
        "sigma": round(h.sigma, 8),
        "returns": {str(y): round(r, 8) for y, r in h.returns.items()},
    } for k, h in found.items()}, indent=2) + "\n", encoding="utf-8")
    for k, h in found.items():
        print(f"{k}: {len(h)} years from {min(h.returns)}, "
              f"{min(h.returns.values()):+.2%} to {max(h.returns.values()):+.2%}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
