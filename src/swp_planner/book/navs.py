# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""navs.py -- the price of a unit on a date.

Published NAVs come from the database, as published and not adjusted for later
splits: that is what units were bought at. A test book also needs the NAVs of
days to come. Those grow from the last published one at the return that the
plan it follows assumes for the fund, so a plan carried out in full earns what
it said it would.
"""
from __future__ import annotations

import calendar
import datetime as dt
import math
from decimal import Decimal
from typing import Dict, Optional, Tuple

#: A NAV this many days old still counts, for weekends and holidays
OLDEST = 7


def grown(nav: float, fund, start: dt.date, since: dt.date,
          to: dt.date) -> float:
    """`nav` of `since` at `to`; the plan of `fund` began at `start`."""
    if to <= since:
        return nav
    total, year, month = 0.0, since.year, since.month
    while (year, month) <= (to.year, to.month):
        first = dt.date(year, month, 1)
        days = calendar.monthrange(year, month)[1]
        a = max(0, (since - first).days)
        b = min(days, (to - first).days)
        m = max(0, (year - start.year) * 12 + month - start.month)
        total += (b - a) / days / 12 * math.log1p(fund.return_in_month(m) / 100)
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return nav * math.exp(total)


class Navs:
    def __init__(self, conn, state=None):
        """`state`: the plan a test book follows, None in the real one."""
        self.conn = conn
        self._start = state.investment_date if state else None
        self._funds: Dict[str, object] = {}
        for c in (state.allocation_chunks if state else []):
            for f in c.funds:
                self._funds.setdefault(f.name, f)

    def published(self, code: Optional[int], day: dt.date
                  ) -> Optional[Tuple[dt.date, Decimal]]:
        """The latest on or before a day."""
        if code is None:
            return None
        with self.conn, self.conn.cursor() as cur:
            cur.execute("SELECT to_regclass('india.nav_raw')")
            if cur.fetchone()[0] is None:
                return None
            cur.execute("SELECT nav_date, nav FROM india.nav_raw WHERE "
                        "scheme_code = %s AND nav_date <= %s "
                        "ORDER BY nav_date DESC LIMIT 1", (code, day))
            return cur.fetchone()

    def on(self, code: Optional[int], fund: str, day: dt.date
           ) -> Optional[Tuple[dt.date, Decimal]]:
        """(date, NAV), or None when it is not known."""
        got = self.published(code, day)
        if got and (day - got[0]).days <= OLDEST:
            return got[0], got[1].quantize(Decimal("0.0001"))
        f = self._funds.get(fund)
        if f is None:
            return None
        if got:
            since, nav = got[0], float(got[1])
        elif f.nav:
            since, nav = self._start, float(f.nav)
        else:
            return None
        return day, Decimal(str(round(
            grown(nav, f, self._start, since, day), 4)))
