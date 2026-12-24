# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.

"""
fund_analyser_v4.py
===================
Indian Mutual Fund Metrics Analyser – Version 4

New in v4 (over v3):
  1. Three explicit lookback windows – all five metrics computed for each:
       - 10-Year  (last 120 months; blank when the fund is younger):
           Std_Dev_10Y, Sharpe_10Y, Sortino_10Y, Max_DD_10Y, Calmar_10Y
       - 5-Year   (last 60 months):
           Std_Dev_5Y,  Sharpe_5Y,  Sortino_5Y,  Max_DD_5Y,  Calmar_5Y
       - 3-Year   (last 36 months):
           Std_Dev_3Y,  Sharpe_3Y,  Sortino_3Y,  Max_DD_3Y,  Calmar_3Y
       Total: 15 per-window columns.  Minimum required history: 12 months
           (lowered from 36; see MIN_HISTORY for what that costs).

  2. Three Combined_Ratio columns – sqrt(Sortino_XY × Calmar_XY):
       Combined_Ratio_10Y, Combined_Ratio_5Y, Combined_Ratio_3Y
       0 when either component ≤ 0; NaN when one is missing.

  3. Output sorted by Combined_Ratio_10Y desc → 5Y desc → 3Y desc (NaN last).

  4. Calmar numerator corrected to true CAGR (nav_end/nav_start)^(1/years) − 1,
     replacing the earlier arithmetic-mean × 12 approximation.

  5. Two new output columns inserted after Match Quality:
       Allocation_L     – placeholder column, always 0; populate manually
                          once fund selection is finalised.
       Worst_Exp_Ret_%  – min(Avg_CAGR_3Y, Avg_CAGR_5Y, Avg_CAGR_7Y,
                          Avg_CAGR_10Y) adjusted for a −0.40% STT hit on
                          Arbitrage / Tax Efficient Income funds.  1Y is
                          deliberately excluded.  The point-in-time
                          3Y/5Y/7Y/10Y_CAGR columns are a fallback only, used
                          when no Avg_CAGR_* column is present at all.
                          (This header previously read "min(1Y, 3Y, 5Y, 10Y
                          CAGR)", which never matched the computation.)

  6. KNOWN_CODE_OVERRIDES dict – hard-pins exact AMFI codes for funds where
     auto-resolution collides (highest priority over all other resolution paths).
     Current pins: Axis Short Duration, UTI Short Duration, and the four
     Income-Plus-Arbitrage FoF variants.

  7. Alpha/Beta/Treynor computed once on the longest available window (≤ 10Y)
     for regression stability; written to Alpha_10Y / Beta_10Y / Treynor_10Y.

Carried over from v3:
  - Dynamic Risk-Free Rate from overnight fund NAVs (RBI repo fallback pre-2019).
  - Nifty Composite Debt Index benchmark for debt/hybrid Alpha/Beta/Treynor.
  - AMFI NAVAll.txt resolution with Direct-Growth plan priority picker.
  - Pre-start overnight fund code trimming (OVERNIGHT_MIN_START guard).

Dependencies
------------
  pip install pandas numpy scipy yfinance requests tqdm

Usage
-----
  python fund_analyser_v4.py                          # reads Fund_Details.csv
  python fund_analyser_v4.py --input MyFunds.csv
  python fund_analyser_v4.py --workers 8
  python fund_analyser_v4.py --amfi-map amfi_map.csv

Building / reviewing the AMFI code map
---------------------------------------
  python fund_analyser_v4.py --build-map-only
"""

import argparse
import io
import json
import logging
import re
import sys
import threading
import time

# Suppress numpy/pandas RuntimeWarnings from degenerate statistical computations
# (e.g. std/var on single-element or near-constant series like overnight fund returns).
# These are expected and handled by NaN guards in the code.
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd
import requests
from scipy import stats
from tqdm import tqdm

from swp_planner.config.chunk_defaults import TROUGH_WEIGHTS, low_high_column
from swp_planner.core import forward_return
from swp_planner.fund_filters.maturity import maturity
from swp_planner.funddata import nav_adjust
from swp_planner.funddata.amfi_format import canonical_category, split_nav_line
from swp_planner.funddata.fund_list import rows_from_db
from swp_planner.ingest.nav_store import NavReader, default_dsn
from swp_planner.paths import FUNDS_DIR, LOGS_DIR, ensure_parent

warnings.filterwarnings("ignore", category=RuntimeWarning, module=r"(numpy|pandas|scipy).*")

# ── optional: yfinance ────────────────────────────────────────────────────────
try:
    import yfinance as yf
    HAS_YF = True
except ImportError:
    HAS_YF = False

# ═══════════════════════════════════════════════════════════════════════════════
# CONFIGURATION
# ═══════════════════════════════════════════════════════════════════════════════

NIFTY_TICKER       = "^NSEI"
HYBRID_EQ_WEIGHT   = 0.65
HYBRID_DEBT_WEIGHT = 0.35

# ── Bond index mode ───────────────────────────────────────────────────────────
# True  → fetch Nifty Composite Debt Index from NSE public API (recommended).
#         Falls back to the synthetic 5Y bond index if the API is unavailable.
# False → always use the synthetic 5Y bond index derived from the Rf series.
USE_ACTUAL_BOND_INDEX = True

# CLI defaults, all under data/funds/ (see swp_planner.paths). The GUI always
# passes explicit --input/--output paths inside the per-user output folder.
INPUT_FILE         = str(FUNDS_DIR / "Fund Details.csv")
OUTPUT_FILE        = str(FUNDS_DIR / "Fund_Metrics_Output.csv")
ERROR_FILE         = str(FUNDS_DIR / "Fund_Metrics_Errors.csv")
AMFI_MAP_FILE      = str(FUNDS_DIR / "amfi_map.csv")

MFAPI_BASE         = "https://api.mfapi.in/mf"

# AMFI NAVAll.txt – daily updated master file with ALL scheme codes
AMFI_NAV_ALL_URL   = "https://www.amfiindia.com/spages/NAVAll.txt?t=1"

# ── Hard-coded AMFI code overrides ───────────────────────────────────────────
# Use this dict to pin specific fund names to exact AMFI codes when auto-
# resolution produces the wrong match (e.g. two similarly-named funds).
# Keys must match the "Fund Name" column in Fund Details.csv exactly.
# Priority: KNOWN_CODE_OVERRIDES > pre-supplied CSV column > amfi_map.csv > auto-resolve.
KNOWN_CODE_OVERRIDES: dict[str, str] = {
    # Short Duration collision – two funds resolve to same code without this
    "Axis Short Duration Fund":                          "120510",
    "UTI Short Duration Fund":                           "120718",
    # Income-Plus-Arbitrage FoF series – correct codes confirmed manually
    "Axis Income Plus Arbitrage Active FoF":             "147889",
    "DSP Income Plus Arbitrage Omni FoF":                "130493",
    "HDFC Income Plus Arbitrage Active FoF":             "130543",
    "ICICI Prudential Income Plus Arbitrage Omni FoF":   "120313",
}

# ── Fund types that receive a −0.40% STT adjustment on their CAGR ────────────
# (post-budget Securities Transaction Tax increase on equity-arbitrage strategies)
# Used when computing Worst_Exp_Ret_% in the output.
STT_HIT_TYPES: set[str] = {"arbitrage", "tax efficient income"}
STT_HIT = 0.004

REQUEST_TIMEOUT    = (8, 30)   # (connect_timeout, read_timeout) in seconds
                               # Fast-fail on connection; allow 30s for data transfer
MAX_RETRIES        = 2         # Reduced: fewer retries on unreachable hosts
RETRY_BACKOFF      = 1.5

# mfapi.in publishes no limit but enforces one. Eight unpaced workers drew 429s
# on roughly half their requests, and the two quick retries landed inside the
# same window, so large funds vanished from the output while small ones stayed.
MFAPI_INTERVAL        = 0.5    # seconds between requests, ACROSS all threads
RATE_LIMIT_RETRIES    = 8
RATE_LIMIT_WAIT       = 5.0    # doubled per attempt when no Retry-After given
RATE_LIMIT_MAX_WAIT   = 120.0

# Above this share of funds lost to the NETWORK (not to short history), the
# run is not a result and must not replace the last good one.
MAX_NETWORK_FAILURES  = 0.02

# Lookback windows
WINDOW_3Y   = 36    # months for the 3-year window
WINDOW_5Y   = 60    # months for the 5-year window  (Sharpe, Sortino, Std_Dev)
WINDOW_7Y   = 84    # months for the 7-year window
WINDOW_10Y  = 120   # months for the 10-year window (Alpha, Beta, Treynor, Max_DD, Calmar)
MIN_HISTORY = 12    # minimum months required to attempt any computation
# LOWERED FROM 36 ON 2026-08-07. At 36 the floor rejected 393 funds of 1,379 --
# every fund launched inside three years, which in this market is most of the
# thematic, momentum, multi-asset and arbitrage universe, plus whole categories
# where the newest funds are the only ones anyone is choosing between.
#
# A fund under three years old has its ratios in the _SI (since inception)
# columns only. The 3Y, 5Y, 7Y and 10Y ones are blank until it has lived
# through the whole window.

# ── Overnight fund Direct-Growth AMFI codes (source of dynamic Rf) ───────────
# EVERY CODE HERE WAS CHECKED BY NAME AGAINST mfapi.in ON 2026-12-23. Four used
# to point at a smallcap index fund, two Sundaram equity plans and a Vodafone
# Idea side-pocket. They had replaced the right ones, which were rejected for
# having history from 2013: HDFC, SBI and UTI turned existing cash funds into
# their overnight funds in 2018, so an early start is correct for them, and
# the months before OVERNIGHT_MIN_START are dropped instead.
OVERNIGHT_CODES = {
    "Axis Overnight Fund":                  146675,
    "DSP Overnight Fund":                   146062,
    "Nippon India Overnight Fund":          145810,
    "Tata Overnight Fund":                  146980,
    "Kotak Overnight Fund":                 146141,
    "HSBC Overnight Fund":                  147287,
    "Aditya Birla Sun Life Overnight Fund": 145486,
    "UTI Overnight Fund":                   120785,
    "HDFC Overnight Fund":                  119110,
    "SBI Overnight Fund":                   119833,
    "ICICI Prudential Overnight Fund":      145536,
}

# NAVs before this date are not used
OVERNIGHT_MIN_START = pd.Timestamp("2018-06-01")

# No overnight fund earns more than this in a month (18% a year), or loses.
# A series that does is some other fund, and is left out whole.
OVERNIGHT_MAX_MONTH = 0.015
OVERNIGHT_MIN_MONTH = -0.001

# ── RBI repo-rate fallback Rf for periods before overnight fund data ──────────
# Monthly decimal rates (= annual_rate / 12).
# Each entry is (start_year_month, monthly_rate); applies until the next entry.
# Source: RBI monetary policy history.
RBI_REPO_FALLBACK = [
    ("2000-01", 0.090 / 12),   # ~9% repo 2000-02
    ("2002-06", 0.075 / 12),   # easing to 7.5%
    ("2004-10", 0.060 / 12),   # 6% trough
    ("2006-06", 0.075 / 12),   # hiking cycle
    ("2008-10", 0.070 / 12),   # GFC easing begins (cut from 8%)
    ("2009-04", 0.050 / 12),   # post-GFC low ~5%
    ("2010-03", 0.050 / 12),
    ("2010-07", 0.065 / 12),   # tightening cycle
    ("2011-10", 0.085 / 12),   # 8.5% peak
    ("2012-04", 0.080 / 12),
    ("2013-05", 0.075 / 12),
    ("2014-01", 0.080 / 12),   # Rajan hike
    ("2015-01", 0.075 / 12),
    ("2016-04", 0.065 / 12),
    ("2017-08", 0.060 / 12),
    ("2019-02", 0.0625 / 12),
    ("2019-06", 0.0575 / 12),
    ("2019-08", 0.054 / 12),
    ("2019-10", 0.0515 / 12),
    ("2020-03", 0.044 / 12),   # COVID emergency cut
    ("2020-05", 0.040 / 12),   # held at 4% through 2021
    ("2022-05", 0.044 / 12),   # hiking cycle begins
    ("2022-06", 0.049 / 12),
    ("2022-08", 0.059 / 12),
    ("2023-02", 0.065 / 12),   # 6.5% – held; overnight fund data takes over
]

# ── Fund-type → category keywords for validation ─────────────────────────────
CATEGORY_KEYWORDS = {
    "Overnight":                    ["overnight"],
    "Liquid":                       ["liquid"],
    "Ultra Short Duration":         ["ultra short"],
    "Low Duration":                 ["low duration"],
    "Money Market":                 ["money market"],
    "Short Duration":               ["short duration"],
    "Medium Duration":              ["medium duration"],
    "Medium to Long Duration":      ["medium to long", "medium & long"],
    "Long Duration":                ["long duration"],
    "Dynamic Bond":                 ["dynamic bond"],
    "Gilt":                         ["gilt"],
    "Gilt with 10 year Constant Duration": ["10 year constant", "10yr constant"],
    "Banking and PSU":              ["banking and psu", "banking & psu"],
    "Corporate Bond":               ["corporate bond"],
    "Credit Risk":                  ["credit risk"],
    "Floater":                      ["floater", "floating rate"],
    "Target Maturity":              ["target maturity", "fixed maturity"],
    "Tax Efficient Income":         ["tax", "arbitrage", "savings"],
    "Aggressive Hybrid":            ["aggressive hybrid"],
    "Conservative Hybrid":          ["conservative hybrid"],
    "Dynamic Asset Allocation":     ["dynamic asset allocation", "balanced advantage",
                                     "dynamic asset alloc"],
    "Multi Asset Allocation":       ["multi asset"],
    "Equity Savings":               ["equity savings"],
    "Retirement Solutions":         ["retirement"],
    "Arbitrage":                    ["arbitrage"],
}

# ── Which benchmark a fund is measured against ────────────────────────────────
# The short names are those of hand-made fund lists; AMFI's own categories read
# "Equity Scheme - Large Cap Fund".
EQUITY_TYPES   = {"equity", "growth", "elss"}
HYBRID_TYPES   = {
    "hybrid", "dynamic asset allocation", "multi asset allocation",
    "aggressive hybrid", "conservative hybrid",
    "retirement solutions", "equity savings", "arbitrage",
}
# "Other Scheme" (index funds, ETFs, funds of funds) says nothing about what is
# held; the fund's name does.
_DEBT_NAME = re.compile(
    r"\b(sdl|g-?sec|gilt|bond|debt|crisil|ibx|aaa|t-?bill|treasury|liquid"
    r"|overnight|money market|income|duration|1d rate|gold|silver)", re.I)
