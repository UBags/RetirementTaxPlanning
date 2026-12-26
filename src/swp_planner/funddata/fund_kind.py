# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""fund_kind.py -- what a fund holds: equity, a mix, or debt.

AMFI's category says so for debt, equity, hybrid and solution schemes. Its
"Other Scheme" (index funds, ETFs, funds of funds in India or overseas) only
says how a fund is built, and there the name has to decide.
"""
from __future__ import annotations

import re

from swp_planner.core import forward_return
from swp_planner.fund_filters.maturity import maturity
from swp_planner.funddata.amfi_format import canonical_category

# The short names are those of hand-made fund lists; AMFI's own categories read
# "Equity Scheme - Large Cap Fund".
EQUITY_TYPES   = {"equity", "growth", "elss"}
HYBRID_TYPES   = {
    "hybrid", "dynamic asset allocation", "multi asset allocation",
    "aggressive hybrid", "conservative hybrid",
    "retirement solutions", "equity savings", "arbitrage",
}
_DEBT_NAME = re.compile(
    r"\b(sdl|g-?sec|gilt|bond|debt|crisil|ibx|aaa|t-?bill|treasury|liquid"
    r"|overnight|money market|income|duration|1d rate|gold|silver)", re.I)
_HYBRID_NAME = re.compile(
    r"hybrid|asset allocat|multi[- ]?asset|balanced|conservative|moderate"
    r"|aggressive|retirement|arbitrage", re.I)
#: "Global Equity Income" pays out dividends; it does not hold debt
_EQUITY_NAME = re.compile(r"\b(equity|equities|dividend|stocks?)\b", re.I)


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
        mixed = _HYBRID_NAME.search(text)
        if _EQUITY_NAME.search(fund_name) and not mixed:
            return "equity"
        if _DEBT_NAME.search(text) or maturity(fund_name):
            return "debt"
        return "hybrid" if mixed else "equity"
    return "debt"


def true_type(fund_type: str, fund_name: str) -> str:
    """The AMFI type, except that index funds and ETFs which hold debt or metal
    say so. AMFI has one type for all of them, and tax, the least share of
    equity and the credit check go by what they hold."""
    t = " ".join(str(fund_type or "").lower().split())
    if "index fund" not in t and "other etf" not in t or "debt scheme" in t:
        return fund_type
    if re.search(r"\b(gold|silver)\b", str(fund_name), re.I):
        return "Other Scheme - Gold and Silver"
    if _DEBT_NAME.search(str(fund_name)) and not _EQUITY_NAME.search(
            str(fund_name)):
        return "Debt Scheme - Index Funds"
    return fund_type


def forward_model(fund_type: str, fund_name: str) -> str:
    """Debt funds follow the rate cycle; the rest grow. Gold and silver are on
    the debt benchmark for want of a better one, but have no rate cycle."""
    kind = benchmark_kind(fund_type, fund_name)
    if kind != "debt":
        return kind
    metal = re.search(r"\b(gold|silver)\b", f"{fund_type} {fund_name}", re.I)
    return forward_return.HYBRID if metal else forward_return.CYCLE


def model_of_row(row: dict) -> str:
    """The Forward_Model of a Fund_Metrics_Output.csv row, "" if the file has
    none. Worked out afresh, so that a file made before a correction to the
    rules above need not be fetched again."""
    had = str(row.get("Forward_Model") or "").strip()
    if had in ("", "nan"):
        return ""
    return forward_model(str(row.get("Fund Type") or ""),
                         str(row.get("Fund Name") or ""))
