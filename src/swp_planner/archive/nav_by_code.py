# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Daily NAVs of one scheme by its AMFI code, straight from mfapi.in or the AMFI
portal, corrected for splits and consolidations. No database needed.

Written for the Monte Carlo simulation, which took the Nifty 50 from an index
fund this way. Three of the codes it had for index funds were those of quite
different funds, and nothing checked: compare the scheme name in the answer
before relying on a series.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    import pandas as pd

# Hard-coded known discontinuities for Nifty 50 index-related funds.
# Format: scheme_code_str → (cutoff_date_str, multiplier_for_navs_BEFORE_cutoff)
# Multiplier > 1  → pre-split NAVs scaled UP   (consolidation: low → high NAV)
# Multiplier < 1  → pre-split NAVs scaled DOWN  (split: high → low NAV)
NAV_BASE_FIXES: dict[str, tuple[str, float]] = {
    # ── Nifty 50 ETF face-value splits (high → low NAV) ──────────────────
    "112351": ("2017-07-28", 1 / 10),    # Kotak Nifty 50 ETF
    "135320": ("2023-09-26", 1 / 10),    # UTI Nifty 50 ETF
    "135853": ("2021-02-22", 1 / 10),    # HDFC Nifty 50 ETF
    "115512": ("2021-11-29", 1 / 10),    # ABSL Nifty 50 ETF
    # ── Overnight / Liquid fund consolidations (low → high NAV) ──────────
    "120785": ("2018-05-03", 100),       # UTI Overnight Fund (wrong code guard)
    "140196": ("2017-07-02", 100),       # Edelweiss Liquid Fund
    "145536": ("2022-08-17",  10),       # ICICI Prudential Overnight Fund
}


def apply_nav_fixes(df: "pd.DataFrame", code_str: str) -> "pd.DataFrame":
    """
    Apply NAV split/consolidation corrections to a DataFrame with columns
    ['date', 'nav'] sorted ascending by date.

    Step 1: Apply hard-coded fix from NAV_BASE_FIXES if the code is known.
    Step 2: If no hard-coded fix, run auto-detect: look for a single-day NAV
            change > 60% in either direction (same logic as get_funds_data.py).
    Returns the corrected DataFrame (copy, original untouched).
    """
    import pandas as pd

    df = df.copy()

    if code_str in NAV_BASE_FIXES:
        cutoff_str, multiplier = NAV_BASE_FIXES[code_str]
        cutoff = pd.Timestamp(cutoff_str)
        mask = df["date"] < cutoff
        df.loc[mask, "nav"] = df.loc[mask, "nav"] * multiplier
        return df

    # Auto-detect: scan for a single large NAV jump (one fix per fund)
    navs  = df["nav"].values
    dates = df["date"].values
    for i in range(1, len(navs)):
        if navs[i - 1] <= 0:
            continue
        ratio = navs[i] / navs[i - 1]
        if ratio < 0.40:                        # Split: NAV fell > 60%
            if ratio < 0.02:
                multiplier = 1 / 100
            elif ratio < 0.15:
                multiplier = 1 / 10
            else:
                multiplier = ratio
            mask = df["date"] < dates[i]
            df.loc[mask, "nav"] = df.loc[mask, "nav"] * multiplier
            break
        elif ratio > 2.5:                       # Consolidation: NAV jumped
            if ratio > 50:
                multiplier = 100
            elif ratio > 5:
                multiplier = 10
            else:
                multiplier = ratio
            mask = df["date"] < dates[i]
            df.loc[mask, "nav"] = df.loc[mask, "nav"] * multiplier
            break

    return df


def nav_df_from_mfapi(scheme_code: str) -> "Optional[pd.DataFrame]":
    """
    Fetch daily NAV history from mfapi.in.
    Returns DataFrame ['date', 'nav'] sorted ascending, or None on failure.
    """
    try:
        import pandas as pd
        import requests
        resp = requests.get(
            f"https://api.mfapi.in/mf/{scheme_code}",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=20,
        )
        resp.raise_for_status()
        records = resp.json().get("data", [])
        if not records:
            return None
        df = pd.DataFrame(records)
        df["date"] = pd.to_datetime(df["date"], dayfirst=True, errors="coerce")
        df["nav"]  = pd.to_numeric(df["nav"], errors="coerce")
        df = df.dropna(subset=["date", "nav"]).sort_values("date").reset_index(drop=True)
        return df if not df.empty else None
    except Exception:
        return None


def nav_df_from_amfi_portal(scheme_code: str) -> "Optional[pd.DataFrame]":
    """
    Fetch daily NAV history from the AMFI portal DownloadNAVHistoryReport.
    Same domain as NAVAll.txt (portal.amfiindia.com) — proven reachable.
    Returns DataFrame ['date', 'nav'] sorted ascending, or None on failure.
    """
    try:
        import pandas as pd
        import requests
        url = (
            "https://portal.amfiindia.com/DownloadNAVHistoryReport_Po.aspx"
            f"?frmdt=01-Apr-2000&todt=31-Mar-2030&Sch={scheme_code}"
        )
        resp = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            timeout=30,
        )
        resp.raise_for_status()
        rows = []
        for line in resp.text.splitlines():
            parts = line.split(";")
            if len(parts) < 6:
                continue
            try:
                nav_val  = float(parts[2].strip())
                date_val = pd.to_datetime(parts[5].strip(), dayfirst=True,
                                          errors="coerce")
                if date_val is not pd.NaT and nav_val > 0:
                    rows.append({"date": date_val, "nav": nav_val})
            except (ValueError, IndexError):
                continue
        if not rows:
            return None
        df = pd.DataFrame(rows).sort_values("date").reset_index(drop=True)
        return df if not df.empty else None
    except Exception:
        return None