_HYBRID_NAME = re.compile(
    r"hybrid|asset allocat|multi[- ]?asset|balanced|conservative|moderate"
    r"|aggressive|retirement|arbitrage", re.I)


def pays_stt(fund_type: str, fund_name: str = "") -> bool:
    """Arbitrage funds and "income plus arbitrage" funds of funds."""
    t = str(canonical_category(fund_type) or "").strip().lower()
    return (t in STT_HIT_TYPES or t.startswith("hybrid scheme - arbitrage")
            or (t.startswith("other scheme") and "arbitrage" in fund_name.lower()))


def benchmark_kind(fund_type: str, fund_name: str = "") -> str:
    """"equity" (Nifty 50), "hybrid" (65% Nifty, 35% debt index) or "debt".

    Gold and silver funds have no fitting benchmark here and stay on "debt".
    """
    t = str(canonical_category(fund_type) or "").strip().lower()
    if t in EQUITY_TYPES or t.startswith("equity scheme"):
        return "equity"
    if t in HYBRID_TYPES or t.startswith(("hybrid scheme", "solution oriented")):
        return "hybrid"
    if t.startswith("other scheme"):
        text = f"{t} {fund_name}"
        if _DEBT_NAME.search(text) or maturity(fund_name):
            return "debt"
        return "hybrid" if _HYBRID_NAME.search(text) else "equity"
    return "debt"

# ═══════════════════════════════════════════════════════════════════════════════
# LOGGING
# ═══════════════════════════════════════════════════════════════════════════════

log = logging.getLogger(__name__)


def configure_logging(logfile: str = str(LOGS_DIR / "fund_analyser.log")) -> None:
    """Install console + file logging.  Called from main(), never on import.

    This ran at module level until it was found to break any importer.
    `io.TextIOWrapper(sys.stdout.buffer, ...)` takes OWNERSHIP of the buffer
    and closes it when garbage-collected; under pytest, sys.stdout is a
    per-test capture object whose .buffer is a temp file pytest still needs,
    so `import get_funds_data` closed pytest's capture and every subsequent
    test errored with "ValueError: I/O operation on closed file".

    The trigger was building the handlers list, not configuring logging:
    basicConfig() is a no-op once the root logger has handlers, but the
    wrapper is constructed regardless, and constructing it is what seizes the
    buffer.  Importing also reconfigured root logging process-wide and wrote
    fund_analyser.log into whatever the cwd happened to be.  It now defaults
    to data/logs/fund_analyser.log.

    monte_carlo._fetch_debt_index_annual_returns() imports this module to
    reach the embedded debt-index table, so "anyone who imports it" includes
    the Monte Carlo path.

    Apart from the log file's location, the body below is unchanged from the
    original.
    """
    ensure_parent(logfile)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(message)s",
        datefmt="%H:%M:%S",
        handlers=[
            logging.StreamHandler(
                io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
                if hasattr(sys.stdout, "buffer") else sys.stdout
            ),
            logging.FileHandler(logfile, mode="w", encoding="utf-8"),
        ],
        force=True,
    )


# ═══════════════════════════════════════════════════════════════════════════════
# HTTP HELPER
# ═══════════════════════════════════════════════════════════════════════════════

_session = requests.Session()
_session.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/133.0.0.0 Safari/537.36"
    )
})


class _Pacer:
    """One request slot at a time, shared by every worker thread.

    A 429 pushes the next slot back for ALL threads, because the limit is on
    the client and not on the thread that happened to be told.
    """

    def __init__(self, interval):
        self.interval = interval
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self):
        while True:
            with self._lock:
                now = time.monotonic()
                if now >= self._next:
                    self._next = now + self.interval
                    return
                delay = self._next - now
            time.sleep(delay)

    def pause(self, seconds):
        with self._lock:
            self._next = max(self._next, time.monotonic() + seconds)


_mfapi_pacer = _Pacer(MFAPI_INTERVAL)


def _retry_after(response, attempt: int) -> float:
    """Seconds to wait after a 429: the server's figure, else doubling."""
    try:
        wait = float(response.headers.get("Retry-After", ""))
    except ValueError:                       # absent, or the HTTP-date form
        wait = RATE_LIMIT_WAIT * 2 ** (attempt - 1)
    return min(max(wait, 1.0), RATE_LIMIT_MAX_WAIT)


def _get(url: str) -> requests.Response:
    paced = url.startswith(MFAPI_BASE)
    attempt = limited = 0
    while True:
        if paced:
            _mfapi_pacer.wait()
        try:
            r = _session.get(url, timeout=REQUEST_TIMEOUT)
            if paced and r.status_code == 429 and limited < RATE_LIMIT_RETRIES:
                limited += 1
                wait = _retry_after(r, limited)
                log.info("rate limited by mfapi.in; pausing %.0fs", wait)
                _mfapi_pacer.pause(wait)
                continue
            r.raise_for_status()
            return r
        except requests.RequestException as exc:
            attempt += 1
            if attempt >= MAX_RETRIES or limited >= RATE_LIMIT_RETRIES:
                raise
            wait = RETRY_BACKOFF ** attempt
            log.debug('Attempt %d failed for %s: %s — retrying in %.1fs',
                      attempt, url, exc, wait)
            time.sleep(wait)


def _get_json(url: str):
    return _get(url).json()


# ═══════════════════════════════════════════════════════════════════════════════
# AMFI NAVAll.txt PARSER
# ═══════════════════════════════════════════════════════════════════════════════

_amfi_master: Optional[pd.DataFrame] = None   # loaded once


def _normalise(text: str) -> str:
    """Lowercase, remove punctuation/extra spaces for fuzzy matching."""
    text = text.lower()
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _load_amfi_master() -> pd.DataFrame:
    """
    Download and parse AMFI NAVAll.txt into a DataFrame with columns:
      scheme_code, scheme_name, nav, date, amc, category,
      is_direct, is_growth, norm_base  (normalised base name without plan/option)
    """
    global _amfi_master
    if _amfi_master is not None:
        return _amfi_master

    log.info("Downloading AMFI NAVAll.txt master file...")
    try:
        resp = _get(AMFI_NAV_ALL_URL)
        content = resp.text
    except Exception as exc:
        log.error("Failed to download AMFI master file: %s", exc)
        _amfi_master = pd.DataFrame()
        return _amfi_master

    rows = []
    current_category = ""
    current_amc = ""

    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue

        # Category header lines
        if line.startswith("Open Ended") or line.startswith("Close Ended") or line.startswith("Interval"):
            current_category = line
            current_amc = ""
            continue

        # AMC name lines (no semicolons, not a header)
        if ";" not in line and not line.startswith("Scheme Code"):
            current_amc = line
            continue

        # Data lines
        parts = split_nav_line(line)
        if parts is None:
            continue
        code = int(parts[0])

        scheme_name = parts[3]
        name_lower  = scheme_name.lower()

        is_direct = ("direct" in name_lower)
        is_growth = (
            "growth" in name_lower
            and "idcw" not in name_lower
            and "dividend" not in name_lower
            and "bonus" not in name_lower
            and "payout" not in name_lower
            and "reinvest" not in name_lower
        )

        # Strip plan/option suffixes to get base fund name
        base = re.sub(
            r"\s*[-–]\s*(direct|regular|retail|monthly|daily|weekly|quarterly|"
            r"annual|growth|idcw|dividend|bonus|payout|reinvest|plan|option|"
            r"series|sr|tranche|yr|year|fortnightly|half.?yearly|standard|"
            r"instant\s*access|deposit|sweep).*$",
            "", name_lower, flags=re.IGNORECASE
        ).strip()

        rows.append({
            "scheme_code": code,
            "scheme_name": scheme_name,
            "amc":         current_amc,
            "category":    current_category,
            "is_direct":   is_direct,
            "is_growth":   is_growth,
            "norm_base":   _normalise(base),
        })

    _amfi_master = pd.DataFrame(rows)
    log.info("AMFI master loaded: %d scheme rows, %d unique codes",
             len(_amfi_master), _amfi_master["scheme_code"].nunique())
    return _amfi_master


# ── Plan-priority picker ──────────────────────────────────────────────────────

def _pick_best_scheme(candidates: pd.DataFrame) -> Optional[pd.Series]:
    """
    From a set of matching rows, pick in priority:
      Direct-Growth > Direct-only > Regular-Growth > Regular-only
    """
    if candidates.empty:
        return None

    for is_direct, is_growth in [(True, True), (True, False), (False, True), (False, False)]:
        sub = candidates[
            (candidates["is_direct"] == is_direct) &
            (candidates["is_growth"] == is_growth)
        ]
        if not sub.empty:
            return sub.iloc[0]

    return candidates.iloc[0]


# ═══════════════════════════════════════════════════════════════════════════════
# CODE RESOLUTION  (replaces old _search_amfi_code)
# ═══════════════════════════════════════════════════════════════════════════════

def _resolve_amfi_code(fund_name: str, fund_type: str) -> tuple[Optional[str], str, str]:
    """
    Resolve fund_name to an AMFI scheme code using the NAVAll.txt master.

    Returns
    -------
    (amfi_code, matched_scheme_name, match_quality)
    match_quality: "exact" | "fuzzy" | "none"
    """
    master = _load_amfi_master()
    if master.empty:
        return None, "", "none"

    norm_query = _normalise(fund_name)

    # ── Stage 1: exact normalised base-name match ─────────────────────────────
    exact = master[master["norm_base"] == norm_query]
    if not exact.empty:
        row = _pick_best_scheme(exact)
        if row is not None:
            return str(row["scheme_code"]), row["scheme_name"], "exact"

    # ── Stage 2: query words subset match (all words present in base name) ────
    stop = {"fund", "the", "a", "an", "of", "and", "india", "indian",
            "plan", "direct", "regular", "growth", "option"}
    q_words = [w for w in norm_query.split() if w not in stop and len(w) > 2]

    if q_words:
        # All query words must appear in base name
        mask = master["norm_base"].apply(
            lambda b: all(w in b for w in q_words)
        )
        subset = master[mask]
        if not subset.empty:
            row = _pick_best_scheme(subset)
            if row is not None:
                return str(row["scheme_code"]), row["scheme_name"], "fuzzy"

    # ── Stage 3: partial match – most words overlap ───────────────────────────
    if q_words:
        def word_overlap(base):
            base_words = set(base.split())
            return sum(1 for w in q_words if w in base_words)

        master_scored = master.copy()
        master_scored["_score"] = master_scored["norm_base"].apply(word_overlap)
        best_score = master_scored["_score"].max()
        if best_score >= max(2, len(q_words) - 2):
            top = master_scored[master_scored["_score"] == best_score]
            row = _pick_best_scheme(top)
            if row is not None:
                return str(row["scheme_code"]), row["scheme_name"], "partial"

    return None, "", "none"


# ═══════════════════════════════════════════════════════════════════════════════
# MAP BUILDER  (standalone utility)
# ═══════════════════════════════════════════════════════════════════════════════

def build_amfi_map(input_csv: str, output_csv: str = AMFI_MAP_FILE):
    """
    Build amfi_map.csv with (Fund Name, AMFI Code, Scheme Name, Match Quality).
    Review and fix this before running main analysis.
    """
    raw = pd.read_csv(input_csv)
    rows = []
    for _, r in raw.iterrows():
        fund_name = str(r["Fund Name"]).strip()
        fund_type = str(r.get("Fund Type", "")).strip()
        code, matched_name, quality = _resolve_amfi_code(fund_name, fund_type)
        rows.append({
            "Fund Name":    fund_name,
            "Fund Type":    fund_type,
            "AMFI Code":    code or "",
            "Matched Scheme Name": matched_name,
            "Match Quality": quality,
        })
        log.info("[%s] %s -> %s (%s)", quality.upper(), fund_name, code, matched_name)

    df = pd.DataFrame(rows)
    df.to_csv(output_csv, index=False)
    log.info("AMFI map saved: %s", output_csv)

    # Summary
    counts = df["Match Quality"].value_counts()
    log.info("Match summary: %s", dict(counts))
    log.info("REVIEW the map CSV, correct wrong codes, then re-run without --build-map-only")
    return df


# ═══════════════════════════════════════════════════════════════════════════════
# NAV FETCHING
# ═══════════════════════════════════════════════════════════════════════════════

DEBT_JUMP = 0.015           # a one-day move this big is an event, not accrual
DEBT_MOVE_FLAG = 0.10
OTHER_MOVE_FLAG = 0.20     # equity funds did fall 13% on 23 March 2020
NAV_STALE_DAYS = 7
MAX_NAV_GAP_DAYS = 10       # a move across a longer hole is not a one-day move
TRAILING_YEARS = (1, 3, 5, 7, 10)


def _moves(df: pd.DataFrame) -> pd.DataFrame:
    """NAV ratio between consecutive published NAVs, long holes left out."""
    m = pd.DataFrame({"date": df["date"], "ratio": df["nav"] / df["nav"].shift()})
    near = df["date"].diff() <= pd.Timedelta(days=MAX_NAV_GAP_DAYS)
    return m[near]


def trailing_returns(df: pd.DataFrame, debt: bool) -> dict:
    """Trailing CAGRs over FULL years, from the daily NAVs.

    They used to run between month ends. The newest "month end" is simply the
    latest NAV, so a run on the 21st measured the year from 31 December to
    21 December, and one on the 2nd measured eleven months.

    THE _No_Jumps COLUMNS leave out every one-day move of DEBT_JUMP or more,
    up or down. A debt fund that recovers a written-off bond gains years of
    return in a day, and its CAGR then says nothing about what it earns. They
    are blank for other funds, whose NAVs move that much with the market.
    """
    end, last = df["date"].iloc[-1], df["nav"].iloc[-1]
    moves = _moves(df)
    jumps = moves[(moves["ratio"] - 1).abs() >= DEBT_JUMP]
    out = {}
    for years in TRAILING_YEARS:
        start = end - pd.DateOffset(years=years)
        before = df[df["date"] <= start]
        cagr = clean = np.nan
        if not before.empty:
            growth = last / before["nav"].iloc[-1]
            cagr = growth ** (1 / years) - 1
            if debt:
                since = jumps["date"] > before["date"].iloc[-1]
                clean = (growth / jumps.loc[since, "ratio"].prod()
                         ) ** (1 / years) - 1
        out[f"{years}Y_CAGR"] = round(float(cagr), 4)
        out[f"{years}Y_CAGR_No_Jumps"] = round(float(clean), 4)
    return out


