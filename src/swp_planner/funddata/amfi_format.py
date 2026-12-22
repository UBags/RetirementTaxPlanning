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


# SEBI RENAMED THE CATEGORIES (circular of 26 February 2026) and AMFI's file
# moves over one fund house at a time, so for a while the same category sits
# under two headers: "Equity Scheme - Mid Cap Fund" and "Equity Schemes - Mid
# Cap Fund". Every fund is scored as a percentile among its peers, and half a
# peer group is a different answer rather than a rougher one.
#
# THE OLD NAMES ARE THE CANONICAL ONES, only because the rest of the code is
# written in them: the corpus categories, the plausibility bands, the
# liquid-fund test.
#
# Index funds and funds of funds are folded into the single old category each
# came from. The new split (debt / equity / hybrid) is finer and better, but
# most funds are still under the old header, so using it now would rank a fund
# against whichever houses happen to have moved.
_GROUPS = {
    "equity scheme": "Equity Scheme", "equity schemes": "Equity Scheme",
    "hybrid scheme": "Hybrid Scheme", "hybrid schemes": "Hybrid Scheme",
    "debt scheme": "Debt Scheme", "debt schemes": "Debt Scheme",
    "income/debt oriented schemes": "Debt Scheme",
    "solution oriented scheme": "Solution Oriented Scheme",
    "solution oriented schemes": "Solution Oriented Scheme",
}
_WHOLE_GROUPS = {
    "index funds": "Other Scheme - Index Funds",
    "fund of funds scheme (domestic)": "Other Scheme - FoF Domestic",
    "overseas fund of funds": "Other Scheme - FoF Overseas",
}
# (canonical group, start of the new name, old name). First match wins, so
# "ultra short to short" precedes "ultra short term".
_RENAMED = (
    ("Debt Scheme", "ultra short to short term", "Low Duration Fund"),
    ("Debt Scheme", "ultra short term", "Ultra Short Duration Fund"),
    ("Debt Scheme", "short term", "Short Duration Fund"),
    ("Debt Scheme", "medium to long term", "Medium to Long Duration Fund"),
    ("Debt Scheme", "medium term", "Medium Duration Fund"),
    ("Debt Scheme", "long term", "Long Duration Fund"),
    ("Debt Scheme", "dynamic term", "Dynamic Bond"),
    ("Debt Scheme", "floating interest rate", "Floater Fund"),
    ("Debt Scheme", "banking and psu debt", "Banking and PSU Fund"),
    ("Debt Scheme", "10-year constant", "Gilt Fund with 10 year constant duration"),
    ("Debt Scheme", "10 year constant", "Gilt Fund with 10 year constant duration"),
    ("Equity Scheme", "elss", "ELSS"),
    ("Equity Scheme", "sectoral", "Sectoral/ Thematic"),
    ("Equity Scheme", "thematic", "Sectoral/ Thematic"),
    ("Hybrid Scheme", "balanced advantage",
     "Dynamic Asset Allocation or Balanced Advantage"),
    ("Hybrid Scheme", "equity savings", "Equity Savings"),
    ("Hybrid Scheme", "multi asset allocation", "Multi Asset Allocation"),
)


def canonical_category(category):
    """An AMFI category under its pre-2026 name; unknown ones unchanged.

    Idempotent, so it is safe on names already stored in either form.
    """
    if not category:
        return category
    text = " ".join(str(category).replace("*", " ").split())
    group, _, sub = text.partition(" - ")
    key = group.strip().lower()
    if key in _WHOLE_GROUPS:
        return _WHOLE_GROUPS[key]
    if key not in _GROUPS:
        return text
    head = _GROUPS[key]
    low = sub.strip().lower()
    for where, start, old in _RENAMED:
        if where == head and low.startswith(start):
            return f"{head} - {old}"
    return f"{head} - {sub.strip()}" if sub else head
