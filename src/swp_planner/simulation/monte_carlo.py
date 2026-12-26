# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.

"""
monte_carlo.py – Sequence-of-Returns Risk via Historical Block Bootstrap.

METHOD
------
Two simulation modes are available:

1.  HISTORICAL BLOCK BOOTSTRAP (default, ``use_bootstrap=True``)
    ─────────────────────────────────────────────────────────────
    Instead of generating synthetic random returns from a log-normal
    distribution, we resample ACTUAL historical annual return sequences from:
      * Nifty 50 equity proxy   (via Nifty 50 Index Fund NAV history)
      * Nifty Composite Debt    (embedded in get_funds_data.py)

    Why block bootstrap rather than simple i.i.d. resampling?
    Indian equity markets exhibit:
      (a) Fat tails  — crashes are more severe than log-normal predicts.
      (b) Volatility clustering — a bad year is often followed by more bad
          years (e.g., 2008 was followed by a volatile 2009).
    Block bootstrap preserves this: we draw contiguous blocks of
    ``block_length`` consecutive years so that multi-year bear/bull runs
    are kept intact as a unit.

    Where it comes from:
      * Equity: the Nifty 50 at the end of each March, built in
        (NIFTY_50_MARCH).
      * Debt: Nifty Composite Debt Index extracted directly from the embedded
        _NIFTY_DEBT_DATA table in get_funds_data.py — NO network call needed.
        Pre-2016 months stitched with synthetic 5Y bond model (same as
        get_funds_data.get_debt_benchmark_monthly).
        Kept for a week in data/cache/mc_debt_index.csv.

    WHAT IS TAKEN FROM HISTORY
    How far each year was from the average of its index, not its level. For a
    year of the plan the deviations of Nifty 50 and of the debt index are
    weighted by what the plan holds in that very year, and scaled by how much
    the funds held move compared with the index (standard deviations, both from
    monthly figures): an equity savings fund is not the Nifty, nor a money
    market fund the composite debt index. Gold, hybrid and foreign funds go
    with the Nifty.

    Years are joined by date. Only financial years that both series have are
    used, March to March, and blocks are taken from an unbroken run of them, so
    that what happened to both in 2008-09 stays together.

    Band (HANDOVER 2.2), deliberately asymmetric, on the blended return:
        floor = mu_det[fy] − 2.5 × sigma[fy]
        cap   = mu_det[fy] + 3.0 × sigma[fy]

2.  LOG-NORMAL (``use_bootstrap=False``, or automatic fallback)
    ─────────────────────────────────────────────────────────────
    Parameters from return_chunks (mean) + linear allocation-weighted sigma
    (perfect-correlation upper bound = sum(w_i * sigma_i), matching the
    'Std:X.XX%' shown in View Fund Selection & Allocation).

CREDIT CRISES
─────────────
The history of an index says little about a fund whose bonds default. So on
top, and not averaged out again, there is a chance each year that debt funds
other than gilt and overnight lose part of their value, all at once. Both
figures are assumptions for the user to set, not estimates.

HOW A YEAR IS PROJECTED
───────────────────────
From the plan itself: what each purse has at the start, its growth, and the
money that comes in and goes out, each with its growth to the end of the year.
A simulated year multiplies what was there all year by
(1 + simulated) / (1 + planned), and money that came or went during it by the
square root of that. Without any volatility the result is the plan. Withdrawals stay as planned; where one purse runs out the other pays.
Taxes are those of the plan.

A path fails when income is not met (`ruin`), not when nothing is held: a plan
whose first money comes in its second year has not failed in its first.
`depleted_by_fy` has the share of paths with nothing left.
"""

from __future__ import annotations

import math
import warnings
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional, Tuple

import numpy as np

from swp_planner.core.models import AppState
from swp_planner.paths import CACHE_DIR, ensure_parent

if TYPE_CHECKING:                       # never executed
    # Seven functions below annotate parameters and returns as
    # "pd.DataFrame" while importing pandas inside their own bodies. The
    # annotations are strings so nothing breaks at runtime, but
    # typing.get_type_hints() on any of them would raise NameError and no
    # checker can resolve them. This block makes the name real for tooling
    # at zero import cost.
    import pandas as pd