def nav_flags(df: pd.DataFrame, debt: bool) -> str:
    """Large one-day moves, and any unit change that was corrected."""
    moves = _moves(df)
    limit = DEBT_MOVE_FLAG if debt else OTHER_MOVE_FLAG
    big = moves[(moves["ratio"] - 1).abs() >= limit]
    notes = [f"{d.date()} {'fell' if r < 1 else 'rose'} {abs(r - 1) * 100:.1f}%"
             for d, r in zip(big["date"], big["ratio"])]
    return "; ".join(notes + df.attrs.get("unit_changes", []))


class NavMissing(requests.RequestException):
    """No NAVs in the database for this fund. Counted with the network
    failures, so a run on a half-loaded database is refused instead of
    replacing the metrics file."""


# main() sets this. Without it every NAV comes from mfapi.in.
_nav_db: Optional[NavReader] = None

# main() sets this to the date the NAVs should reach. A fund whose last NAV is
# well short of it has closed, or has the wrong AMFI code; either way its
# "1Y return" would describe some other year.
_navs_reach: Optional[pd.Timestamp] = None
DEAD_AFTER_DAYS = 30


def _refuse_dead(daily: pd.DataFrame, amfi_code) -> None:
    last = daily["date"].iloc[-1]
    if _navs_reach is not None and (_navs_reach - last).days > DEAD_AFTER_DAYS:
        raise ValueError(f"last NAV is {last.date()}: closed, or the wrong "
                         f"AMFI code ({amfi_code})")


def _scheme_json(amfi_code) -> dict:
    """One scheme's NAVs as published: from the database, else mfapi.in."""
    if _nav_db is None:
        return _get_json(f"{MFAPI_BASE}/{amfi_code}")
    rows = _nav_db.raw(amfi_code)
    if not rows:
        raise NavMissing(f"no NAVs in the database for {amfi_code}")
    return {"data": [{"date": d.strftime("%d-%m-%Y"), "nav": float(n)}
                     for d, n in rows]}


def _open_nav_db(source: str, dsn: str) -> Optional[NavReader]:
    """The database reader, or None to download.

    "auto" downloads when there is no usable database, and says so: the app
    also runs on machines without PostgreSQL. "db" stops instead.
    """
    if source == "download":
        return None
    try:
        reader = NavReader(dsn)
        upto = reader.loaded_to()
        problem = (None if upto else
                   "its NAVs are missing or half loaded; run "
                   "scripts/nav_update.py")
    except Exception as exc:
        problem = str(exc).strip()
    if problem:
        if source == "db":
            log.error("Cannot read NAVs from the database: %s", problem)
            sys.exit(1)
        log.warning("Not using the NAV database: %s. Downloading instead.",
                    problem)
        return None
    age = (pd.Timestamp.today().normalize() - pd.Timestamp(upto)).days
    log.info("NAVs from the database, loaded up to %s", upto)
    if age > NAV_STALE_DAYS:
        log.warning("The NAV database is %d days old; run "
                    "scripts/nav_update.py", age)
    return reader


def _nav_history_frame(amfi_code: str, debt: bool = False) -> pd.DataFrame:
    """Download NAV history and return the corrected DAILY frame.

    For a debt fund (debt=True) a one-day move past the split thresholds is
    corrected only when it is a round change of face value. A bond write-off
    can take more than 60% off a debt fund, and rescaling the history would
    erase that loss; it stays in the series and nav_flags reports it.

    Extracted from fetch_nav so fetch_nav and fetch_nav_daily can share it.
    That logic is subtle, it carries a hand-maintained table of scheme codes,
    and a second copy would drift the moment either was edited.
    """
    if _nav_db is not None:
        stored, changes = _nav_db.adjusted(amfi_code)
        if stored:
            df = pd.DataFrame(stored, columns=["date", "nav"])
            df["date"] = pd.to_datetime(df["date"])
            df["nav"] = df["nav"].astype(float)
            return _with_changes(df, changes)
        # Not sorted into direct, regular or IDCW: corrected from raw, below.

    data    = _scheme_json(amfi_code)
    records = data.get("data", [])
    if not records:
        raise ValueError(f"No NAV data for AMFI code {amfi_code}")

    df = pd.DataFrame(records)
    df["date"] = pd.to_datetime(df["date"], dayfirst=True)
    df["nav"]  = pd.to_numeric(df["nav"], errors="coerce")
    df = df.dropna(subset=["nav"]).sort_values("date")

    df, changes = nav_adjust.adjust(df[["date", "nav"]], amfi_code, debt)
    if df.empty:
        raise ValueError(f"NAV series empty after cleaning for code {amfi_code}")
    return _with_changes(df, changes)


def _with_changes(df, changes):
    df.attrs["unit_changes"] = [
        f"{pd.Timestamp(c).date()} unit change x{m:g}" for c, m in changes]
    return df


def fetch_nav(amfi_code: str) -> pd.DataFrame:
    """Download NAV history; return monthly EOM DataFrame with [nav, ret]."""
    return _month_ends(_nav_history_frame(amfi_code))


def _month_ends(df: pd.DataFrame) -> pd.DataFrame:
    eom = df.set_index("date")["nav"].resample("ME").last().dropna()
    ret = eom.pct_change().dropna()
    # The first month has a NAV and no return. It stays: it is where the first
    # return starts from, and Max_DD and Calmar need it.
    return pd.DataFrame({"nav": eom, "ret": ret})


def fetch_nav_daily(amfi_code: str) -> pd.DataFrame:
    """Download NAV history; return the DAILY series as [date, nav].

    NEW, and additive: nothing that existed calls it. Same corrections as
    fetch_nav, because both go through _nav_history_frame -- the only
    difference is that this one does not resample to month end.
    """
    return _nav_history_frame(amfi_code)[["date", "nav"]].reset_index(drop=True)


# ═══════════════════════════════════════════════════════════════════════════════
# DYNAMIC RISK-FREE RATE  (overnight fund NAV-based)
# ═══════════════════════════════════════════════════════════════════════════════

_rf_cache: Optional[pd.Series] = None


def _build_rbi_fallback(end: pd.Timestamp) -> pd.Series:
    """
    Construct a monthly Rf series from 2000-01 up to (but not including) `end`,
    using the stepped RBI repo-rate table.
    """
    idx  = pd.date_range("2000-01-31", end, freq="ME")
    steps = sorted(
        [(pd.Period(m, "M"), r) for m, r in RBI_REPO_FALLBACK],
        key=lambda x: x[0],
    )
    vals = []
    for dt in idx:
        p    = dt.to_period("M")
        rate = steps[0][1]
        for sp, sr in steps:
            if p >= sp:
                rate = sr
        vals.append(rate)
    return pd.Series(vals, index=idx)


def get_rf_monthly() -> pd.Series:
    """
    Return a complete monthly Rf series from 2000-01 to today.

    Method:
      1. Download NAV history for every overnight fund in OVERNIGHT_CODES.
      2. Convert to EOM monthly returns; take the cross-sectional median each
         month → overnight_rf(t).  This gives mid-2018 onward. A median, so
         that one bad series cannot move the rate.
      3. Stitch with RBI repo-rate fallback for months before overnight data.
    """
    global _rf_cache
    if _rf_cache is not None:
        return _rf_cache

    log.info("Building dynamic Rf from %d overnight funds ...", len(OVERNIGHT_CODES))

    series_list = []
    for fname, code in OVERNIGHT_CODES.items():
        try:
            # Corrected NAVs: ICICI's units were consolidated 10:1 in 2022.
            df  = _nav_history_frame(str(code), debt=True)
            df  = df[df["date"] >= OVERNIGHT_MIN_START]
            ret = _month_ends(df)["ret"].dropna()
            if ret.empty:
                log.warning("Rf: skipping %s (code %d) – no valid returns after cleaning", fname, code)
                continue
            if ret.max() > OVERNIGHT_MAX_MONTH or ret.min() < OVERNIGHT_MIN_MONTH:
                log.warning("Rf: REJECTED %s (code %d) – monthly returns from "
                            "%.2f%% to %.2f%% are not an overnight fund's. "
                            "Wrong code?", fname, code, ret.min() * 100,
                            ret.max() * 100)
                continue
            series_list.append(ret.rename(fname))
            log.debug("Rf: loaded %-45s  (%d months from %s)",
                      fname, len(ret), ret.index.min().strftime("%Y-%m"))
        except Exception as exc:
            log.warning("Rf: could not load %s (code %d): %s", fname, code, exc)

    if series_list:
        overnight_rf  = pd.concat(series_list, axis=1, sort=True).median(axis=1).sort_index()
        # Sanitize: cross-sectional median can still produce inf if any fund had an inf month
        overnight_rf  = overnight_rf.replace([np.inf, -np.inf], np.nan).dropna()
        cutover       = overnight_rf.index.min()
        log.info("Overnight Rf: %d months, %s → %s",
                 len(overnight_rf),
                 cutover.strftime("%Y-%m"),
                 overnight_rf.index.max().strftime("%Y-%m"))
    else:
        log.warning("No overnight fund data – Rf will use RBI fallback only")
        overnight_rf  = pd.Series(dtype=float)
        cutover       = pd.Timestamp.today()

    # Fallback covers everything before first overnight month
    fallback_end = cutover - pd.offsets.MonthEnd(1)
    if fallback_end >= pd.Timestamp("2000-01-31"):
        fallback = _build_rbi_fallback(fallback_end)
    else:
        fallback = pd.Series(dtype=float)

    # Exclude empty entries before concatenating. pandas is deprecating the
    # behaviour where empties are ignored when working out the result dtype,
    # and either side is legitimately empty here -- no overnight fund data,
    # or a cutover earlier than 2000. Concatenating only the non-empty parts
    # is what the deprecation notice asks for and is exactly equivalent:
    # pd.concat of two empty float Series and pd.Series(dtype=float) are the
    # same object for every use below.
    _parts    = [s for s in (fallback, overnight_rf) if not s.empty]
    rf_full   = (pd.concat(_parts) if _parts
                 else pd.Series(dtype=float)).sort_index()
    rf_full   = rf_full[~rf_full.index.duplicated(keep="last")]
    # Final safety: ensure no inf values remain (would corrupt all downstream Sharpe/Sortino)
    n_bad = np.isinf(rf_full).sum()
    if n_bad:
        log.warning("Rf: dropping %d inf values from rf_full before caching", n_bad)
        rf_full = rf_full.replace([np.inf, -np.inf], np.nan).dropna()
    _rf_cache = rf_full
    log.info("Full Rf series: %d months (%s → %s)",
             len(rf_full),
             rf_full.index.min().strftime("%Y-%m"),
             rf_full.index.max().strftime("%Y-%m"))
    return _rf_cache


# ═══════════════════════════════════════════════════════════════════════════════
# EQUITY / DEBT BENCHMARKS  (for Alpha, Beta, Treynor)
# ═══════════════════════════════════════════════════════════════════════════════

_nifty_cache:   Optional[pd.Series] = None
_debt_bm_cache: Optional[pd.Series] = None


def get_nifty_monthly(start_date: pd.Timestamp) -> pd.Series:
    global _nifty_cache
    if not HAS_YF:
        return pd.Series(dtype=float)
    if _nifty_cache is None:
        try:
            raw = yf.download(NIFTY_TICKER, start="2000-01-01",
                              interval="1mo", auto_adjust=True, progress=False)
            close = raw["Close"].squeeze()
            _nifty_cache = close.pct_change().dropna()
            _nifty_cache.index = _nifty_cache.index.to_period("M").to_timestamp("M")
        except Exception as exc:
            log.warning("Nifty download failed: %s", exc)
            _nifty_cache = pd.Series(dtype=float)
    return _nifty_cache.loc[_nifty_cache.index >= start_date]


