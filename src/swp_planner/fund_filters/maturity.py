# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""maturity.py -- has a target-maturity fund already matured?

A target-maturity fund carries its end date in its name: "HDFC Nifty SDL Oct
2026 Index Fund". AMFI goes on listing it for a while and its history goes on
scoring well -- that very fund was ranked first of 313 index funds two months
after it matured -- so nothing but the name gives it away.
"""
from __future__ import annotations

import datetime as _dt
import re

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun",
           "jul", "aug", "sep", "oct", "nov", "dec")
_DATE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?"
    r"|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"[\s\-']*(20\d\d)\b", re.I)


def maturity(name):
    """Last day of the month named in a fund's name, or None."""
    found = _DATE.findall(str(name or ""))
    if not found:
        return None
    month = _MONTHS.index(found[-1][0][:3].lower()) + 1
    year = int(found[-1][1])
    after = _dt.date(year + month // 12, month % 12 + 1, 1)
    return after - _dt.timedelta(days=1)


def has_matured(name, today=None):
    end = maturity(name)
    return end is not None and end < (today or _dt.date.today())