# ─────────────────────────────────────────────────────────────────────────────
# MCResults data structure (backward-compatible: new fields have defaults)
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class MCResults:
    n_sims: int
    fy_labels: List[int]        # [1, 2, ..., 30]

    # Shape (30,) – percentile corpus (personal + HUF combined)
    corpus_p5:  np.ndarray
    corpus_p25: np.ndarray
    corpus_p50: np.ndarray
    corpus_p75: np.ndarray
    corpus_p95: np.ndarray
    corpus_det: np.ndarray      # deterministic base-case corpus (30,)

    # Shape (30,) – percentile net cash
    cash_p5:  np.ndarray
    cash_p25: np.ndarray
    cash_p50: np.ndarray
    cash_p75: np.ndarray
    cash_p95: np.ndarray
    cash_det: np.ndarray        # deterministic base-case net cash (30,)

    # Shape (30,) – fraction of sims whose income was not met BY this FY
    ruin_by_fy: np.ndarray

    # Raw arrays (n_sims, 30) – kept for fan chart + worst/best paths (float32)
    corpus_raw: np.ndarray
    cash_raw:   np.ndarray

    # Summary scalars
    ruin_probability: float
    median_final_corpus: float
    p5_final_corpus: float

    # Band and sigma arrays used in this run (30,)
    floors:   np.ndarray      # per-FY floor array  (mu − floor_multiplier·sigma)
    caps:     np.ndarray      # per-FY cap array    (mu + cap_multiplier·sigma)
    sigmas:   np.ndarray      # per-FY sigma array

    # Legacy compatibility — derived from arrays
    @property
    def floor_fy1_10(self) -> float:
        return float(self.floors[0]) if len(self.floors) > 0 else 0.0

    @property
    def floor_fy11_30(self) -> float:
        return float(self.floors[10]) if len(self.floors) > 10 else 0.0

    @property
    def cap_fy1_10(self) -> float:
        return float(self.caps[0]) if len(self.caps) > 0 else 0.0

    @property
    def cap_fy11_30(self) -> float:
        return float(self.caps[10]) if len(self.caps) > 10 else 0.0

    @property
    def sigma_used(self) -> float:
        return float(self.sigmas.mean()) if hasattr(self.sigmas, 'mean') else 0.0

    # Marginal ruin path (best-performing sim that still went bankrupt)
    marginal_ruin_idx:     Optional[int]
    marginal_ruin_corpus:  Optional[np.ndarray]
    marginal_ruin_returns: Optional[np.ndarray]
    marginal_ruin_fy:      Optional[int]

    # Method metadata (new — backward-compatible via defaults)
    method_used:    str = "log_normal"   # "block_bootstrap" or "log_normal"
    n_equity_years: int = 0              # Nifty 50 years in historical pool
    n_debt_years:   int = 0              # Debt Index years in historical pool
    block_length:   int = 3              # bootstrap block length in years
    #: Share of sims that had money and then had none left, by FY
    depleted_by_fy: Optional[np.ndarray] = None
    #: Share of simulated years cut off at the band
    clamped: float = 0.0
    #: The financial years history was drawn from: "2006-07 to 2024-25"
    history: str = ""
    credit_chance: float = 0.0
    credit_loss: float = 0.0


@dataclass(frozen=True)
class History:
    """An index, by financial year."""
    returns: dict               # {year in which it begins: fraction}
    sigma: float                # a year, from monthly returns

    def __len__(self) -> int:
        return len(self.returns)


def _fy_returns(monthly_levels: "pd.Series", low: float, high: float) -> History:
    """From month-end levels. A financial year goes from the end of one March to
    the end of the next: twelve months, not the eleven from the end of April."""
    march = {d.year: float(v) for d, v in monthly_levels.items()
             if d.month == 3}
    out = {y: march[y + 1] / march[y] - 1.0 for y in sorted(march)
           if y + 1 in march}
    # Ten years, as `std_dev` of a fund at most is
    monthly = monthly_levels.pct_change().dropna().iloc[-120:]
    return History({y: r for y, r in out.items() if low <= r <= high},
                   float(monthly.std() * math.sqrt(12)))


def nifty_history() -> History:
    """The Nifty 50 by financial year."""
    m = NIFTY_50_MARCH
    return History({y: m[y + 1] / m[y] - 1.0 for y in m if y + 1 in m},
                   NIFTY_50_SIGMA)