# ── Nifty Composite Debt Index – weekly data from investing.com ───────────────
# Source: Nifty Composite Debt Total Return Index (investing.com), weekly
# Sunday closing prices, DD-MM-YYYY format.
# Coverage: 10-Apr-2016 → 15-Feb-2026 (515 weekly rows, resample to 119 month-ends).
# For months before Apr-2016 the script falls back to the synthetic 5Y bond index.
#
# TO UPDATE: download fresh data from investing.com → paste the Date + Price
# columns as tab-separated lines into the triple-quoted block below.
# Keep the header line ("Date\tPrice") – the parser skips non-numeric rows.
# Nifty Composite Debt Index – weekly data from investing.com
# Format: (DD-MM-YYYY, price)  |  515 weekly Sundays, Apr-2016 → Feb-2026
# Parser: _parse_nifty_debt_embedded() → month-end → pct_change
# TO UPDATE: append new tuples before running.
_NIFTY_DEBT_DATA = [
    ("15-02-2026", 3056.65),
    ("08-02-2026", 3054.99),
    ("01-02-2026", 3040.73),
    ("25-01-2026", 3048.86),
    ("18-01-2026", 3046.94),
    ("11-01-2026", 3039.79),
    ("04-01-2026", 3046.56),
    ("28-12-2025", 3053.09),
    ("21-12-2025", 3050.97),
    ("14-12-2025", 3042.73),
    ("07-12-2025", 3035.64),
    ("30-11-2025", 3053.84),
    ("23-11-2025", 3043.92),
    ("16-11-2025", 3039.90),
    ("09-11-2025", 3039.81),
    ("02-11-2025", 3041.63),
    ("26-10-2025", 3035.63),
    ("19-10-2025", 3039.37),
    ("12-10-2025", 3045.40),
    ("05-10-2025", 3039.97),
    ("28-09-2025", 3034.56),
    ("21-09-2025", 3021.01),
    ("14-09-2025", 3024.00),
    ("07-09-2025", 3016.61),
    ("31-08-2025", 3009.51),
    ("24-08-2025", 2985.62),
    ("17-08-2025", 2993.46),
    ("10-08-2025", 3015.65),
    ("03-08-2025", 3022.83),
    ("27-07-2025", 3029.00),
    ("20-07-2025", 3030.84),
    ("13-07-2025", 3036.65),
    ("06-07-2025", 3029.05),
    ("29-06-2025", 3026.03),
    ("22-06-2025", 3011.88),
    ("15-06-2025", 3012.78),
    ("08-06-2025", 3011.93),
    ("01-06-2025", 3036.60),
    ("25-05-2025", 3036.31),
    ("18-05-2025", 3041.03),
    ("11-05-2025", 3036.15),
    ("04-05-2025", 3007.46),
    ("27-04-2025", 3014.88),
    ("20-04-2025", 3007.04),
    ("13-04-2025", 2996.36),
    ("06-04-2025", 2981.12),
    ("30-03-2025", 2971.19),
    ("23-03-2025", 2945.23),
    ("16-03-2025", 2929.31),
    ("09-03-2025", 2909.72),
    ("02-03-2025", 2902.82),
    ("23-02-2025", 2890.39),
    ("16-02-2025", 2891.50),
    ("09-02-2025", 2889.61),
    ("02-02-2025", 2887.75),
    ("26-01-2025", 2887.20),
    ("19-01-2025", 2882.05),
    ("12-01-2025", 2866.94),
    ("05-01-2025", 2864.66),
    ("29-12-2024", 2859.84),
    ("22-12-2024", 2853.98),
    ("15-12-2024", 2852.10),
    ("08-12-2024", 2859.47),
    ("01-12-2024", 2851.68),
    ("24-11-2024", 2848.40),
    ("17-11-2024", 2827.13),
    ("10-11-2024", 2824.90),
    ("03-11-2024", 2833.08),
    ("27-10-2024", 2827.26),
    ("20-10-2024", 2823.80),
    ("13-10-2024", 2826.65),
    ("06-10-2024", 2825.66),
    ("29-09-2024", 2816.38),
    ("22-09-2024", 2825.76),
    ("15-09-2024", 2818.48),
    ("08-09-2024", 2810.16),
    ("01-09-2024", 2793.78),
    ("25-08-2024", 2787.84),
    ("18-08-2024", 2786.09),
    ("11-08-2024", 2777.38),
    ("04-08-2024", 2771.15),
    ("28-07-2024", 2763.07),
    ("21-07-2024", 2758.59),
    ("14-07-2024", 2749.20),
    ("07-07-2024", 2739.87),
    ("30-06-2024", 2734.96),
    ("23-06-2024", 2729.88),
    ("16-06-2024", 2732.12),
    ("09-06-2024", 2722.69),
    ("02-06-2024", 2712.15),
    ("26-05-2024", 2708.87),
    ("19-05-2024", 2707.47),
    ("12-05-2024", 2694.54),
    ("05-05-2024", 2684.70),
    ("28-04-2024", 2673.82),
    ("21-04-2024", 2661.74),
    ("14-04-2024", 2655.50),
    ("07-04-2024", 2658.69),
    ("31-03-2024", 2669.30),
    ("24-03-2024", 2677.92),
    ("17-03-2024", 2669.29),
    ("10-03-2024", 2667.69),
    ("03-03-2024", 2669.07),
    ("25-02-2024", 2659.14),
    ("18-02-2024", 2655.33),
    ("11-02-2024", 2650.52),
    ("04-02-2024", 2643.56),
    ("28-01-2024", 2644.05),
    ("21-01-2024", 2619.55),
    ("14-01-2024", 2613.84),
    ("07-01-2024", 2610.04),
    ("31-12-2023", 2597.05),
    ("24-12-2023", 2600.81),
    ("17-12-2023", 2596.66),
    ("10-12-2023", 2596.94),
    ("03-12-2023", 2576.52),
    ("26-11-2023", 2566.24),
    ("19-11-2023", 2565.68),
    ("12-11-2023", 2573.09),
    ("05-11-2023", 2555.18),
    ("29-10-2023", 2549.10),
    ("22-10-2023", 2540.92),
    ("15-10-2023", 2533.80),
    ("08-10-2023", 2537.18),
    ("01-10-2023", 2530.47),
    ("24-09-2023", 2548.25),
    ("17-09-2023", 2556.90),
    ("10-09-2023", 2553.01),
    ("03-09-2023", 2546.44),
    ("27-08-2023", 2545.00),
    ("20-08-2023", 2537.94),
    ("13-08-2023", 2529.32),
    ("06-08-2023", 2530.82),
    ("30-07-2023", 2525.24),
    ("23-07-2023", 2530.55),
    ("16-07-2023", 2533.63),
    ("09-07-2023", 2532.78),
    ("02-07-2023", 2517.41),
    ("25-06-2023", 2520.45),
    ("18-06-2023", 2523.79),
    ("11-06-2023", 2526.04),
    ("04-06-2023", 2526.24),
    ("28-05-2023", 2531.06),
    ("21-05-2023", 2527.38),
    ("14-05-2023", 2528.38),
    ("07-05-2023", 2515.46),
    ("30-04-2023", 2515.40),
    ("23-04-2023", 2496.71),
    ("16-04-2023", 2487.69),
    ("09-04-2023", 2476.69),
    ("02-04-2023", 2475.34),
    ("26-03-2023", 2458.62),
    ("19-03-2023", 2456.06),
    ("12-03-2023", 2444.66),
    ("05-03-2023", 2430.53),
    ("26-02-2023", 2429.76),
    ("19-02-2023", 2426.62),
    ("12-02-2023", 2425.99),
    ("05-02-2023", 2425.88),
    ("29-01-2023", 2436.61),
    ("22-01-2023", 2420.37),
    ("15-01-2023", 2424.06),
    ("08-01-2023", 2425.77),
    ("01-01-2023", 2408.25),
    ("25-12-2022", 2409.66),
    ("18-12-2022", 2409.73),
    ("11-12-2022", 2411.98),
    ("04-12-2022", 2403.83),
    ("27-11-2022", 2412.88),
    ("20-11-2022", 2398.30),
    ("13-11-2022", 2392.69),
    ("06-11-2022", 2388.22),
    ("30-10-2022", 2360.24),
    ("23-10-2022", 2368.18),
    ("16-10-2022", 2351.05),
    ("09-10-2022", 2351.08),
    ("02-10-2022", 2351.11),
    ("25-09-2022", 2361.41),
    ("18-09-2022", 2353.39),
    ("11-09-2022", 2374.50),
    ("04-09-2022", 2385.46),
    ("28-08-2022", 2369.88),
    ("21-08-2022", 2369.23),
    ("14-08-2022", 2358.92),
    ("07-08-2022", 2351.10),
    ("31-07-2022", 2345.99),
    ("24-07-2022", 2337.99),
    ("17-07-2022", 2322.96),
    ("10-07-2022", 2320.97),
    ("03-07-2022", 2317.40),
    ("26-06-2022", 2310.49),
    ("19-06-2022", 2304.19),
    ("12-06-2022", 2284.52),
    ("05-06-2022", 2285.15),
    ("29-05-2022", 2288.53),
    ("22-05-2022", 2301.33),
    ("15-05-2022", 2297.39),
    ("08-05-2022", 2301.65),
    ("01-05-2022", 2276.42),
    ("24-04-2022", 2326.20),
    ("17-04-2022", 2320.88),
    ("10-04-2022", 2308.04),
    ("03-04-2022", 2331.44),
    ("27-03-2022", 2360.70),
    ("20-03-2022", 2357.73),
    ("13-03-2022", 2357.53),
    ("06-03-2022", 2344.18),
    ("27-02-2022", 2347.71),
    ("20-02-2022", 2357.26),
    ("13-02-2022", 2363.76),
    ("06-02-2022", 2357.32),
    ("30-01-2022", 2314.21),
    ("23-01-2022", 2333.30),
    ("16-01-2022", 2345.24),
    ("09-01-2022", 2348.47),
    ("02-01-2022", 2354.26),
    ("26-12-2021", 2364.47),
    ("19-12-2021", 2361.17),
    ("12-12-2021", 2372.65),
    ("05-12-2021", 2376.00),
    ("28-11-2021", 2372.88),
    ("21-11-2021", 2373.62),
    ("14-11-2021", 2368.27),
    ("07-11-2021", 2360.55),
    ("31-10-2021", 2353.73),
    ("24-10-2021", 2349.54),
    ("17-10-2021", 2344.85),
    ("10-10-2021", 2346.35),
    ("03-10-2021", 2345.63),
    ("26-09-2021", 2352.46),
    ("19-09-2021", 2356.31),
    ("12-09-2021", 2357.19),
    ("05-09-2021", 2350.19),
    ("29-08-2021", 2350.16),
    ("22-08-2021", 2332.62),
    ("15-08-2021", 2327.55),
    ("08-08-2021", 2319.51),
    ("01-08-2021", 2312.30),
    ("25-07-2021", 2313.58),
    ("18-07-2021", 2315.82),
    ("11-07-2021", 2311.48),
    ("04-07-2021", 2309.08),
    ("27-06-2021", 2311.53),
    ("20-06-2021", 2311.53),
    ("13-06-2021", 2314.98),
    ("06-06-2021", 2324.05),
    ("30-05-2021", 2312.00),
    ("23-05-2021", 2316.97),
    ("16-05-2021", 2316.51),
    ("09-05-2021", 2306.32),
    ("02-05-2021", 2306.02),
    ("25-04-2021", 2298.59),
    ("18-04-2021", 2290.56),
    ("11-04-2021", 2281.31),
    ("04-04-2021", 2291.45),
    ("28-03-2021", 2275.00),
    ("21-03-2021", 2274.14),
    ("14-03-2021", 2258.79),
    ("07-03-2021", 2246.87),
    ("28-02-2021", 2251.06),
    ("21-02-2021", 2250.64),
    ("14-02-2021", 2266.06),
    ("07-02-2021", 2278.98),
    ("31-01-2021", 2267.51),
    ("24-01-2021", 2297.17),
    ("17-01-2021", 2294.59),
    ("10-01-2021", 2292.26),
    ("03-01-2021", 2306.24),
    ("27-12-2020", 2303.06),
    ("20-12-2020", 2290.69),
    ("13-12-2020", 2291.65),
    ("06-12-2020", 2288.94),
    ("29-11-2020", 2293.71),
    ("22-11-2020", 2288.28),
    ("15-11-2020", 2288.24),
    ("08-11-2020", 2282.72),
    ("01-11-2020", 2281.07),
    ("25-10-2020", 2277.41),
    ("18-10-2020", 2277.94),
    ("11-10-2020", 2262.94),
    ("04-10-2020", 2262.02),
    ("27-09-2020", 2244.96),
    ("20-09-2020", 2236.20),
    ("13-09-2020", 2234.90),
    ("06-09-2020", 2231.02),
    ("30-08-2020", 2246.00),
    ("23-08-2020", 2212.93),
    ("16-08-2020", 2220.02),
    ("09-08-2020", 2238.37),
    ("02-08-2020", 2242.49),
    ("26-07-2020", 2248.52),
    ("19-07-2020", 2252.27),
    ("12-07-2020", 2251.41),
    ("05-07-2020", 2252.41),
    ("28-06-2020", 2233.55),
    ("21-06-2020", 2222.17),
    ("14-06-2020", 2222.23),
    ("07-06-2020", 2217.52),
    ("31-05-2020", 2212.24),
    ("24-05-2020", 2212.01),
    ("17-05-2020", 2213.76),
    ("10-05-2020", 2195.15),
    ("03-05-2020", 2208.68),
    ("26-04-2020", 2181.04),
    ("19-04-2020", 2173.54),
    ("12-04-2020", 2131.22),
    ("05-04-2020", 2113.34),
    ("29-03-2020", 2129.44),
    ("22-03-2020", 2139.04),
    ("15-03-2020", 2115.07),
    ("08-03-2020", 2120.46),
    ("01-03-2020", 2140.56),
    ("23-02-2020", 2116.26),
    ("16-02-2020", 2110.85),
    ("09-02-2020", 2108.26),
    ("02-02-2020", 2100.57),
    ("26-01-2020", 2069.21),
    ("19-01-2020", 2067.64),
    ("12-01-2020", 2059.88),
    ("05-01-2020", 2057.16),
    ("29-12-2019", 2067.00),
    ("22-12-2019", 2059.99),
    ("15-12-2019", 2053.92),
    ("08-12-2019", 2025.61),
    ("01-12-2019", 2036.82),
    ("24-11-2019", 2060.65),
    ("17-11-2019", 2056.11),
    ("10-11-2019", 2049.51),
    ("03-11-2019", 2041.56),
    ("27-10-2019", 2050.31),
    ("20-10-2019", 2042.06),
    ("13-10-2019", 2037.63),
    ("06-10-2019", 2033.79),
    ("29-09-2019", 2042.60),
    ("22-09-2019", 2024.73),
    ("15-09-2019", 2016.19),
    ("08-09-2019", 2035.27),
    ("01-09-2019", 2038.61),
    ("25-08-2019", 2034.35),
    ("18-08-2019", 2032.68),
    ("11-08-2019", 2028.14),
    ("04-08-2019", 2031.48),
    ("28-07-2019", 2040.07),
    ("21-07-2019", 2018.12),
    ("14-07-2019", 2039.78),
    ("07-07-2019", 2027.77),
    ("30-06-2019", 2003.15),
    ("23-06-2019", 1975.46),
    ("16-06-2019", 1975.60),
    ("09-06-2019", 1965.08),
    ("02-06-2019", 1955.76),
    ("26-05-2019", 1945.83),
    ("19-05-2019", 1923.63),
    ("12-05-2019", 1908.14),
    ("05-05-2019", 1899.56),
    ("28-04-2019", 1894.82),
    ("21-04-2019", 1888.27),
    ("14-04-2019", 1884.31),
    ("07-04-2019", 1882.87),
    ("31-03-2019", 1890.41),
    ("24-03-2019", 1892.74),
    ("17-03-2019", 1885.81),
    ("10-03-2019", 1878.67),
    ("03-03-2019", 1872.99),
    ("24-02-2019", 1868.80),
    ("17-02-2019", 1865.02),
    ("10-02-2019", 1864.27),
    ("03-02-2019", 1866.78),
    ("27-01-2019", 1852.69),
    ("20-01-2019", 1855.50),
    ("13-01-2019", 1850.71),
    ("06-01-2019", 1858.18),
    ("30-12-2018", 1854.02),
    ("23-12-2018", 1866.44),
    ("16-12-2018", 1863.85),
    ("09-12-2018", 1848.31),
    ("02-12-2018", 1843.38),
    ("25-11-2018", 1827.09),
    ("18-11-2018", 1814.34),
    ("11-11-2018", 1808.61),
    ("04-11-2018", 1806.96),
    ("28-10-2018", 1803.89),
    ("21-10-2018", 1789.86),
    ("14-10-2018", 1782.21),
    ("07-10-2018", 1773.91),
    ("30-09-2018", 1760.73),
    ("23-09-2018", 1760.54),
    ("16-09-2018", 1754.25),
    ("09-09-2018", 1746.03),
    ("02-09-2018", 1751.75),
    ("26-08-2018", 1745.44),
    ("19-08-2018", 1753.30),
    ("12-08-2018", 1758.26),
    ("05-08-2018", 1768.09),
    ("29-07-2018", 1764.40),
    ("22-07-2018", 1755.80),
    ("15-07-2018", 1752.33),
    ("08-07-2018", 1750.11),
    ("01-07-2018", 1739.18),
    ("24-06-2018", 1735.29),
    ("17-06-2018", 1741.31),
    ("10-06-2018", 1729.85),
    ("03-06-2018", 1724.47),
    ("27-05-2018", 1731.44),
    ("20-05-2018", 1730.99),
    ("13-05-2018", 1730.47),
    ("06-05-2018", 1732.67),
    ("29-04-2018", 1730.38),
    ("22-04-2018", 1725.86),
    ("15-04-2018", 1732.73),
    ("08-04-2018", 1748.38),
    ("01-04-2018", 1775.73),
    ("25-03-2018", 1753.39),
    ("18-03-2018", 1734.40),
    ("11-03-2018", 1727.06),
    ("04-03-2018", 1718.50),
    ("25-02-2018", 1709.20),
    ("18-02-2018", 1711.91),
    ("11-02-2018", 1719.56),
    ("04-02-2018", 1723.88),
    ("28-01-2018", 1712.42),
    ("21-01-2018", 1737.49),
    ("14-01-2018", 1734.77),
    ("07-01-2018", 1736.85),
    ("31-12-2017", 1751.03),
    ("24-12-2017", 1746.30),
    ("17-12-2017", 1749.46),
    ("10-12-2017", 1757.25),
    ("03-12-2017", 1760.42),
    ("26-11-2017", 1761.43),
    ("19-11-2017", 1762.42),
    ("12-11-2017", 1754.37),
    ("05-11-2017", 1761.10),
    ("29-10-2017", 1766.98),
    ("22-10-2017", 1768.09),
    ("15-10-2017", 1770.84),
    ("08-10-2017", 1768.20),
    ("01-10-2017", 1761.63),
    ("24-09-2017", 1768.26),
    ("17-09-2017", 1764.19),
    ("10-09-2017", 1771.17),
    ("03-09-2017", 1779.47),
    ("27-08-2017", 1778.71),
    ("20-08-2017", 1771.10),
    ("13-08-2017", 1771.15),
    ("06-08-2017", 1770.57),
    ("30-07-2017", 1777.00),
    ("23-07-2017", 1769.77),
    ("16-07-2017", 1772.68),
    ("09-07-2017", 1763.19),
    ("02-07-2017", 1752.96),
    ("25-06-2017", 1756.64),
    ("18-06-2017", 1761.48),
    ("11-06-2017", 1756.61),
    ("04-06-2017", 1759.24),
    ("28-05-2017", 1738.55),
    ("21-05-2017", 1731.37),
    ("14-05-2017", 1720.27),
    ("07-05-2017", 1712.27),
    ("30-04-2017", 1706.73),
    ("23-04-2017", 1703.90),
    ("16-04-2017", 1705.51),
    ("09-04-2017", 1710.85),
    ("02-04-2017", 1698.77),
    ("26-03-2017", 1707.72),
    ("19-03-2017", 1701.79),
    ("12-03-2017", 1689.46),
    ("05-03-2017", 1680.33),
    ("26-02-2017", 1689.68),
    ("19-02-2017", 1681.63),
    ("12-02-2017", 1686.06),
    ("05-02-2017", 1688.49),
    ("29-01-2017", 1732.43),
    ("22-01-2017", 1730.02),
    ("15-01-2017", 1722.51),
    ("08-01-2017", 1727.08),
    ("01-01-2017", 1726.29),
    ("25-12-2016", 1711.19),
    ("18-12-2016", 1707.40),
    ("11-12-2016", 1709.82),
    ("04-12-2016", 1716.34),
    ("27-11-2016", 1742.32),
    ("20-11-2016", 1740.75),
    ("13-11-2016", 1713.15),
    ("06-11-2016", 1686.86),
    ("30-10-2016", 1671.02),
    ("23-10-2016", 1673.23),
    ("16-10-2016", 1673.85),
    ("09-10-2016", 1670.52),
    ("02-10-2016", 1670.62),
    ("25-09-2016", 1658.53),
    ("18-09-2016", 1655.18),
    ("11-09-2016", 1645.36),
    ("04-09-2016", 1644.14),
    ("28-08-2016", 1636.28),
    ("21-08-2016", 1633.90),
    ("14-08-2016", 1631.11),
    ("07-08-2016", 1630.77),
    ("31-07-2016", 1620.75),
    ("24-07-2016", 1616.46),
    ("17-07-2016", 1606.47),
    ("10-07-2016", 1597.78),
    ("03-07-2016", 1586.15),
    ("26-06-2016", 1578.18),
    ("19-06-2016", 1567.30),
    ("12-06-2016", 1561.69),
    ("05-06-2016", 1566.51),
    ("29-05-2016", 1554.51),
    ("22-05-2016", 1556.56),
    ("15-05-2016", 1554.25),
    ("08-05-2016", 1554.21),
    ("01-05-2016", 1551.36),
    ("24-04-2016", 1549.97),
    ("17-04-2016", 1545.94),
    ("10-04-2016", 1545.28),
]


