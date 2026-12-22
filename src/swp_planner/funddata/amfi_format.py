# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""amfi_format.py -- one NAVAll.txt data line, whichever layout AMFI used.

AMFI changed the file in autumn 2026, splitting plan and option out of the
scheme name into columns of their own:

    code;isin;isin;Scheme Name;NAV;Date                     six fields
    code;isin;isin;Scheme Name;Plan;Option;NAV;Date         eight fields

Three modules parsed the old layout independently, and each selects Direct and
Growth by reading them OUT OF THE NAME. Against the new file every one of them
found neither word, and the holdings refresh stored nothing while reporting
success.

So the layout is dealt with here, once, and the name is put back together as
"Name - Plan - Option" -- the shape every existing rule was written and tested
against. Nothing downstream needs to know which layout arrived.
"""
from __future__ import annotations

_OLD_FIELDS = 6
_NEW_FIELDS = 8
_BLANK = ("", "-")


def split_nav_line(line):
    """[code, isin, isin_reinvest, full_name, nav, date], or None.

    None for anything that is not a scheme row: headers, AMC names, blanks.
    A five-field line (no date) is accepted, as the old parser accepted it.
    """
    parts = [p.strip() for p in str(line or "").split(";")]
    if len(parts) < _OLD_FIELDS - 1 or not parts[0].isdigit():
        return None
    if len(parts) < _NEW_FIELDS:
        return (parts + [""])[:_OLD_FIELDS]
    name = " - ".join(p for p in parts[3:6] if p not in _BLANK)
    return parts[:3] + [name, parts[6], parts[7]]
