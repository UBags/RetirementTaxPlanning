# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""The app does not use what was archived."""
import re
from pathlib import Path

SRC = Path(__file__).parents[1] / "src" / "swp_planner"


def test_nothing_imports_the_archive():
    users = [str(p.relative_to(SRC)) for p in SRC.rglob("*.py")
             if "archive" not in p.relative_to(SRC).parts
             and re.search(r"^\s*(from|import)\s+swp_planner\.archive",
                           p.read_text(encoding="utf-8"), re.M)]
    assert not users