# Official total returns of the same index by calendar month, in percent, from
# NSE's Fixed Income Indices Dashboard. They replace the weekly prices above
# from the first month listed.
#
# TO UPDATE, once a month: open
# https://www.niftyindices.com/Index_Dashboard_Fixed_Income/Index_Dashboard_FixedIncome_NOV2026.pdf
# (month and year in the file name) and add the "1 M" figure of "NIFTY
# Composite Debt Index". A month that is not here is left out of Alpha, Beta
# and Treynor.
#
# 2025-05, -06, -07, -09, -11, -12 and 2026-04, -05 were worked out from the
# 3M, 6M and 1Y figures of the other months; tests/test_benchmark.py holds
# every published figure and checks the table against all of them.
NIFTY_DEBT_MONTHLY_PCT = {
    "2025-04": 1.72, "2025-05": 1.04, "2025-06": -0.54, "2025-07": 0.45,
    "2025-08": -0.79, "2025-09": 0.60, "2025-10": 0.63, "2025-11": 0.34,
    "2025-12": -0.14, "2026-01": -0.25, "2026-02": 0.75, "2026-03": -1.37,
    "2026-04": 0.39, "2026-05": 0.12, "2026-06": 2.25, "2026-07": -0.15,
    "2026-08": -0.45, "2026-09": -0.57, "2026-10": -0.93, "2026-11": 0.87,
}


def _debt_index_monthly() -> pd.Series:
    """Nifty Composite Debt: weekly prices, then the official monthly returns."""
    official = pd.Series(NIFTY_DEBT_MONTHLY_PCT) / 100
    official.index = pd.PeriodIndex(official.index, freq="M").to_timestamp("M")
    weekly = _parse_nifty_debt_embedded()
    return pd.concat([weekly[weekly.index < official.index.min()],
                      official.sort_index()])


def _missing_debt_months(today: Optional[pd.Timestamp] = None) -> list:
    """Finished months for which the debt index has no return, as YYYY-MM."""
    last = max(pd.Period(m, "M") for m in NIFTY_DEBT_MONTHLY_PCT)
    now = pd.Period(today or pd.Timestamp.now(), "M")
    return [str(m) for m in pd.period_range(last + 1, now - 1, freq="M")]


def _parse_nifty_debt_embedded() -> pd.Series:
    """
    Build a monthly Nifty Composite Debt return series from the embedded
    weekly price list, resampled to month-end closing prices.
    """
    if not _NIFTY_DEBT_DATA:
        return pd.Series(dtype=float)

    df  = pd.DataFrame(_NIFTY_DEBT_DATA, columns=["date", "price"])
    df["date"]  = pd.to_datetime(df["date"], dayfirst=True)
    df["price"] = pd.to_numeric(df["price"], errors="coerce")
    df  = df.dropna().set_index("date").sort_index()
    eom = df["price"].resample("ME").last().dropna()
    ret = eom.pct_change().dropna()
    ret = ret.replace([np.inf, -np.inf], np.nan).dropna()
    return ret


def _build_synthetic_debt_benchmark(rf: pd.Series) -> pd.Series:
    """
    Construct a synthetic 5Y bond index from the Rf series (fallback only).

    bond_return(t) = Rf(t) + term_spread - ModDur × ΔRf(t)

    Parameters: modified duration ≈ 4.5 (5-year G-Sec), term spread ≈ 65 bps p.a.
    """
    MOD_DUR     = 4.5
    TERM_SPREAD = 0.0065 / 12

    carry    = rf + TERM_SPREAD
    d_rf     = rf.diff().fillna(0)
    dur_loss = MOD_DUR * d_rf
    return (carry - dur_loss).dropna()


def get_debt_benchmark_monthly(start_date: pd.Timestamp) -> pd.Series:
    """
    Return monthly debt benchmark returns from start_date onward.

    Strategy (controlled by USE_ACTUAL_BOND_INDEX):
      True  → the Nifty Composite Debt Index (_debt_index_monthly, Apr-2016
               onward); stitch to the synthetic 5Y bond index for months
               before Apr-2016 so the full 2000-onward window is always available.
      False → always use the synthetic 5Y bond index.

    The stitching is done by scaling the synthetic tail so its last value
    aligns with the first actual return, preserving relative return dynamics
    in the pre-2016 window while using the real index from 2016 onward.
    """
    global _debt_bm_cache
    if _debt_bm_cache is not None:
        return _debt_bm_cache.loc[_debt_bm_cache.index >= start_date]

    rf = get_rf_monthly()

    if USE_ACTUAL_BOND_INDEX:
        actual = _debt_index_monthly()
        if len(actual) >= 12:
            # Stitch: use synthetic for months before actual data starts,
            # then switch to actual.  No scaling needed — both are return series.
            cutover    = actual.index.min()
            synthetic  = _build_synthetic_debt_benchmark(rf)
            pre_actual = synthetic[synthetic.index < cutover]

            if not pre_actual.empty:
                combined = pd.concat([pre_actual, actual]).sort_index()
                combined = combined[~combined.index.duplicated(keep='last')]
                log.info(
                    "Debt benchmark: Nifty Composite Debt (investing.com) %s→%s "
                    "stitched to synthetic for %s→%s (%d months total)",
                    actual.index.min().strftime('%Y-%m'),
                    actual.index.max().strftime('%Y-%m'),
                    pre_actual.index.min().strftime('%Y-%m'),
                    pre_actual.index.max().strftime('%Y-%m'),
                    len(combined),
                )
                _debt_bm_cache = combined
            else:
                log.info(
                    "Debt benchmark: Nifty Composite Debt (investing.com), "
                    "%d months (%s → %s)",
                    len(actual),
                    actual.index.min().strftime('%Y-%m'),
                    actual.index.max().strftime('%Y-%m'),
                )
                _debt_bm_cache = actual
        else:
            log.warning("Debt benchmark: embedded data parse failed; using synthetic fallback")
            _debt_bm_cache = _build_synthetic_debt_benchmark(rf)
    else:
        _debt_bm_cache = _build_synthetic_debt_benchmark(rf)
        log.info(
            "Debt benchmark: synthetic 5Y bond index (USE_ACTUAL_BOND_INDEX=False), "
            "%d months (%s → %s)",
            len(_debt_bm_cache),
            _debt_bm_cache.index.min().strftime('%Y-%m'),
            _debt_bm_cache.index.max().strftime('%Y-%m'),
        )

    return _debt_bm_cache.loc[_debt_bm_cache.index >= start_date]


# ═══════════════════════════════════════════════════════════════════════════════
# METRICS
# ═══════════════════════════════════════════════════════════════════════════════

