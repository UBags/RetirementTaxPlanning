# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""How good each fund's debt is, from the stored holdings.

A FILTER, NOT PART OF ANY SCORE: 70% ratings and 30% issuer concentration, as
in fund_score. A fund under the minimum is left out, and so is one whose debt
nobody has rated. It applies to funds holding at least 15% debt; less than
that is mostly an equity fund's cash.
"""
from __future__ import annotations

from swp_planner.fund_filters import fund_score as FS
from swp_planner.funddata.amfi_format import canonical_category
from swp_planner.lookup.api import normalise

# An all-AAA fund over the issuer cap can still reach 70 and a well-spread
# all-AA one 72, so only weaker paper than that fails.
MIN_CREDIT = 65.0
CREDIT_DEBT_SHARE = 0.15


def stored_funds(conn, as_on=None):
    """One row per fund: category, bands and issuer exposures for a month.

    The month is the LATEST that fund has, not a single date across the
    universe -- funds report at different times and forcing one date would
    silently drop the ones that had not published yet.
    """
    with conn.cursor() as cur:
        cur.execute("""
            SELECT f.fund_id, f.label, f.amfi_name, f.category, f.scheme_type,
                   f.amc, f.amfi_scheme_code, s.as_on
              FROM india.fund f
              JOIN LATERAL (SELECT MAX(as_on) AS as_on
                              FROM india.fund_holding h
                             WHERE h.fund_id = f.fund_id) s ON TRUE
             WHERE s.as_on IS NOT NULL
        """)
        cols = [d[0] for d in cur.description]
        funds = [dict(zip(cols, r)) for r in cur.fetchall()]

        cur.execute("""
            SELECT fund_id, as_on, rating_band, percent
              FROM india.fund_rating_allocation WHERE source = 'derived'
        """)
        bands = {}
        for fid, on, band, pct in cur.fetchall():
            bands.setdefault((fid, on), {})[band] = float(pct)

        cur.execute("""
            SELECT fund_id, as_on, debt_percent
              FROM india.fund_asset_allocation
        """)
        debt = {(fid, on): float(pct or 0.0) / 100.0
                for fid, on, pct in cur.fetchall()}

        cur.execute("""
            SELECT fund_id, as_on, percent, cap_exempt
              FROM india.fund_issuer_exposure
        """)
        exposures = {}
        for fid, on, pct, exempt in cur.fetchall():
            exposures.setdefault((fid, on), []).append(
                dict(percent=float(pct), cap_exempt=exempt))

    for f in funds:
        key = (f["fund_id"], f["as_on"])
        f["bands"] = bands.get(key, {})
        f["issuer_exposures"] = exposures.get(key, [])
        # HOW MUCH OF THE FUND IS DEBT AT ALL. An equity fund has no bands
        # because it has no bonds, and penalising it for that is wrong in any
        # category holding both. None means unmeasured, which is treated as
        # fully exposed rather than as a free pass.
        f["debt_share"] = debt.get(key)
        f["has_credit"] = bool(f["bands"])
    return funds


def fund_credit(conn):
    """code -> as_on, fund, category, credit 0-100, debt share, rated."""
    rows = {}
    for f in stored_funds(conn):
        code = f["amfi_scheme_code"]
        if not code or (code in rows and rows[code]["as_on"] >= f["as_on"]):
            continue
        share = f["debt_share"]
        rows[code] = dict(
            as_on=f["as_on"], fund=f["amfi_name"] or f["label"],
            category=canonical_category(f["category"]) or "Unknown",
            # Unrated paper has no known issuers either. That is not the same
            # as having none over the cap, so it earns nothing for it.
            credit=0.7 * FS.credit_quality(f["bands"])
            + 0.3 * FS.breach_penalty(f["issuer_exposures"])
            if f["has_credit"] else 0.0,
            debt=1.0 if share is None else min(1.0, max(0.0, share)),
            rated=f["has_credit"])
    return rows


def passes(row, min_credit=MIN_CREDIT):
    return (row["debt"] < CREDIT_DEBT_SHARE
            or (row["rated"] and round(row["credit"], 1) >= min_credit))


def failing(names, codes, categories, credit, min_credit=MIN_CREDIT):
    """[(position, why)] of the funds to leave out.

    Matched by AMFI code, then name. A debt or conservative hybrid fund with
    no stored holdings fails: nobody has checked it. Others are kept.
    """
    by_code = {str(c): r for c, r in credit.items()}
    by_name = {normalise(r["fund"]): r for r in credit.values()}
    out = []
    for i, (name, code, cat) in enumerate(zip(names, codes, categories)):
        try:
            code = str(int(float(code)))
        except (TypeError, ValueError):
            code = ""
        r = by_code.get(code) or by_name.get(normalise(str(name)))
        if r is None:
            cat = canonical_category(str(cat)) or ""
            if cat.startswith("Debt Scheme") or "Conservative Hybrid" in cat:
                out.append((i, "no holdings stored"))
        elif not passes(r, min_credit):
            out.append((i, f"credit {r['credit']:.1f}" if r["rated"]
                        else "debt not rated"))
    return out
