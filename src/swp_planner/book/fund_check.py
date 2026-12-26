# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""fund_check.py -- what has changed about the funds that are held.

Facts only, from the NAVs and the fund metrics. What to do about them is for
the user to decide.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List

from swp_planner.book import ledger
from swp_planner.book.ledger import CHANGE
from swp_planner.book.store import Book
from swp_planner.core.models import AppState, tax_category

#: Days behind the other funds after which NAVs count as stopped
STOPPED = 10


@dataclass
class Warning:
    fund: str
    text: str
    serious: bool = True


def falls(series) -> tuple:
    """(the fall from the last peak now, the worst before that peak), both 0
    to 1, of [(date, NAV)] in order."""
    peak = worst = low = 0.0
    now = 0.0
    for _, nav in series:
        nav = float(nav)
        if nav >= peak:
            worst, low, peak = max(worst, low), 0.0, nav
        now = 1 - nav / peak if peak else 0.0
        low = max(low, now)
    return now, worst


def check(book: Book, state: AppState, codes: Dict[str, int],
          types: Dict[str, str]) -> List[Warning]:
    entries, today = ledger.in_force(book.entries()), book.today
    held: Dict[int, tuple] = {}         # code -> (name, first purchase)
    for k, h in ledger.position(entries).holdings.items():
        first = min(x.on for x in h.lots)
        held[k[2]] = (h.fund, min(first, held.get(k[2], (0, first))[1]))
    called = {code: n for n, code in codes.items()}
    mix = {f.name for c in state.allocation_chunks for f in c.funds}
    then: Dict[int, str] = {}           # its type when it was planned with
    for p in book.plans():              # newest first
        for c in AppState.from_dict(book.plan_state(p.id)).allocation_chunks:
            for f in c.funds:
                if f.amfi_fund_type and f.name in codes:
                    then[codes[f.name]] = f.amfi_fund_type
    out: List[Warning] = []
    with book.conn, book.conn.cursor() as cur:
        cur.execute("SELECT to_regclass('india.nav_scheme'), "
                    "to_regclass('india.nav_load')")
        if None not in cur.fetchone():
            cur.execute("SELECT max(to_date) FROM india.nav_load")
            newest = cur.fetchone()[0]
            for code, (name, since) in held.items():
                cur.execute("SELECT last_date FROM india.nav_scheme WHERE "
                            "scheme_code = %s", (code,))
                got = cur.fetchone()
                if got and newest and (newest - got[0]).days > STOPPED:
                    out.append(Warning(
                        name, f"No NAV since {got[0]:%d %b %Y}. The fund may "
                        "have been merged or wound up: look for a letter from "
                        "the fund house. Enter a merger under Split or Merger."))
                cur.execute("SELECT cutoff, multiplier FROM "
                            "india.nav_adjustment WHERE scheme_code = %s AND "
                            "cutoff > %s ORDER BY seq", (code, since))
                for cutoff, times in cur.fetchall():
                    if any(e.kind == CHANGE and e.code == code
                           and abs((e.on - cutoff).days) <= 30
                           for e in entries):
                        continue
                    out.append(Warning(
                        name, f"The NAV changed to {float(times):.4g} times what "
                        f"it was on {cutoff:%d %b %Y}: a split or a "
                        "consolidation. Enter the units you have now under "
                        "Split or Merger."))
                cur.execute("SELECT nav_date, nav FROM india.nav_adjusted WHERE "
                            "scheme_code = %s AND nav_date <= %s ORDER BY "
                            "nav_date", (code, today))
                now, worst = falls(cur.fetchall())
                if now > worst > 0:
                    out.append(Warning(
                        name, f"It is {now:.1%} below its peak. Its deepest fall "
                        f"before was {worst:.1%}."))
    for code, (name, _) in held.items():
        now = called.get(code)
        if now is None and types:
            out.append(Warning(name, "It is no longer among the funds that "
                               "metrics are worked out for: renamed, merged, "
                               "closed or too small.", False))
        elif now and now != name:
            out.append(Warning(name, f"It is now called {now}.", False))
        kind = types.get(now or name)
        if kind and then.get(code) and kind != then[code]:
            tax = tax_category(kind) != tax_category(then[code])
            out.append(Warning(
                name, f"It moved from {then[code]} to {kind}" + (
                    ", and is taxed differently." if tax else "."), tax))
        if (now or name) not in mix:
            out.append(Warning(name, "It is not in the option's mix, so the plan "
                               "sells it over time.", False))
    return sorted(out, key=lambda w: (not w.serious, w.fund))