def _rolling_stats(nav: pd.Series, ret: pd.Series, window_months: int) -> dict:
    """
    Compute statistics across all overlapping rolling windows of `window_months`.

    For each window of length window_months sliding one month at a time:
      - CAGR   : annualised compounded return over the window
      - Std    : annualised std dev of monthly returns within the window
      - Max_DD : maximum drawdown of the NAV within the window

    Returns a dict with keys:
      avg_cagr     : mean of all rolling CAGRs  (expected return)
      min_cagr     : worst (lowest) rolling CAGR  (worst-case return)
      avg_std_dev  : mean of all rolling std devs
      max_std_dev  : worst (highest) rolling std dev  (worst-case volatility)
      worst_max_dd : worst (most negative) max DD across all windows

    Returns an empty dict if the NAV series is shorter than window_months.
    """
    years = window_months / 12.0
    if len(ret) < window_months or len(nav) < window_months:
        return {}

    cagrs    = []
    std_devs = []
    max_dds  = []

    ret_arr     = ret.values
    n           = len(ret_arr)

    # Clip monthly returns to ±50% to eliminate NAV split/consolidation
    # artefacts (e.g. a unit-consolidation makes NAV jump 100× in one month,
    # producing a single +9900% monthly return that corrupts every rolling
    # window containing that month).  Real maximum monthly returns:
    #   debt ≈ ±5%,  equity ≈ ±35%,  gold ≈ ±20%
    # ±50% is a safe universal ceiling that catches splits without
    # clipping any genuine extreme market move.
    CLIP = 0.50
    ret_arr = np.clip(ret_arr, -CLIP, CLIP)

    # Rebuild a clean nav from clipped returns so CAGR and drawdown
    # are also free of the split artefact.
    #
    # ONE LONGER THAN THE RETURNS: nav_clean[i] is the NAV before return i. A
    # window of N returns spans N + 1 of these. It used to take N, so 35
    # months of growth were annualised over 36 and a true 7.2% read as 7.0%.
    nav_clean = np.concatenate(([1.0], np.cumprod(1 + ret_arr)))

    # First pass: collect raw values
    # One record per window, NaNs kept in place, so the four series stay
    # positionally aligned.  They used to be appended conditionally, which
    # desynced them whenever a window had a finite std but a non-finite CAGR
    # -- see patch_percentile_wiring.py for the full description.
    raw_cagrs = []
    raw_stds  = []
    raw_dds   = []
    raw_dates = []

    # Window end dates, for aligning this fund's series against other funds'
    # by calendar month.  ret.index is a monthly DatetimeIndex.
    _idx = list(ret.index)

    for start in range(0, n - window_months + 1):
        end   = start + window_months      # exclusive
        r_win = ret_arr[start:end]
        n_win = nav_clean[start:end + 1]

        # --- CAGR ---
        nav_s = nav_clean[start]
        nav_e = nav_clean[end]
        if nav_s > 0 and np.isfinite(nav_s) and np.isfinite(nav_e):
            cagr = float((nav_e / nav_s) ** (1.0 / years) - 1)
        else:
            cagr = np.nan

        # --- annualised std dev ---
        sd = float(np.nanstd(r_win, ddof=1) * np.sqrt(12)) if len(r_win) >= 12 else np.nan

        # --- max drawdown ---
        if len(n_win) >= 2:
            cum_max = np.maximum.accumulate(n_win)
            safe    = np.where(cum_max > 0, cum_max, 1.0)
            dd      = float(np.min(n_win / safe - 1))
        else:
            dd = np.nan

        # Unconditional: position i is the same window in all four lists.
        raw_cagrs.append(cagr)
        raw_stds.append(sd)
        raw_dds.append(dd)
        raw_dates.append(_idx[end - 1] if end - 1 < len(_idx) else None)

    # Second pass: remove outlier windows caused by NAV split artefacts.
    # A single bad NAV data point inflates the std of every window
    # containing that month.  We identify outlier windows as those with
    # std > STD_OUTLIER_FACTOR x median(std) and discard them before
    # computing aggregates.  This is the correct fix: the ±50% return
    # clip (above) removes the artefact from nav/CAGR, but std is still
    # inflated in windows where multiple nearby months show elevated
    # volatility as the fund re-rated around the consolidation date.
    STD_OUTLIER_FACTOR = 5.0
    finite_stds = [s for s in raw_stds if np.isfinite(s)]
    if len(finite_stds) >= 4:
        med_std = float(np.median(finite_stds))
        std_ceil = STD_OUTLIER_FACTOR * med_std if med_std > 1e-9 else 0.50
        # Indices now index the SAME window in every list, so a window
        # rejected on its std really is the window whose CAGR is dropped.
        clean_idx = [i for i, s in enumerate(raw_stds)
                     if np.isfinite(s) and s <= std_ceil]
    else:
        clean_idx = list(range(len(raw_stds)))

    cagr_pairs = [(raw_dates[i], raw_cagrs[i]) for i in clean_idx
                  if np.isfinite(raw_cagrs[i])]
    cagrs      = [c for _d, c in cagr_pairs]
    cagr_dates = [d for d, _c in cagr_pairs]
    std_devs   = [raw_stds[i] for i in clean_idx if np.isfinite(raw_stds[i])]
    # Keep all DDs (drawdown less affected by the single bad point)
    max_dds    = [d for d in raw_dds if np.isfinite(d)]

    if not cagrs:
        return {}

    # Round series to 4dp and convert to % for compact JSON storage
    cagrs_pct  = [round(v * 100, 4) for v in cagrs]
    stds_pct   = [round(v * 100, 4) for v in std_devs]
    dds_pct    = [round(v * 100, 4) for v in max_dds]
    # Percentile of the rolling series: between the mean (too kind, it
    # averages the good windows in) and the minimum (one window, and one bad
    # month in the NAV history can own it).
    try:
        from swp_planner.config.configuration import config
        _pct = float(config.fund_return_percentile)
    except Exception:
        _pct = 33.0

    # Reading-count guard (HANDOVER 2.5).  A window with too few rolling
    # samples gets no percentile at all rather than a noisy one: FundEntry
    # stores four scalars and no counts, so a consumer cannot apply this rule
    # later, and expected_return() takes a MIN -- an under-resolved 10Y value
    # is selected exactly when its noise happens to be low.
    try:
        from swp_planner.simulation.percentile_metrics import MIN_READINGS as _MIN_READINGS
    except Exception:
        _MIN_READINGS = {"3Y": 24, "5Y": 18, "7Y": 12, "10Y": 12}
    _label = {36: "3Y", 60: "5Y", 84: "7Y", 120: "10Y"}.get(window_months)
    _floor = _MIN_READINGS.get(_label, 12)
    _pctile = float(np.percentile(cagrs, _pct)) if len(cagrs) >= _floor else None
    _low, _high = trough_and_peak(cagrs if len(cagrs) >= _floor else [])
    _cycle = {}
    if len(cagrs) >= _floor:
        _i, _j = forward_return.last_cycle(cagrs)
        _cycle = {"low": cagrs[_i], "high": cagrs[_j], "now": cagrs[-1],
                  "half_cycle": _j - _i}

    return {
        "avg_cagr":     float(np.mean(cagrs)),
        "min_cagr":     float(np.min(cagrs)),
        "pctile_cagr":  _pctile,
        "pctile_used":  _pct,
        "trough_cagr":  _low,
        "peak_cagr":    _high,
        "_cycle":       _cycle,          # see core/forward_return.py
        # Window end dates, aligned 1:1 with _cagrs below.
        "_cagr_dates":  [str(d.date()) if hasattr(d, "date") else str(d)
                         for d in cagr_dates],
        "avg_std_dev":  float(np.mean(std_devs)) if std_devs else np.nan,
        "max_std_dev":  float(np.max(std_devs)) if std_devs else np.nan,
        "worst_max_dd": float(np.min(max_dds))  if max_dds  else np.nan,
        # Raw series for chart popup (in %, stored in rolling_data.json only)
        "_cagrs": cagrs_pct,
        "_stds":  stds_pct,
        "_dds":   dds_pct,
    }


def trough_and_peak(cagrs: list) -> tuple:
    """The first major low of a rolling-return series and the highest value
    from that low onwards. (None, None) for an empty series.

    A low is MAJOR when the series fell at least half of its own range to get
    there and then won back at least half of it, which passes over the
    month-to-month wobbles. A series with no such fall uses its lowest value:
    a young fund whose first reading is the low. One that has fallen and not
    yet recovered uses the lowest since the fall.
    """
    if not cagrs:
        return None, None
    major = (max(cagrs) - min(cagrs)) / 2
    high, low = cagrs[0], None
    for i, v in enumerate(cagrs):
        if low is None:
            high = max(high, v)
            if high - v >= major > 0:
                low = i
        elif v < cagrs[low]:
            low = i
        elif v - cagrs[low] >= major:
            break
    if low is None:
        low = int(np.argmin(cagrs))
    return float(cagrs[low]), float(max(cagrs[low:]))


def _max_drawdown(nav: pd.Series) -> float:
    roll_max = nav.cummax()
    return float(((nav / roll_max) - 1.0).min())


def _metrics_for_window(
    ret: pd.Series,         # monthly returns for this window
    nav: pd.Series,         # monthly EOM NAV for this window (for MDD)
    rf:  pd.Series,         # full Rf series (will be aligned internally)
    bm:  pd.Series,         # benchmark returns (full; aligned internally)
) -> dict:
    """
    Compute Sharpe, Sortino, Alpha, Beta, Treynor, Std_Dev, Max_DD, Calmar
    for a single time window.  Returns a dict of scalars (NaN on failure).
    """
    n = len(ret)
    if n < 12:
        return {}

    # ── Align Rf and benchmark to this window's index ─────────────────────────
    rf_w  = rf.reindex(ret.index).ffill()
    # If still any NaN (window older than Rf series start), fill with series mean
    if rf_w.isna().any():
        rf_w = rf_w.fillna(rf.mean())

    # A month the benchmark lacks stays blank and is left out of Beta, Alpha
    # and Treynor. Repeating the last return there, or using Rf, made up moves
    # that the benchmark never had.
    bm_w  = bm.reindex(ret.index)

    # ── Core stats ────────────────────────────────────────────────────────────
    ann_rf  = float(rf_w.mean() * 12)
    ann_ret = float(ret.mean() * 12)
    std_dev = float(ret.std() * np.sqrt(12))

    # ── Sharpe ────────────────────────────────────────────────────────────────
    sharpe = (ann_ret - ann_rf) / std_dev if std_dev > 1e-9 else np.nan

    # ── Sortino ───────────────────────────────────────────────────────────────
    # Downside deviation is the root mean square SHORTFALL below Rf, over all
    # months. It used to be the standard deviation of the returns in the bad
    # months, which measures how much those differ from each other: a fund
    # that fell short by the same amount every month showed almost no risk.
    # The floor (0.01% annualised) stands in for a fund that never fell short.
    SORTINO_DS_STD_FLOOR = 0.0001
    shortfall = np.minimum(ret - rf_w, 0.0)
    ds_dev    = float(np.sqrt((shortfall ** 2).mean()) * np.sqrt(12))
    sortino   = (ann_ret - ann_rf) / max(ds_dev, SORTINO_DS_STD_FLOOR)

    # ── Beta & Alpha ──────────────────────────────────────────────────────────
    # Guard against degenerate benchmark (e.g. Rf used as proxy → near-constant)
    # Suppress numpy RuntimeWarnings that arise before the variance check fires.
    bm_var = float(np.nanvar(bm_w.values)) if bm_w.notna().any() else np.nan
    excess = np.nan      # the fund's return over Rf, in the benchmark's months
    if bm_var < 1e-12 or not np.isfinite(bm_var):
        beta, alpha = np.nan, np.nan
    else:
        # Additional NaN guard: linregress emits RuntimeWarnings if inputs contain
        # NaN or all-equal values; check explicitly before calling.
        bm_vals  = bm_w.values
        ret_vals = ret.values
        valid    = np.isfinite(bm_vals) & np.isfinite(ret_vals)
        if valid.sum() < 12 or np.nanvar(bm_vals[valid]) < 1e-12:
            beta, alpha = np.nan, np.nan
        else:
            try:
                slope, *_ = stats.linregress(bm_vals[valid], ret_vals[valid])
                beta   = float(slope)
                bm_ann = float(np.nanmean(bm_vals[valid]) * 12)
                rf_ann = float(rf_w.values[valid].mean() * 12)
                excess = float(ret_vals[valid].mean() * 12) - rf_ann
                alpha  = excess - beta * (bm_ann - rf_ann)
            except Exception:
                beta, alpha = np.nan, np.nan

    # ── Treynor ───────────────────────────────────────────────────────────────
    treynor = (
        excess / beta
        if (not np.isnan(beta) and abs(beta) > 1e-9) else np.nan
    )

    # ── Max Drawdown & Calmar ─────────────────────────────────────────────────
    # Calmar = CAGR / abs(Max_Drawdown)
    # We use true CAGR (compounded) over the window, NOT arithmetic mean × 12.
    # For arbitrage / near-zero-volatility funds the difference is negligible,
    # but for equity/credit funds arithmetic mean can overstate annualised return
    # significantly, inflating Calmar.
    mdd = _max_drawdown(nav)

    # Floor: if |Max_DD| < 0.0001 (0.01%), treat as -0.0001 for Calmar.
    # Near-zero drawdowns (e.g. -0.0001 for arbitrage funds) produce
    # extreme Calmar values (800+) that distort Combined_Ratio.
    # 0.01% matches the Sortino denominator floor for consistency.
    mdd_for_calmar = mdd if abs(mdd) >= 0.0001 else -0.0001

    n_years = (len(nav) - 1) / 12.0
    if len(nav) >= 2 and nav.iloc[0] > 0 and n_years > 0:
        cagr_window = float((nav.iloc[-1] / nav.iloc[0]) ** (1.0 / n_years) - 1)
    else:
        cagr_window = np.nan
    calmar = (cagr_window / abs(mdd_for_calmar)
              if (mdd_for_calmar < -1e-9 and np.isfinite(cagr_window)) else np.nan)

    def _r(v):
        if v is None: return np.nan
        f = float(v)
        return round(f, 4) if (np.isfinite(f)) else np.nan

    return {
        "Std_Dev": _r(std_dev),
        "Sharpe":  _r(sharpe),
        "Sortino": _r(sortino),
        "Alpha":   _r(alpha),
        "Beta":    _r(beta),
        "Treynor": _r(treynor),
        "Max_DD":  _r(mdd),
        "Calmar":  _r(calmar),
    }


def _forward_model(fund_type: str, fund_name: str) -> str:
    """Debt funds follow the rate cycle; the rest grow. Gold and silver are on
    the debt benchmark for want of a better one, but have no rate cycle."""
    kind = benchmark_kind(fund_type, fund_name)
    if kind != "debt":
        return kind
    metal = re.search(r"\b(gold|silver)\b", f"{fund_type} {fund_name}", re.I)
    return forward_return.HYBRID if metal else forward_return.CYCLE


def _long_term(nav: pd.Series, rolling: dict) -> float:
    """The lowest of the return since inception and the average 5, 7 and
    10-year rolling returns; blank under five years."""
    years = (len(nav) - 1) / 12
    if years < 5 or nav.iloc[0] <= 0:
        return np.nan
    averages = [(rolling.get(w) or {}).get("avg_cagr") for w in ("5Y", "7Y", "10Y")]
    return min([float((nav.iloc[-1] / nav.iloc[0]) ** (1 / years) - 1)]
               + [a for a in averages if a is not None and np.isfinite(a)])


