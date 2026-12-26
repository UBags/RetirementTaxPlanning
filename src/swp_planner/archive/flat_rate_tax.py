# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Tax on long-term gains alone, one kind at a time, with cess.

core/tax_rules.py works out a whole year at once: taken one by one, the two
HUF functions each use the same nil slab.
"""
from __future__ import annotations

from swp_planner.core.models import EquityTaxChunk, TaxChunk
from swp_planner.core.tax_rules import CESS, nil_slab_upper


def compute_ltcg_individual(gains: float, eq_chunk: EquityTaxChunk) -> float:
    if gains <= 0 or eq_chunk is None:
        return 0.0
    taxable = max(0.0, gains - eq_chunk.exempt_limit)
    return taxable * eq_chunk.tax_rate * (1 + CESS)


def compute_ltcg_other_individual(gains: float, oc) -> float:
    """Tax on 'other' fund LTCG (Gold ETF, International ETF, etc.)
    12.5% flat — NO exemption, NO indexation."""
    if oc is None or gains <= 0:
        return 0.0
    return gains * oc.tax_rate * (1 + CESS)


def compute_ltcg_huf(equity_gains: float, eq_chunk: EquityTaxChunk,
                     debt_income: float, debt_chunk: TaxChunk) -> float:
    if equity_gains <= 0 or eq_chunk is None or debt_chunk is None:
        return 0.0
    nil_upper = nil_slab_upper(debt_chunk)
    unused_basic = max(0.0, nil_upper - debt_income)
    taxable = max(0.0, equity_gains - eq_chunk.exempt_limit - unused_basic)
    return taxable * eq_chunk.tax_rate * (1 + CESS)


def compute_ltcg_other_huf(other_gains: float, oc,
                           debt_income: float, debt_chunk: TaxChunk) -> float:
    """HUF 'other' fund LTCG: 12.5% flat, no exemption.
    Can still absorb unused basic exemption from debt slab."""
    if oc is None or other_gains <= 0 or debt_chunk is None:
        return 0.0
    nil_upper = nil_slab_upper(debt_chunk)
    unused_basic = max(0.0, nil_upper - debt_income)
    taxable = max(0.0, other_gains - unused_basic)
    return taxable * oc.tax_rate * (1 + CESS)