def _joined(eq: History, debt: History) -> list:
    """The longest unbroken run of financial years that both have."""
    best, run = [], []
    for y in sorted(set(eq.returns) & set(debt.returns)):
        run = run + [y] if run and run[-1] == y - 1 else [y]
        if len(run) > len(best):
            best = run
    return best


# ─────────────────────────────────────────────────────────────────────────────
# Cache file paths  (data/cache/, see swp_planner.paths)
# ─────────────────────────────────────────────────────────────────────────────

_DEBT_CACHE_CSV   = CACHE_DIR / "mc_debt_index.csv"
_CACHE_MAX_AGE_DAYS = 7          # re-download if cached file is older than this


def _cache_is_fresh(path: Path) -> bool:
    """Return True if the CSV cache exists and is < _CACHE_MAX_AGE_DAYS old."""
    if not path.exists():
        return False
    age = datetime.now() - datetime.fromtimestamp(path.stat().st_mtime)
    return age < timedelta(days=_CACHE_MAX_AGE_DAYS)


# Nifty 50  –  part of the program, no download
# ─────────────────────────────────────────────────────────────────────────────

#: Close on the last trading day of each March (NSE). Without dividends, which
#: does not matter here: only how far a year was from the average is used.
#: Add a figure every April.
NIFTY_50_MARCH = {
    2000: 1528.45, 2001: 1148.20, 2002: 1129.55, 2003: 978.20, 2004: 1771.90,
    2005: 2035.65, 2006: 3402.55, 2007: 3821.55, 2008: 4734.50, 2009: 3020.95,
    2010: 5249.10, 2011: 5833.75, 2012: 5295.55, 2013: 5682.55, 2014: 6704.20,
    2015: 8491.00, 2016: 7738.40, 2017: 9173.75, 2018: 10113.70,
    2019: 11623.90, 2020: 8597.75, 2021: 14690.70, 2022: 17464.75,
    2023: 17359.75, 2024: 22326.90, 2025: 23519.35, 2026: 22331.40,
}
#: A year, from ten years of monthly returns, as `std_dev` of a fund is: that
#: of the index funds on the Nifty 50
NIFTY_50_SIGMA = 0.1665

_MIN_JOINED = 10      # years in a row that both histories have
#: Rs lakh a year. Less than this unpaid is rounding
NOT_MET = 0.01


# ─────────────────────────────────────────────────────────────────────────────
# Nifty Composite Debt Index — extracted from get_funds_data.py (zero network)
# ─────────────────────────────────────────────────────────────────────────────

def _load_debt_cache() -> Optional[History]:
    """Load cached debt annual returns from mc_debt_index.csv.
    Returns None if missing or stale. Files from before returns were taken from
    March to March have no `march_to_march` column, and are made again."""
    if not _cache_is_fresh(_DEBT_CACHE_CSV):
        return None
    try:
        import pandas as pd
        df = pd.read_csv(_DEBT_CACHE_CSV)
        if len(df) < 10:
            return None
        return History({int(fy[2:6]): float(r) for fy, r in zip(
            df["fy"], df["march_to_march"])}, float(df["sigma"].iloc[0]))
    except Exception:
        return None


def _save_debt_cache(h: History) -> None:
    """Columns: fy (e.g. 'FY2000-2001'), march_to_march, sigma."""
    try:
        import pandas as pd
        pd.DataFrame({
            "fy": [f"FY{y}-{y + 1}" for y in h.returns],
            "march_to_march": list(h.returns.values()),
            "sigma": h.sigma,
        }).to_csv(ensure_parent(_DEBT_CACHE_CSV), index=False)
    except Exception:
        pass


def debt_history() -> Optional[History]:
    """
    Return Nifty Composite Debt Index returns by financial year.

    Source: embedded _NIFTY_DEBT_DATA in get_funds_data.py (weekly Nifty
    Composite Debt Index prices, Apr-2016 → present) stitched with a
    synthetic 5Y bond index for pre-2016 months — the same series used
    for debt fund Alpha/Beta calculations.

    This requires NO network call.  get_funds_data.py is imported from the
    same directory as this script.
    Results are saved to mc_debt_index.csv for transparency.
    Returns None if get_funds_data.py is not importable or data is too short.
    """
    # ── 1. Try local cache ────────────────────────────────────────────────────
    cached = _load_debt_cache()
    if cached is not None:
        return cached

    # ── 2. Import get_funds_data and call get_debt_benchmark_monthly ──────────
    try:
        import pandas as pd

        from swp_planner.funddata import get_funds_data as gfd

        # Returns monthly return fractions from 2000-01 onward
        monthly: pd.Series = gfd.get_debt_benchmark_monthly(
            pd.Timestamp("2000-01-01"))
        if monthly is None or len(monthly) < 12:
            return None

        # Reconstruct cumulative price index, then compute April–March FY returns
        monthly.index = pd.DatetimeIndex(monthly.index)
        prices = (1.0 + monthly).cumprod()

        got = _fy_returns(prices, -0.50, 0.50)      # sanity bounds for debt
        if len(got) < 10:
            return None
        _save_debt_cache(got)                       # write mc_debt_index.csv
        return got

    except Exception:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Block bootstrap return generator