def compute_metrics(eom: pd.DataFrame, fund_type: str,
                    fund_name: str = "") -> dict:
    """
    Compute all metrics across three explicit lookback windows and return a flat dict.

    Window design
    -------------
    Three windows are always attempted: 10Y (120 months), 5Y (60 months), 3Y (36 months).
    Each window only produces output if the fund has at least that much history.
    A window is blank until the fund has lived through all of it. A fund under
    three years old gets one set over its whole life, in the _SI columns.

    Per-window columns (5 metrics × 3 windows = 15 columns):
        Std_Dev_10Y, Sharpe_10Y, Sortino_10Y, Max_DD_10Y, Calmar_10Y
        Std_Dev_5Y,  Sharpe_5Y,  Sortino_5Y,  Max_DD_5Y,  Calmar_5Y
        Std_Dev_3Y,  Sharpe_3Y,  Sortino_3Y,  Max_DD_3Y,  Calmar_3Y
    Alpha, Beta, Treynor are computed once on the longest available window
    (up to 10Y) for regression stability, against benchmark_kind(). They are
    blank for equity and hybrid funds if the Nifty could not be downloaded.

    Combined_Ratio_XY = sqrt(Sortino_XY × Calmar_XY), only when both > 0.

    Minimum history: MIN_HISTORY months (12). Funds below this raise ValueError.
    """
    nav = eom["nav"]
    ret = eom["ret"].dropna()

    n_months = len(ret)
    if n_months < MIN_HISTORY:
        raise ValueError(
            f"Only {n_months} monthly return(s) – need at least "
            f"{MIN_HISTORY} ({MIN_HISTORY / 12:.0f} year(s))"
        )

    kind       = benchmark_kind(fund_type, fund_name)
    start_date = ret.index.min()

    # ── Get Rf series ─────────────────────────────────────────────────────────
    rf_all = get_rf_monthly()

    # ── Select benchmark ──────────────────────────────────────────────────────
    if kind == "equity":
        bm_raw = get_nifty_monthly(start_date)
    elif kind == "hybrid":
        bm_raw = nifty = get_nifty_monthly(start_date)
        if not nifty.empty:
            debt = get_debt_benchmark_monthly(start_date)
            bm_raw = (HYBRID_EQ_WEIGHT * nifty.reindex(ret.index)
                      + HYBRID_DEBT_WEIGHT * debt.reindex(ret.index))
    else:
        bm_raw = get_debt_benchmark_monthly(start_date)

    # ── Compute the three windows ─────────────────────────────────────────────
    # A WINDOW IS BLANK UNLESS THE FUND HAS LIVED THROUGH ALL OF IT. A 20-month
    # fund used to report the same 20 months as its 3Y, 5Y, 7Y and 10Y ratios.
    # Funds under three years get one set, over everything they have, in the
    # _SI (since inception) columns.
    #
    # The NAV slice is one longer than the returns: N returns span N + 1 month
    # ends, and Max_DD and Calmar must see the first of them.
    def _window(n_win):
        if n_months < n_win:
            return {}
        return _metrics_for_window(ret.iloc[-n_win:], nav.iloc[-(n_win + 1):],
                                   rf_all, bm_raw)

    windows = {"10Y": _window(WINDOW_10Y), "7Y": _window(WINDOW_7Y),
               "5Y": _window(WINDOW_5Y), "3Y": _window(WINDOW_3Y),
               "SI": _window(n_months) if n_months < WINDOW_3Y else {}}

    # Rolling stats for worst-case scenario modelling
    rolling = {}
    for label, n_win in [("10Y", WINDOW_10Y), ("7Y", WINDOW_7Y),
                         ("5Y", WINDOW_5Y),  ("3Y", WINDOW_3Y)]:
        rolling[label] = _rolling_stats(nav, ret, n_win)

    def _r(v):
        if v is None: return np.nan
        f = float(v)
        return round(f, 4) if np.isfinite(f) else np.nan

    def _combined(w: dict) -> float:
        s = w.get("Sortino", np.nan)
        c = w.get("Calmar",  np.nan)
        if (s is not None and c is not None
                and np.isfinite(s) and np.isfinite(c)
                and s > 0 and c > 0):
            return round(float(np.sqrt(s * c)), 4)
        # Either ratio <= 0 → zero quality credit (not NaN)
        if any(v is not None and np.isfinite(v) and v <= 0 for v in (s, c)):
            return 0.0
        return np.nan

    # ── Assemble output dict ──────────────────────────────────────────────────
    out = {}

    # Per-window metrics (5 metrics x 5 windows)
    for label in windows:
        w = windows[label]
        out[f"Std_Dev_{label}"] = w.get("Std_Dev", np.nan)
        out[f"Sharpe_{label}"]  = w.get("Sharpe",  np.nan)
        out[f"Sortino_{label}"] = w.get("Sortino", np.nan)
        out[f"Max_DD_{label}"]  = w.get("Max_DD",  np.nan)
        out[f"Calmar_{label}"]  = w.get("Calmar",  np.nan)

    # Rolling worst-case columns (5 stats x 4 windows)
    for label in ("10Y", "7Y", "5Y", "3Y"):
        r = rolling[label]
        out[f"Avg_CAGR_{label}"]     = _r(r.get("avg_cagr"))
        out[f"Min_CAGR_{label}"]     = _r(r.get("min_cagr"))
        out[f"Pctile_CAGR_{label}"]  = _r(r.get("pctile_cagr"))
        # Self-describing: the percentile is configurable, so record which one
        # produced these columns rather than encoding it in the column name.
        if r.get("pctile_used") is not None:
            out["Return_Pctile"] = r.get("pctile_used")
        out[f"Avg_Std_Dev_{label}"]  = _r(r.get("avg_std_dev"))
        out[f"Max_Std_Dev_{label}"]  = _r(r.get("max_std_dev"))
        out[f"Worst_Max_DD_{label}"] = _r(r.get("worst_max_dd"))

    out["Trough_CAGR_3Y"] = _r(rolling["3Y"].get("trough_cagr"))
    out["Peak_CAGR_3Y"]   = _r(rolling["3Y"].get("peak_cagr"))

    # The two weighted, for every weightage My Plan offers.
    for w in TROUGH_WEIGHTS:
        out[low_high_column(w)] = round(
            w * out["Trough_CAGR_3Y"] + (1 - w) * out["Peak_CAGR_3Y"], 6)

    # What core/forward_return.py needs.
    cycle = rolling["3Y"].get("_cycle") or {}
    out["Forward_Model"]      = _forward_model(fund_type, fund_name)
    out["Cycle_Low_3Y"]       = _r(cycle.get("low"))
    out["Cycle_High_3Y"]      = _r(cycle.get("high"))
    out["Now_CAGR_3Y"]        = _r(cycle.get("now"))
    out["Half_Cycle_Months"]  = _r(cycle.get("half_cycle"))
    out["Long_Term_CAGR"]     = _r(_long_term(nav, rolling))

    # Side-channel: raw rolling series for chart popup.
    # Stored under "_rolling_series" key — stripped before CSV export.
    out["_rolling_series"] = {
        label: {
            "cagrs": rolling[label].get("_cagrs", []),
            "cagr_dates": rolling[label].get("_cagr_dates", []),
            "stds":  rolling[label].get("_stds",  []),
            "dds":   rolling[label].get("_dds",   []),
        }
        for label in ("3Y", "5Y", "7Y", "10Y")
        if rolling.get(label)
    }

    # Combined_Ratio columns
    # Cross-window safety: negative Sortino in 5Y or 10Y zeroes all windows.
    sort_5  = windows["5Y"].get("Sortino", np.nan)
    sort_10 = windows["10Y"].get("Sortino", np.nan)
    any_negative_sortino = (
        (sort_5  is not None and np.isfinite(sort_5)  and sort_5  < 0) or
        (sort_10 is not None and np.isfinite(sort_10) and sort_10 < 0)
    )
    for label in windows:
        if any_negative_sortino:
            out[f"Combined_Ratio_{label}"] = 0.0
        else:
            out[f"Combined_Ratio_{label}"] = _combined(windows[label])

    # Alpha / Beta / Treynor on the longest available window (up to 10Y)
    w_long = _metrics_for_window(ret.iloc[-WINDOW_10Y:],
                                 nav.iloc[-(WINDOW_10Y + 1):], rf_all, bm_raw)
    out["Alpha_10Y"]   = w_long.get("Alpha",   np.nan)
    out["Beta_10Y"]    = w_long.get("Beta",    np.nan)
    out["Treynor_10Y"] = w_long.get("Treynor", np.nan)

    # History metadata
    out["History_Months"] = n_months

    return out



# ═══════════════════════════════════════════════════════════════════════════════
# PER-FUND WORKER
# ═══════════════════════════════════════════════════════════════════════════════

def process_fund(row: dict, amfi_map: dict) -> tuple[dict, Optional[str]]:
    fund_type = str(row.get("Fund Type", "")).strip()
    fund_name = str(row.get("Fund Name", "")).strip()
    fund_size = row.get("Fund Size", np.nan)

    base = {"Fund Type": fund_type, "Fund Name": fund_name, "Fund Size": fund_size}

    # ── Resolve AMFI code ─────────────────────────────────────────────────────
    # Priority: KNOWN_CODE_OVERRIDES → pre-supplied in row CSV → map file → auto-resolve
    amfi_code = str(row.get("AMFI Code", "")).strip()
    match_quality = "pre-supplied"

    if fund_name in KNOWN_CODE_OVERRIDES:
        amfi_code     = KNOWN_CODE_OVERRIDES[fund_name]
        match_quality = "hardcoded"
    elif not amfi_code or amfi_code in ("nan", ""):
        if fund_name in amfi_map:
            amfi_code     = amfi_map[fund_name]["code"]
            match_quality = amfi_map[fund_name]["quality"]
        else:
            amfi_code, matched_name, match_quality = _resolve_amfi_code(fund_name, fund_type)

    if not amfi_code:
        return base, f"Could not resolve AMFI code for '{fund_name}'"

    base["AMFI Code"]     = amfi_code
    base["Match Quality"] = match_quality

    # ── Fetch & compute ───────────────────────────────────────────────────────
    try:
        debt    = nav_adjust.is_debt(fund_type)
        daily   = _nav_history_frame(str(amfi_code), debt=debt)
        _refuse_dead(daily, amfi_code)
        metrics = compute_metrics(_month_ends(daily), fund_type, fund_name)
        metrics.update(trailing_returns(daily, debt))
        metrics["NAV_Flags"] = nav_flags(daily, debt)
        metrics["Latest_NAV"] = round(float(daily["nav"].iloc[-1]), 4)
        metrics["Latest_NAV_Date"] = f"{daily['date'].iloc[-1]:%Y-%m-%d}"
        return {**base, **metrics}, None
    except requests.RequestException as exc:
        return base, f"{NETWORK_ERROR}{exc}"
    except Exception as exc:
        return base, str(exc)


# ═══════════════════════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════════════════════

NETWORK_ERROR = "network: "


def _network_failures(errors: list) -> int:
    return sum(e["Error"].startswith(NETWORK_ERROR) for e in errors)


def _write_risk_free_rate(results: list, df_out) -> None:
    """Measure the liquid-fund risk-free rate and write it to the config file.

    Refuses rather than guesses.  Too few funds, too few months, or an
    implausible result and nothing is written -- overwriting a working
    configuration with a number built from four funds and six months is worse
    than leaving it alone.
    """
    from swp_planner.config.configuration import config as _config
    from swp_planner.config.configuration import set_value as _set_value
    from swp_planner.simulation import percentile_metrics as _pm

    tunables = _pm.configured()
    pct       = tunables["risk_free_rate_percentile"]
    pct_mid   = tunables["risk_free_rate_mid_percentile"]
    pct_low   = tunables["risk_free_rate_low_percentile"]
    min_funds = tunables["risk_free_min_funds"]

    # Fund Type -> is this a liquid fund?  Type first: it is the AMFI
    # regulatory category and unambiguous.  Name is the fallback.
    type_by_name = {}
    if df_out is not None and "Fund Name" in df_out.columns:
        for _n, _t in zip(df_out["Fund Name"], df_out.get("Fund Type", [])):
            type_by_name[str(_n)] = str(_t)

    per_fund = {}
    for rec in results:
        name = str(rec.get("Fund Name", ""))
        if not name or not _pm.is_liquid_fund(type_by_name.get(name), name):
            continue
        series = (rec.get("_rolling_series") or {}).get("3Y") or {}
        cagrs, dates = series.get("cagrs") or [], series.get("cagr_dates") or []
        if len(cagrs) != len(dates) or not cagrs:
            continue
        # _cagrs is stored in percent; the rate is a fraction.
        per_fund[name] = [(d, c / 100.0) for d, c in zip(dates, cagrs)]

    if len(per_fund) < min_funds:
        log.warning(
            "risk_free_rate not updated: %d liquid fund(s) with usable rolling "
            "3Y data, need at least %d", len(per_fund), min_funds)
        return

    monthly = _pm.cross_fund_monthly_average(per_fund, min_funds=min_funds)

    # All three rungs from one series, computed once -- see
    # percentile_metrics.risk_free_ladder() for why not three calls.
    try:
        ladder = _pm.risk_free_ladder(per_fund, (pct, pct_mid, pct_low),
                                      min_funds=min_funds)
    except ValueError as _exc:
        log.warning("risk_free rates not updated: %s", _exc)
        return
    rate = ladder.get(float(pct)) if ladder else None
    if rate is None:
        log.warning(
            "risk_free_rate not updated: only %d calendar month(s) had at "
            "least %d liquid funds reporting", len(monthly), min_funds)
        return

    if not 0.01 < rate < 0.15:
        log.warning(
            "risk_free_rate not updated: computed %.4f, outside the plausible "
            "1%%-15%% band. Check the liquid-fund set and the date alignment "
            "before the percentile.", rate)
        return

    # Each rung is written independently: a run that leaves one unchanged and
    # moves another is normal, and reporting "unchanged" for the whole set
    # because the base happened not to move would hide the others.
    _written = []
    for _key, _pct in (("risk_free_rate", pct),
                       ("risk_free_rate_mid", pct_mid),
                       ("risk_free_rate_low", pct_low)):
        _new = round(ladder[float(_pct)], 4)
        _old = _config.get(_key)
        if _old is not None and abs(float(_old) - _new) < 1e-9:
            log.info("%s unchanged at %.4f (P%.0f of %d months across %d "
                     "liquid funds)", _key, _new, _pct, len(monthly),
                     len(per_fund))
            continue
        _set_value(_key, _new)
        _written.append(_key)
        log.info(
            "%s updated: %s -> %.4f  (P%.0f of the cross-fund monthly "
            "average, %d months, %d liquid funds)", _key,
            f"{float(_old):.4f}" if _old is not None else "unset",
            _new, _pct, len(monthly), len(per_fund))

    if "risk_free_rate" in _written:
        log.info(
            "  every chunk min_return moves with it: min_return = "
            "risk_free_rate + spread (see chunk_defaults.py)")
    if _written:
        log.info(
            "  the FD tax benchmark ladder moves with these: each default "
            "chunk rate = its rung + fd_benchmark_spread")


