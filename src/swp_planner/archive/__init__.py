# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Code that the app no longer uses, but that works and may serve elsewhere.

Unlike the top-level archive/ folder, which keeps superseded code to be read,
this is a package: it can be imported, is linted, and keeps its tests. Nothing
outside it may depend on it (tests/test_archive.py).

net_cash_solver
    The least gross withdrawal that leaves a given amount in hand. The planner
    solves all years at once instead: core/net_income_plan.py.

tax_allocator
    How to share one year's cash between the two purses, and where in it the
    marginal rate changes. Never used by the app.

flat_rate_tax
    Tax on long-term gains, one kind at a time. core/tax_rules.py has the tax
    of a whole year.

nav_by_code
    The daily NAVs of a scheme from mfapi.in or the AMFI portal. The simulation
    has the Nifty 50 built in instead, and the app its own NAV database.
"""