# ─────────────────────────────────────────────────────────────────────────────

def _block_bootstrap_returns(
    eq_dev:        np.ndarray,   # equity: each year less the average, (n,)
    dbt_dev:       np.ndarray,   # debt, for the same years, (n,)
    w_equity,                    # (30,) or a number: weight x how much the
    w_debt,                      #   funds held move compared with the index
    mu_det:        np.ndarray,   # per-FY deterministic expected returns (30,)
    n_sims:        int,
    block_length:  int,
    floors:        np.ndarray,   # per-FY floor array (30,)
    caps:          np.ndarray,   # per-FY cap array   (30,)
    rng:           np.random.Generator,
) -> np.ndarray:
    """
    (n_sims, 30) portfolio returns in blocks of consecutive years.

    Both series are drawn with the same years, which keeps what happened to
    them together. All starts are drawn at once; the only loop is over blocks.
    """
    N_YEARS = 30
    n = len(eq_dev)
    if n != len(dbt_dev):
        raise ValueError("Equity and debt have to be for the same years.")
    block = max(1, min(block_length, n))
    n_blocks = math.ceil(N_YEARS / block)
    starts = rng.integers(0, n - block + 1, size=(n_sims, n_blocks))
    idx = (starts[:, :, None] + np.arange(block)).reshape(n_sims, -1)[:, :N_YEARS]

    port = mu_det + w_equity * eq_dev[idx] + w_debt * dbt_dev[idx]
    # HANDOVER 2.2: both bounds are measured from mu_det
    return np.minimum(np.maximum(port, floors), caps)


def _held(state: AppState, det_y) -> dict:
    """What is held at the start of each year, as shares (30,): `equity` (with
    gold, hybrid and foreign funds), `debt`, and `credit`, the part of it in
    debt funds other than gilt and overnight. With `sigma_equity` and
    `sigma_debt`, the volatility of the funds in each, None where not known."""
    out = {k: np.zeros(30) for k in ("equity", "debt", "credit")}
    sig = {k: [None] * 30 for k in ("equity", "debt")}
    for i in range(30):
        y = det_y[max(0, i - 1)]                    # the year before's end
        value = {k: getattr(y, f"corpus_{k}_personal")
                 + getattr(y, f"corpus_{k}_huf")
                 for k in ("debt", "equity", "other")}
        total = sum(value.values())
        funds = state.get_funds_for_year(i + 1)
        if total <= 1e-9:                           # nothing yet: the mix
            value = {k: sum(f.allocation for f in funds if f.fund_type == k)
                     for k in value}
            total = sum(value.values()) or 1.0
        out["debt"][i] = value["debt"] / total
        out["equity"][i] = 1.0 - out["debt"][i] if any(
            value.values()) else 0.0
        for k in sig:
            mine = [f for f in funds if (f.fund_type == "debt") == (k == "debt")]
            known = [f for f in mine if f.std_dev]
            w = sum(f.allocation for f in known)
            if w > 0:
                sig[k][i] = sum(f.allocation * f.std_dev for f in known) / w / 100
            elif i:                                 # left from earlier periods
                sig[k][i] = sig[k][i - 1]
            if k == "debt":
                risky = sum(f.allocation for f in mine if not any(
                    x in (f.amfi_fund_type or "").lower()
                    for x in ("gilt", "overnight")))
                whole = sum(f.allocation for f in mine)
                out["credit"][i] = out["debt"][i] * (
                    risky / whole if whole else 1.0)
    return {**out, "sigma_equity": sig["equity"], "sigma_debt": sig["debt"]}


