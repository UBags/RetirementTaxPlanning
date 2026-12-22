# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""nav_adjust.py -- take splits and consolidations out of a NAV series.

One implementation, used both for NAVs downloaded one fund at a time
(funddata/get_funds_data.py) and for the ones in the database
(ingest/nav_store.py).
"""
from __future__ import annotations

import logging

import pandas as pd

log = logging.getLogger(__name__)

# A one-day NAV ratio outside these is a candidate; nothing inside them is
# ever corrected.
SPLIT_RATIO = 0.40
CONSOLIDATION_RATIO = 2.5
UNIT_FACTORS = (10, 100, 1000)

# ── NAV base adjustments for known unit-split discontinuities ─────────
# Some funds underwent unit consolidation/split where the MFAPI NAV series
# has a discontinuity (e.g. NAV jumps from ~24 to ~2455 overnight).
# We normalise pre-split NAVs to the post-split base so that the entire
# series is continuous and return calculations are correct.
# Format: amfi_code → (cutoff_date, multiplier_for_navs_before_cutoff)
NAV_BASE_FIXES: dict[str, tuple[str, float]] = {
    # ── Overnight / Liquid fund consolidations (low→high NAV) ─────
    # Pre-split NAVs must be scaled UP to match post-consolidation base
    "120785": ("2018-05-03", 100),    # UTI Overnight Fund
    "140196": ("2017-07-02", 100),    # Edelweiss Liquid Fund
    "145536": ("2022-08-17",  10),    # ICICI Prudential Overnight Fund
    # ── Gold ETF face-value splits (high→low NAV) ────────────────
    # Pre-split NAVs must be scaled DOWN to match post-split base
    "113049": ("2021-02-22", 1/100),  # HDFC Gold ETF
    "105463": ("2021-03-30", 1/100),  # UTI Gold Exchange Traded Fund
    "111954": ("2022-01-10", 1/100),  # SBI Gold ETF
    "115127": ("2021-11-29", 1/100),  # Aditya Birla Sun Life Gold ETF
    "106193": ("2021-07-23", 1/10),   # Kotak Gold ETF
    "113434": ("2020-07-27", 1/100),  # Axis Gold ETF
    # ── Index ETF face-value splits (high→low NAV) ───────────────
    "112351": ("2017-07-28", 1/10),   # Kotak Nifty 50 ETF
    "135320": ("2023-09-26", 1/10),   # UTI Nifty 50 ETF
    "135853": ("2021-02-22", 1/10),   # HDFC Nifty 50 ETF
    "115512": ("2021-11-29", 1/10),   # ABSL Nifty 50 ETF
}


def is_unit_change(ratio: float) -> bool:
    """Is this one-day NAV ratio a round change of face value, within 3%?"""
    return any(abs(ratio * f - 1) < 0.03 or abs(ratio / f - 1) < 0.03
               for f in UNIT_FACTORS)


def is_debt(category) -> bool:
    return str(category or "").strip().lower().startswith("debt scheme")


def adjust(df: pd.DataFrame, amfi_code, strict: bool = False):
    """(corrected daily frame, [(cutoff, multiplier), ...]) from [date, nav].

    `df` is sorted by date. Each multiplier was applied to every NAV before
    its cutoff, in the order listed.

    STRICT CORRECTS ONLY A ROUND CHANGE OF FACE VALUE, for debt funds and IDCW
    plans. A bond write-off can take more than 60% off a debt fund, and a
    large payout can do it to an IDCW plan; rescaling the history would erase
    something that really happened.
    """
    # A NAV OF ZERO IS A FEED ARTEFACT, NOT A PRICE, and dropna does not
    # remove it. Left in, it does double damage: the split detector below sees
    # a ratio of 0.000, reads it as a 100:1 split, rescales all the GOOD
    # history before it by 1/100 -- and then breaks, spending the fund's one
    # permitted fix so that a genuine consolidation later is never repaired.
    #
    # SBI Overnight (101206) is exactly this. A single zero on 2006-07-29
    # shielded a real 100x consolidation on 2012-01-13, and the fund came out
    # of the corpus at 34% CAGR with 2226% volatility.
    df = df[df["nav"] > 0].copy()

    if df.empty:
        return df, []

    code_str = str(amfi_code)
    changes = []
    if code_str in NAV_BASE_FIXES:
        cutoff_str, multiplier = NAV_BASE_FIXES[code_str]
        cutoff = pd.Timestamp(cutoff_str)
        mask = df["date"] < cutoff
        df.loc[mask, "nav"] = df.loc[mask, "nav"] * multiplier
        if mask.any():
            changes.append((cutoff, multiplier))
        log.debug("NAV base fix applied for code %s: ×%.4f before %s (%d rows adjusted)",
                  code_str, multiplier, cutoff_str, mask.sum())

    # ── Auto-detect remaining splits: single-day NAV change > 60% ───────
    # Safety net for ETFs not yet in the manual table.
    # Handles both splits (high→low, ratio < 0.40) and consolidations
    # (low→high, ratio > 2.5).
    # Skip auto-detect if a manual fix was already applied.
    # RESCANNED UNTIL CLEAN, not once. The loop used to break after the first
    # correction, so a fund with two discontinuities kept the second. Each pass
    # fixes the earliest remaining one and rescans, because scaling the rows
    # before a cutoff changes every ratio at and before it. Capped so that a
    # pathological series cannot spin.
    _MAX_AUTO_FIXES = 6
    for _auto_pass in range(_MAX_AUTO_FIXES if code_str not in NAV_BASE_FIXES
                            else 0):
        navs = df["nav"].tolist()
        dates = df["date"].tolist()
        _fixed_this_pass = False
        for i in range(1, len(navs)):
            if navs[i - 1] > 0:
                ratio = navs[i] / navs[i - 1]
                if strict and not is_unit_change(ratio):
                    continue
                if ratio < SPLIT_RATIO:            # NAV fell > 60%
                    if ratio < 0.02:
                        multiplier = 1 / 100
                    elif ratio < 0.15:
                        multiplier = 1 / 10
                    else:
                        multiplier = ratio
                    cutoff = pd.Timestamp(dates[i])
                    pre = df["date"] < cutoff
                    df.loc[pre, "nav"] = df.loc[pre, "nav"] * multiplier
                    log.warning(
                        "AUTO split-fix for code %s: NAV dropped %.1f%% on %s "
                        "→ applied ×%.4f to %d pre-split rows",
                        code_str, (1 - ratio) * 100,
                        str(cutoff.date()), multiplier, pre.sum()
                    )
                    changes.append((cutoff, multiplier))
                    _fixed_this_pass = True
                    break                        # rescan from the top
                elif ratio > CONSOLIDATION_RATIO:
                    if ratio > 50:
                        multiplier = 100
                    elif ratio > 5:
                        multiplier = 10
                    else:
                        multiplier = ratio
                    cutoff = pd.Timestamp(dates[i])
                    pre = df["date"] < cutoff
                    df.loc[pre, "nav"] = df.loc[pre, "nav"] * multiplier
                    log.warning(
                        "AUTO consolidation-fix for code %s: NAV jumped %.0fx "
                        "on %s → applied ×%.1f to %d pre-split rows",
                        code_str, ratio, str(cutoff.date()),
                        multiplier, pre.sum()
                    )
                    changes.append((cutoff, multiplier))
                    _fixed_this_pass = True
                    break                        # rescan from the top

        if not _fixed_this_pass:
            break

    return df, changes