def _load_fund_list(source: str, dsn: str) -> pd.DataFrame:
    """The funds to analyse, from a CSV or, for "db", from the database.

    Without a usable database, "db" falls back to INPUT_FILE if there is one.
    """
    if source != "db":
        log.info("Fund list: %s", source)
        return pd.read_csv(source)
    try:
        import psycopg2
        conn = psycopg2.connect(dsn)
        try:
            rows = rows_from_db(conn)
        finally:
            conn.close()
        problem = None if rows else (
            "it holds no funds yet; run scripts/fund_batch.py")
    except Exception as exc:
        problem = str(exc).strip()
    if not problem:
        log.info("Fund list: the database (%d funds)", len(rows))
        return pd.DataFrame(rows)
    if Path(INPUT_FILE).exists():
        log.warning("Cannot read the fund list from the database: %s. Using "
                    "%s instead.", problem, INPUT_FILE)
        return pd.read_csv(INPUT_FILE)
    log.error("Cannot read the fund list from the database: %s", problem)
    sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description="Indian MF Fund Metrics Analyser v4")
    parser.add_argument("--input",          default=INPUT_FILE,
                        help="CSV of the funds to analyse, or db for every "
                             "fund in the database that has holdings")
    parser.add_argument("--output",         default=OUTPUT_FILE,   help="Output CSV")
    parser.add_argument("--amfi-map",       default=AMFI_MAP_FILE, help="Pre-built AMFI code map CSV")
    parser.add_argument("--workers",        default=4, type=int,   help="Parallel threads")
    parser.add_argument("--build-map-only", action="store_true",
                        help="Only build the AMFI code map, then exit")
    parser.add_argument("--navs", choices=("auto", "db", "download"),
                        default="auto",
                        help="Where NAVs come from: the database, mfapi.in, or "
                             "the database when there is one (default)")
    parser.add_argument("--dsn", default=default_dsn())
    parser.add_argument("--keep-risk-free", action="store_true",
                        help="Do not write the risk-free rates into the "
                             "configuration file")
    args = parser.parse_args()

    global _nav_db, _navs_reach
    _nav_db = _open_nav_db(args.navs, args.dsn)
    _navs_reach = (pd.Timestamp(_nav_db.loaded_to()) if _nav_db
                   else pd.Timestamp.today().normalize())

    # ── Ensure output directory exists ────────────────────────────────────────
    # The --output path is supplied by main.py as an absolute path inside the
    # per-user output_dir (e.g. .../User/Fund_Metrics_Output.csv).
    # Derive error_file from the same directory as args.output (not the
    # module-level ERROR_FILE default) so both files always land together.
    output_path = Path(args.output).resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    error_file  = str(output_path.parent / "Fund_Metrics_Errors.csv")

    if ((args.input != "db" or args.build_map_only)
            and not Path(args.input).exists()):
        log.error("Input file not found: %s", args.input)
        sys.exit(1)

    if args.build_map_only:
        build_amfi_map(args.input, args.amfi_map)
        sys.exit(0)

    # ── Load AMFI code map (if exists) ────────────────────────────────────────
    amfi_map = {}
    if Path(args.amfi_map).exists():
        map_df = pd.read_csv(args.amfi_map)
        for _, r in map_df.iterrows():
            code = str(r.get("AMFI Code", "")).strip()
            if code and code != "nan":
                amfi_map[str(r["Fund Name"]).strip()] = {
                    "code":    code,
                    "quality": str(r.get("Match Quality", "map")),
                }
        log.info("Loaded %d entries from AMFI map: %s", len(amfi_map), args.amfi_map)
    else:
        log.info("No AMFI map file found (%s) – will auto-resolve codes", args.amfi_map)

    # ── Load input ────────────────────────────────────────────────────────────
    raw = _load_fund_list(args.input, args.dsn)
    for col in ("Fund Size", "AMFI Code"):
        if col not in raw.columns:
            raw[col] = np.nan

    funds = raw[["Fund Type", "Fund Name", "Fund Size", "AMFI Code"]].copy()
    log.info("Loaded %d funds", len(funds))

    # ── Drop legacy non-SEBI fund types ───────────────────────────────────────
    # AMFI still carries a handful of entries under pre-2018 scheme categories
    # ("Income", "Growth", "ELSS") that don't map to any current SEBI category.
    # These are stale entries from reclassification — the same underlying fund
    # usually also appears under its correct SEBI type.  Drop them to avoid
    # duplicate rows and ambiguous type classification in the output.
    _LEGACY_TYPES = {"Income", "Growth", "ELSS"}
    legacy_mask = funds["Fund Type"].isin(_LEGACY_TYPES)
    if legacy_mask.any():
        n_legacy = legacy_mask.sum()
        log.info("Dropping %d rows with legacy fund types: %s",
                 n_legacy, ", ".join(sorted(funds.loc[legacy_mask, "Fund Type"].unique())))
        funds = funds[~legacy_mask].reset_index(drop=True)

    # ── Pre-load shared data (single download, used across all fund threads) ───
    _load_amfi_master()
    get_rf_monthly()                                      # overnight Rf + RBI fallback
    log.info("Bond index mode: %s",
             "Nifty Composite Debt (NSE API)" if USE_ACTUAL_BOND_INDEX else "Synthetic 5Y bond")
    get_debt_benchmark_monthly(pd.Timestamp("2000-01-01"))  # CRISIL/Nifty or synthetic
    if missing := _missing_debt_months():
        log.warning("The debt index has no return for %s: left out of Alpha, "
                    "Beta and Treynor of debt and hybrid funds. To add them see "
                    "NIFTY_DEBT_MONTHLY_PCT in get_funds_data.py",
                    ", ".join(missing))
    if get_nifty_monthly(pd.Timestamp("2000-01-01")).empty:   # equity benchmark
        log.warning("No Nifty 50 history: Alpha, Beta and Treynor will be "
                    "blank for equity and hybrid funds")

    # ── Process ───────────────────────────────────────────────────────────────
    results, errors = [], []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(process_fund, row, amfi_map): row["Fund Name"]
            for row in funds.to_dict("records")
        }
        with tqdm(total=len(futures), desc="Processing funds", unit="fund") as pbar:
            for fut in as_completed(futures):
                name = futures[fut]
                try:
                    result, err = fut.result()
                except Exception as exc:
                    result = {"Fund Name": name}
                    err    = f"Unexpected: {exc}"

                if err:
                    log.warning("FAIL  %-60s | %s", name, err)
                    errors.append({"Fund Name": name, "Error": err})
                else:
                    log.info("OK    %s [%s]", name, result.get("AMFI Code", "?"))
                    results.append(result)
                pbar.update(1)

    # ── Export ────────────────────────────────────────────────────────────────
    # Column order:
    #   identity → Allocation_L → Worst_Exp_Ret_% →
    #   10Y metrics → 5Y metrics → 3Y metrics →
    #   Combined_Ratio (3 cols) → Alpha/Beta/Treynor → History → CAGR
    cols = [
        "Fund Type", "Fund Name", "Fund Size", "AMFI Code", "Match Quality",
        "Allocation_L", "Worst_Exp_Ret_%", "Return_Pctile",
        "Std_Dev_10Y", "Sharpe_10Y", "Sortino_10Y", "Max_DD_10Y", "Calmar_10Y",
        "Std_Dev_7Y",  "Sharpe_7Y",  "Sortino_7Y",  "Max_DD_7Y",  "Calmar_7Y",
        "Std_Dev_5Y",  "Sharpe_5Y",  "Sortino_5Y",  "Max_DD_5Y",  "Calmar_5Y",
        "Std_Dev_3Y",  "Sharpe_3Y",  "Sortino_3Y",  "Max_DD_3Y",  "Calmar_3Y",
        "Std_Dev_SI",  "Sharpe_SI",  "Sortino_SI",  "Max_DD_SI",  "Calmar_SI",
        "Avg_CAGR_10Y",    "Min_CAGR_10Y",    "Pctile_CAGR_10Y",
        "Avg_Std_Dev_10Y",
        "Max_Std_Dev_10Y", "Worst_Max_DD_10Y",
        "Avg_CAGR_7Y",     "Min_CAGR_7Y",     "Pctile_CAGR_7Y",
        "Avg_Std_Dev_7Y",
        "Max_Std_Dev_7Y",  "Worst_Max_DD_7Y",
        "Avg_CAGR_5Y",     "Min_CAGR_5Y",     "Pctile_CAGR_5Y",
        "Avg_Std_Dev_5Y",
        "Max_Std_Dev_5Y",  "Worst_Max_DD_5Y",
        "Avg_CAGR_3Y",     "Min_CAGR_3Y",     "Pctile_CAGR_3Y",
        "Trough_CAGR_3Y",  "Peak_CAGR_3Y",
        *map(low_high_column, TROUGH_WEIGHTS),
        "Forward_Model",   "Cycle_Low_3Y",    "Cycle_High_3Y",
        "Now_CAGR_3Y",     "Half_Cycle_Months", "Long_Term_CAGR",
        "Avg_Std_Dev_3Y",
        "Max_Std_Dev_3Y",  "Worst_Max_DD_3Y",
        "Combined_Ratio_10Y", "Combined_Ratio_7Y",
        "Combined_Ratio_5Y",  "Combined_Ratio_3Y", "Combined_Ratio_SI",
        "Alpha_10Y", "Beta_10Y", "Treynor_10Y",
        "History_Months",
        *(f"{y}Y_CAGR" for y in TRAILING_YEARS),
        *(f"{y}Y_CAGR_No_Jumps" for y in TRAILING_YEARS),
        "NAV_Flags",
        "Latest_NAV", "Latest_NAV_Date",
    ]

    # REFUSE BEFORE WRITING ANYTHING. The missing funds are whichever ones the
    # server turned away, so a throttled run is not a smaller sample of the
    # universe but a skewed one, and it would replace both the metrics file and
    # the risk-free rates in the configuration.
    lost = _network_failures(errors)
    if lost > MAX_NETWORK_FAILURES * len(funds):
        pd.DataFrame(errors).to_csv(error_file, index=False)
        log.error("REFUSED: %d of %d funds failed on the network. %s and the "
                  "configuration are unchanged; errors in %s. Run it again "
                  "later.", lost, len(funds), args.output, error_file)
        sys.exit(1)

    if results:
        df_out = pd.DataFrame(results).reindex(columns=cols)

        # ── Sort: Combined_Ratio_10Y desc → 5Y desc → 3Y desc ────────────────
        # Funds with NaN in a sort key go to the bottom of that tier.
        # We achieve stable multi-key NaN-last sorting by replacing NaN with -inf
        # for sorting purposes only, then restoring the original values.
        for cr_col in ("Combined_Ratio_10Y", "Combined_Ratio_5Y", "Combined_Ratio_3Y"):
            df_out[f"_sort_{cr_col}"] = df_out[cr_col].fillna(-np.inf)

        df_out = df_out.sort_values(
            ["_sort_Combined_Ratio_10Y", "_sort_Combined_Ratio_5Y", "_sort_Combined_Ratio_3Y"],
            ascending=[False, False, False],
        ).drop(columns=[c for c in df_out.columns if c.startswith("_sort_")])

        # ── Allocation_L ──────────────────────────────────────────────────────
        # Placeholder column; populate manually or via a separate allocation
        # script once fund selection is finalised.  All funds default to 0.
        df_out["Allocation_L"] = 0.0

        # ── Worst_Exp_Ret_% ───────────────────────────────────────────────────
        # Minimum of all available positive CAGR columns, then subtract 0.40%
        # STT hit for Arbitrage / Tax Efficient Income fund types.
        # Use rolling Avg_CAGR columns (no 1Y) for a stable pessimistic estimate.
        avg_cagr_cols = [c for c in
                         ["Avg_CAGR_3Y", "Avg_CAGR_5Y", "Avg_CAGR_7Y", "Avg_CAGR_10Y"]
                         if c in df_out.columns]
        if avg_cagr_cols:
            df_out["_min_avg_cagr"] = df_out[avg_cagr_cols].apply(
                lambda row: row[row > 0].min() if (row > 0).any() else np.nan, axis=1
            )
        else:
            fallback_cols = [c for c in ["3Y_CAGR", "5Y_CAGR", "7Y_CAGR", "10Y_CAGR"]
                             if c in df_out.columns]
            df_out["_min_avg_cagr"] = df_out[fallback_cols].apply(
                lambda row: row[row > 0].min() if (row > 0).any() else np.nan, axis=1
            )
        stt = [STT_HIT * pays_stt(str(t), str(n)) for t, n in
               zip(df_out["Fund Type"], df_out["Fund Name"])]
        df_out["Worst_Exp_Ret_%"] = (df_out["_min_avg_cagr"] - stt).round(4)
        df_out.drop(columns=["_min_avg_cagr"], inplace=True)

        n_10y = df_out["Combined_Ratio_10Y"].notna().sum()
        n_5y  = df_out["Combined_Ratio_5Y"].notna().sum()
        n_3y  = df_out["Combined_Ratio_3Y"].notna().sum()
        log.info(
            "Combined_Ratio computed: 10Y=%d  5Y=%d  3Y=%d  (of %d funds); sorted descending",
            n_10y, n_5y, n_3y, len(df_out),
        )

        # ── HANDOVER 2.5: measure risk_free_rate and write it back ────────
        # The through-the-cycle liquid-fund yield: average each liquid fund's
        # rolling 3Y CAGR across funds per calendar month, then take the
        # configured percentile of that monthly series.  Average first,
        # percentile second -- the orders are not interchangeable.
        try:
            if not args.keep_risk_free:
                _write_risk_free_rate(results, df_out)
        except Exception as _exc:                      # never abort the run
            log.warning("risk_free_rate not updated: %s", _exc)

        Path(args.output).parent.mkdir(parents=True, exist_ok=True)

        # ── Write rolling_data.json (raw series for chart popups) ─────────
        # Collect _rolling_series from results before stripping from df_out
        rolling_json: dict = {}
        for rec in results:
            fname = rec.get("Fund Name", "")
            series = rec.get("_rolling_series")
            if fname and series:
                rolling_json[fname] = series
        rolling_path = Path(args.output).parent / "rolling_data.json"
        try:
            with open(rolling_path, "w", encoding="utf-8") as _jf:
                json.dump(rolling_json, _jf, separators=(',', ':'))
            log.info("Rolling data saved -> %s (%d funds)",
                     rolling_path, len(rolling_json))
        except Exception as _je:
            log.warning("Could not write rolling_data.json: %s", _je)

        # Strip _rolling_series from df_out before CSV export
        if "_rolling_series" in df_out.columns:
            df_out = df_out.drop(columns=["_rolling_series"])

        flagged = df_out[df_out["NAV_Flags"].fillna("") != ""]
        for _, r in flagged.iterrows():
            log.warning("NAV  %-60s | %s", r["Fund Name"], r["NAV_Flags"])
        log.info("%d fund(s) with a large one-day move or a unit change; see "
                 "the NAV_Flags column", len(flagged))

        df_out.to_csv(args.output, index=False)
        log.info("Saved %d results -> %s", len(df_out), args.output)

    if errors:
        pd.DataFrame(errors).to_csv(error_file, index=False)
        log.warning("Saved %d errors -> %s", len(errors), error_file)

    log.info("Done.  Success: %d / %d  |  Failed: %d / %d",
             len(results), len(funds), len(errors), len(funds))


if __name__ == "__main__":
    # Logging is configured here rather than at import, so that importing this
    # module (monte_carlo does, for the debt-index table) has no side effects.
    configure_logging()
    main()