def _flows(rows, start: float) -> Tuple[np.ndarray, ...]:
    """Of a purse, by year (30,): what a rupee held all year grows to, money in
    and money out with growth to the end of the year, and money out as paid."""
    grow, came, went, paid = (np.ones(30), np.zeros(30), np.zeros(30),
                              np.zeros(30))
    has = start
    for r in rows:
        i = r.fy_year - 1
        end = r.corpus_debt_end + r.corpus_equity_end + r.corpus_other_end
        if i >= 30:
            break
        out = r.wd_debt + r.wd_equity + r.wd_other
        new = r.windfall_personal + r.windfall_huf
        if r.month_idx == 0 and start > 0:
            new = max(0.0, new - start)             # shown as money in
        g = (end + out - new) / has if has > 1e-9 else 1.0
        grow[i] *= g
        came[i] = came[i] * g + new
        went[i] = went[i] * g + out
        paid[i] += out
        has = end
    return grow, came, went, paid


# ─────────────────────────────────────────────────────────────────────────────
# Log-normal helpers (retained as fallback)
# ─────────────────────────────────────────────────────────────────────────────

def _portfolio_sigma(state: AppState) -> float:
    """
    Allocation-weighted annual portfolio sigma from fund std_devs.

    Uses the linear allocation-weighted average (perfect-correlation upper bound):
        sigma = sum(w_i * sigma_i)

    This is the HIGHEST valid portfolio std dev estimate — it assumes all funds
    move in perfect lockstep.  It matches the 'Std:X.XX%' value shown in the
    View Fund Selection & Allocation dialog.

    Formula ordering for reference:
        rms_correct = sqrt(sum(w_i² * sigma_i²))   ← zero-correlation lower bound
        lin         = sum(w_i * sigma_i)            ← perfect-correlation upper bound  [used here]
        rms_old     = sqrt(sum(w_i * sigma_i²))     ← NOT a valid portfolio formula;
                                                       by Jensen: sqrt(E[σ²]) ≥ E[σ],
                                                       so rms_old ≥ lin (overestimates)
    """
    active = [f for f in state.funds if f.allocation > 0]
    total  = sum(f.allocation for f in active)
    if total == 0 or not active:
        return 0.0097
    return sum((f.allocation / total) * (f.std_dev / 100.0) for f in active)


def _per_chunk_sigmas(state: AppState) -> np.ndarray:
    """
    Return a (30,) array of annualised portfolio sigma, one value per FY.

    Each sigma is the linear allocation-weighted average of fund std_devs
    (perfect-correlation upper bound), matching the 'Std:X.XX%' shown in
    the View Fund Selection & Allocation dialog.

    If allocation_chunks are defined, each chunk's funds produce a separate
    sigma for the years that chunk covers.  Uses optimized_sigma() which
    respects target_weights (post-optimizer) when available.
    Falls back to the flat portfolio sigma when no chunks exist.
    """
    flat_sigma = _portfolio_sigma(state)
    sigmas = np.full(30, flat_sigma)

    if not state.allocation_chunks:
        return sigmas

    for ac in state.allocation_chunks:
        chunk_sigma = ac.optimized_sigma()
        yr_from = max(1, ac.year_from)
        yr_to   = min(30, ac.year_to)
        for fy in range(yr_from, yr_to + 1):
            sigmas[fy - 1] = chunk_sigma

    return sigmas


def _lognormal_returns(
    mu_det:        np.ndarray,
    sigma:         np.ndarray,     # (30,) per-FY sigma
    n_sims:        int,
    floors:        np.ndarray,     # (30,) per-FY floor
    caps:          np.ndarray,     # (30,) per-FY cap
    rng:           np.random.Generator,
) -> np.ndarray:
    mu_ln = np.log(1.0 + mu_det) - 0.5 * sigma ** 2
    z     = rng.standard_normal((n_sims, 30))
    r     = np.exp(mu_ln[np.newaxis, :] + sigma[np.newaxis, :] * z) - 1.0
    # The log-normal tail is unbounded above; without the cap a low-sigma debt
    # portfolio can still draw an implausible year that compounds forever.
    r     = np.maximum(r, floors[np.newaxis, :])
    r     = np.minimum(r, caps[np.newaxis, :])
    return r


# ─────────────────────────────────────────────────────────────────────────────
# Main entry point
# ─────────────────────────────────────────────────────────────────────────────

