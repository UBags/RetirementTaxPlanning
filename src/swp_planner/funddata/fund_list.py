# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""The funds to analyse, read from the database (india.fund)."""
from __future__ import annotations

from swp_planner.fund_filters.maturity import has_matured
from swp_planner.funddata.amfi_format import canonical_category

COLUMNS = ("Fund Type", "Fund Name", "Fund Size", "AMFI Code")


def rows_from_db(conn, require_holdings=True, require_code=True):
    """One row per fund, in category then name order.

    `require_holdings` keeps the metrics list aligned with what has a credit
    picture; without it the ranker gains funds it can score on performance but
    not on paper, which is the weaker half of the answer.
    """
    where = []
    if require_code:
        where.append("f.amfi_scheme_code IS NOT NULL")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    join = ("JOIN LATERAL (SELECT 1 FROM india.fund_holding h "
            "WHERE h.fund_id = f.fund_id LIMIT 1) x ON TRUE"
            if require_holdings else "")
    with conn.cursor() as cur:
        cur.execute(f"""
            SELECT COALESCE(f.category, ''), COALESCE(f.amfi_name, f.label),
                   f.amfi_scheme_code
              FROM india.fund f {join}{clause}
             ORDER BY 1, 2
        """)
        rows = [dict(zip(COLUMNS, (canonical_category(cat), name, "", code)))
                for cat, name, code in cur.fetchall()
                if not has_matured(name)]
    return sorted(rows, key=lambda r: (r["Fund Type"], r["Fund Name"]))