#: Number of financial years this module's arrays are built for.  mu_det,
#: sigmas, floors, caps are all np.full(MC_FIXED_HORIZON, ...), corpus_p50 and
#: friends are MC_FIXED_HORIZON-element, and mc_history.json plus the five
#: bootstrap snapshots assume it.  Making this follow state.horizon is Phase D
#: -- 18 sites.  Until then run_monte_carlo() refuses a plan of another length
#: rather than returning 30 numbers for it.
MC_FIXED_HORIZON = 30


class MonteCarloHorizonUnsupported(ValueError):
    """Raised when the plan horizon is not the one this module is built for.

    A distinct type so the GUI can catch exactly this and explain it, rather
    than a bare ValueError from somewhere in the arithmetic.
    """


def run_monte_carlo(
    state: AppState,
    n_sims:         int   = 2000,
    sigma_override: Optional[float] = None,
    floor_multiplier: float = 2.5,
    cap_multiplier:   float = 3.0,
    seed:           int   = 42,
    use_bootstrap:  bool  = True,
    block_length:   int   = 3,
    gross_schedule: Optional[dict] = None,
    transition_plan=None,
    credit_chance:  float = 0.0,
    credit_loss:    float = 0.0,
) -> MCResults:
    """
    Run Monte Carlo sequence-of-returns simulation. See the module docstring.

    Parameters
    ----------
    floor_multiplier : Number of sigmas below the mean to set the per-FY
        return floor.  Default 2.5 → floor = mu − 2.5σ per chunk.
    cap_multiplier : Number of sigmas above the mean to set the per-FY
        return cap.  Default 3.0 → cap = mu + 3.0σ per chunk.
        The band is deliberately asymmetric: the base return is already
        left-skewed by the min(Avg_CAGR_*) choice, so less downside room is
        needed and the upside tail is not truncated as tightly.
    use_bootstrap : If True (default), uses Historical Block Bootstrap with
        real Nifty 50 equity and Nifty Composite Debt Index history.
        Falls back to log-normal if data is unavailable.
    block_length  : Consecutive years per bootstrap block (default 3).
        Larger values = stronger volatility clustering.
    gross_schedule : The withdrawals project_plan() settled on. With it, a year
        in which the plan itself does not meet its income counts as not met in
        every path. Without it annual_requirements are gross withdrawals.
    credit_chance, credit_loss : 0 to 1. Each year, how likely a credit crisis
        is, and how much debt funds other than gilt and overnight then lose.
    """
    # Every array below is MC_FIXED_HORIZON-long.  A shorter or longer plan
    # would silently get a 30-year answer, so refuse instead: wrong numbers
    # that look right are worse than no numbers.  Lifting this is Phase D.
    if state.horizon != MC_FIXED_HORIZON:
        raise MonteCarloHorizonUnsupported(
            f"Monte Carlo is built for a {MC_FIXED_HORIZON}-year plan; this "
            f"plan runs {state.horizon} financial years. Running it anyway "
            f"would produce {MC_FIXED_HORIZON} years of output for a "
            f"{state.horizon}-year plan. Supporting a variable horizon here "
            "is Phase D (18 sites, plus mc_history.json and the five "
            "bootstrap snapshots)."
        )

    rng    = np.random.default_rng(seed)
    mu_det = np.array([state.get_return_rate(fy)
                       for fy in range(1, MC_FIXED_HORIZON + 1)])

    # ── Per-chunk sigma and return band ───────────────────────────────────────
    if sigma_override is not None:
        sigmas = np.full(MC_FIXED_HORIZON, sigma_override)
    else:
        sigmas = _per_chunk_sigmas(state)

    floors = mu_det - floor_multiplier * sigmas
    caps   = mu_det + cap_multiplier   * sigmas

    # ── Deterministic base from engine ───────────────────────────────────────
    from swp_planner.core.engine import Engine
    from swp_planner.core.pro_rated_utils import months_in_fy
    # The deterministic spine every simulated path is scaled against. It has
    # to use the same withdrawal schedule the paths do, or the baseline and
    # the simulation are describing different plans.
    p_mon, det_y, h_mon, _ = Engine(state, gross_schedule=gross_schedule,
                              transition_plan=transition_plan).run()
    det_corpus, det_huf_corp = (np.array([
        getattr(r, f"corpus_debt_{p}") + getattr(r, f"corpus_equity_{p}")
        + getattr(r, f"corpus_other_{p}") for r in det_y])
        for p in ("personal", "huf"))
    det_net_cash = np.array([r.net_cash_total for r in det_y])
    held = _held(state, det_y)

    # ── Select simulation method ──────────────────────────────────────────────
    method_used, history = "log_normal", ""
    n_eq_yrs = n_dbt_yrs = 0
    eq_hist = dbt_hist = None
    if use_bootstrap:
        eq_hist  = nifty_history()
        dbt_hist = debt_history()
        years = _joined(eq_hist, dbt_hist) if eq_hist and dbt_hist else []
        if len(years) >= _MIN_JOINED:
            n_eq_yrs, n_dbt_yrs = len(eq_hist), len(dbt_hist)
            history = (f"{years[0]}-{(years[0] + 1) % 100:02d} to "
                       f"{years[-1]}-{(years[-1] + 1) % 100:02d}")

            def moves(h, sigmas_held):
                """(each year less the average, how the funds compare)"""
                r = np.array([h.returns[y] for y in years])
                return r - r.mean(), np.array([
                    1.0 if s is None or not h.sigma else s / h.sigma
                    for s in sigmas_held])
            eq_dev, eq_scale = moves(eq_hist, held["sigma_equity"])
            dbt_dev, dbt_scale = moves(dbt_hist, held["sigma_debt"])
            r_sim = _block_bootstrap_returns(
                eq_dev, dbt_dev, held["equity"] * eq_scale,
                held["debt"] * dbt_scale, mu_det=mu_det, n_sims=n_sims,
                block_length=block_length, floors=floors, caps=caps, rng=rng)
            method_used = "block_bootstrap"
        else:
            _what = ("the history of the debt index is not available"
                     if not dbt_hist else f"only {len(years)} financial years "
                     "in a row are in both histories")
            import textwrap as _tw
            _msg = _tw.fill(
                f"Block bootstrap: {_what}. Falling back to log-normal.",
                width=80,
            )
            warnings.warn(_msg, RuntimeWarning, stacklevel=2)
    if method_used == "log_normal":
        r_sim = _lognormal_returns(mu_det, sigmas, n_sims, floors, caps, rng)
    clamped = float(((r_sim <= floors) | (r_sim >= caps)).mean()
                    ) if (sigmas > 0).any() else 0.0

    if credit_chance > 0 and credit_loss > 0:
        # Drawn on its own, so that the same seed gives the same markets
        crisis = np.random.default_rng([seed, 1]).random(
            (n_sims, 30)) < credit_chance
        r_sim = (1.0 + r_sim) * (1.0 - crisis * credit_loss * held["credit"]
                                 ) - 1.0

    # ── Simulate ─────────────────────────────────────────────────────────────
    # The first year runs from the start of the plan to March. In float64, and
    # only then rounded: float32 powers differ in the last digit between
    # processors with AVX-512 and those without.
    x = (1.0 + r_sim) / (1.0 + mu_det)
    first_year = months_in_fy(state.investment_date, 1) / 12
    if first_year < 1:
        x[:, 0] **= first_year
    # float32 throughout halves memory (240 MB vs 480 MB at 1 M sims), and
    # seven digits are more than enough for lakhs.
    x = x.astype(np.float32)

    purses = []
    for rows, name, end in ((p_mon, "personal", det_corpus),
                            (h_mon, "huf", det_huf_corp)):
        start = state.opening_money(name)
        grow, came, went, paid = _flows(rows, start)
        # Whatever the rows do not show, so that the plan comes out exactly
        before = np.concatenate([[start], end[:-1]])
        came = came + end - (before * grow + came - went)
        purses.append([np.full(n_sims, start, dtype=np.float32),
                       *(a.astype(np.float32) for a in (grow, came, went, paid))])

    # A year the plan itself leaves short is short in every path
    det_short = np.zeros(30)
    if gross_schedule is not None:
        det_short = np.array([
            state.get_requirement(fy) * months_in_fy(state.investment_date, fy)
            / 12 for fy in range(1, 31)]) - det_net_cash

    corpus_all  = np.empty((n_sims, 30), dtype=np.float32)
    cash_all    = np.empty((n_sims, 30), dtype=np.float32)
    first_short = np.full(n_sims, 99, dtype=np.int8)     # FY; 99: never
    had, empty  = np.zeros(n_sims, dtype=bool), np.zeros(n_sims, dtype=bool)
    ruin_by_fy  = np.zeros(30, dtype=np.float64)
    depleted    = np.zeros(30, dtype=np.float64)
    zero = np.float32(0.0)
    for fi in range(30):
        full, half = x[:, fi], np.sqrt(x[:, fi])
        left, lack = [], []
        for has, grow, came, went, _ in purses:
            v = has * grow[fi] * full + (came[fi] - went[fi]) * half
            left.append(np.maximum(zero, v))
            lack.append(np.maximum(zero, -v))
        unpaid = np.zeros(n_sims, dtype=np.float32)
        for me, other in ((0, 1), (1, 0)):
            # Where one purse runs out, the other pays
            helped = np.minimum(lack[me], left[other])
            left[other] = left[other] - helped
            grow, went, paid = (purses[me][k] for k in (1, 3, 4))
            if went[fi] > 0:
                # From its value at the end of the year to rupees when due
                unpaid += (lack[me] - helped) / half * (paid[fi] / went[fi])
        for k in (0, 1):
            purses[k][0] = left[k]
        corpus = left[0] + left[1]
        corpus_all[:, fi] = corpus
        cash_all[:, fi] = np.float32(det_net_cash[fi]) - unpaid

        short = (unpaid > NOT_MET) | (det_short[fi] > 2 * NOT_MET)
        first_short[short & (first_short == 99)] = fi + 1
        ruin_by_fy[fi] = (first_short < 99).mean()
        empty |= had & (corpus <= np.float32(0.01))
        had |= corpus > np.float32(0.01)
        depleted[fi] = empty.mean()
    ever_ruined = first_short < 99

    # ── Marginal ruin path ───────────────────────────────────────────────────
    mri = mrc = mrr = mrfy = None
    if ever_ruined.any():
        ri       = np.where(ever_ruined)[0]
        geom_ret = np.exp(np.log1p(r_sim[ri].astype(np.float64)).mean(axis=1)) - 1.0
        best     = int(np.argmax(geom_ret))
        mri      = int(ri[best])
        mrc      = corpus_all[mri].astype(np.float64)
        mrr      = r_sim[mri]
        mrfy     = int(first_short[mri])

    # ── Percentiles — np.quantile with interpolation='lower' ─────────────────
    # np.quantile uses the introselect partial-sort algorithm: O(N) per
    # percentile vs O(N log N) for a full sort.  With axis=0 NumPy processes
    # all 30 columns in one C-level pass, keeping the working set in cache.
    # At 1 M sims this is ~4–6× faster than the 60-column np.sort approach.
    PCTS   = [0.05, 0.25, 0.50, 0.75, 0.95]
    c_pcts = np.quantile(corpus_all, PCTS, axis=0).astype(np.float64)  # (5, 30)
    n_pcts = np.quantile(cash_all,   PCTS, axis=0).astype(np.float64)  # (5, 30)

    c5, c25, c50, c75, c95 = c_pcts
    n5, n25, n50, n75, n95 = n_pcts

    return MCResults(
        n_sims=n_sims,
        fy_labels=list(range(1, 31)),
        corpus_p5=c5, corpus_p25=c25, corpus_p50=c50, corpus_p75=c75, corpus_p95=c95,
        corpus_det=det_corpus + det_huf_corp,
        cash_p5=n5, cash_p25=n25, cash_p50=n50, cash_p75=n75, cash_p95=n95,
        cash_det=det_net_cash,
        ruin_by_fy=ruin_by_fy,
        corpus_raw=corpus_all,   # float32 — avoids 240 MB copy; callers that
        cash_raw=cash_all,       # need float64 can cast locally
        ruin_probability=float(ever_ruined.mean()),
        median_final_corpus=float(c50[-1]),
        p5_final_corpus=float(c5[-1]),
        floors=floors, caps=caps, sigmas=sigmas,
        marginal_ruin_idx=mri, marginal_ruin_corpus=mrc,
        marginal_ruin_returns=mrr, marginal_ruin_fy=mrfy,
        method_used=method_used,
        n_equity_years=n_eq_yrs, n_debt_years=n_dbt_yrs,
        block_length=block_length,
        depleted_by_fy=depleted, clamped=clamped, history=history,
        credit_chance=credit_chance, credit_loss=credit_loss,
    )