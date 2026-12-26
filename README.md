# SWP Financial Planner

> **Copyright © 2025 Uddipan Bagchi. All rights reserved.**
> See `LICENSE` in the project root for license information.

A comprehensive retirement-income planning application for Indian investors. It models a 30-year Systematic Withdrawal Plan (SWP) for a **Personal + HUF (Hindu Undivided Family)** dual-entity structure, with tax-optimal fund selection, multi-period portfolio rebalancing via a glide path, Monte Carlo stress testing, and a full PySide6 GUI.

![Main window after Run Calculations: 30-year combined annual summary for Personal and HUF, with the end-of-plan totals strip](docs/images/02_annual_summary.png)

<sub>Screenshots use the synthetic golden test plan (`tests/golden/golden_projects.py`): illustrative figures and generalised fund names, not a real portfolio. Regenerate with `QT_QPA_PLATFORM=offscreen python3 scripts/make_readme_screenshots.py`.</sub>

---

## Table of Contents

1. [High-Level Architecture](#high-level-architecture)
2. [Repository Layout](#repository-layout) · [Module Overview](#module-overview)
3. [Data Flow Diagram](#data-flow-diagram)
4. [Core Data Models (Class Diagram)](#core-data-models-class-diagram)
5. [Portfolio Optimisation Logic](#portfolio-optimisation-logic)
6. [Simulation Engine Logic](#simulation-engine-logic)
7. [Tax Logic](#tax-logic)
8. [Glide Path & Rebalancing](#glide-path--rebalancing)
9. [Monte Carlo Analysis](#monte-carlo-analysis)
10. [Output File Formats](#output-file-formats)
11. [Input File Format: Fund_Metrics_Output.csv](#input-file-format-fund_metrics_outputcsv)
12. [Project Save File Format (.swp.json)](#project-save-file-format-swpjson)
13. [Configuration File](#configuration-file)
14. [Prerequisites & Installation](#prerequisites--installation)
15. [Steps to Execute the Program](#steps-to-execute-the-program)
16. [CLI: allocate_funds.py](#cli-allocate_fundspy)
17. [CLI: get_funds_data.py](#cli-get_funds_datapy)
18. [GUI Walkthrough](#gui-walkthrough)

---

## High-Level Architecture

<img src="docs/diagrams/01-architecture.png" width="560" alt="High-level architecture: data sources, optimiser, simulation, presentation and persistence layers">

---

## Repository Layout

```
RetirementTaxPlanning/
├── run.py                    # GUI launcher shim (no install needed)
├── pyproject.toml            # package metadata; `pip install -e .`
├── config/RetirementTaxPlanning.configuration
├── src/swp_planner/
│   ├── __main__.py           # python -m swp_planner
│   ├── paths.py              # every on-disk location, in one place
│   ├── config/               # configuration, chunk_defaults
│   ├── core/                 # models, engine, tax/transition/plan logic
│   ├── optimiser/            # allocate_funds, optimization_report
│   ├── simulation/           # monte_carlo, percentile_metrics, nav_feed
│   ├── funddata/             # NAV/AMFI download + metrics CLIs
│   ├── gui/                  # app (launcher), main window, dialogs, charts
│   ├── fund_filters/  ingest/  lookup/  data_synthesizer/
├── scripts/                  # operational CLIs, probes, refresh.sh
├── tests/                    # pytest suite; tests/golden = frozen snapshots
├── db/                       # PostgreSQL schema DDL
├── docs/                     # current design docs; docs/archive/ = superseded versions
├── archive/                  # superseded code kept for reference
├── data/                     # UNTRACKED inputs, caches, logs (see data/README.md)
└── outputs/<user>/           # UNTRACKED per-user GUI output
```

---

## Module Overview

Paths are relative to `src/swp_planner/`.

| File | Role |
|---|---|
| `gui/app.py` | Entry point. Prompts for username, creates `outputs/<user>/`, launches `MainWindow`. |
| `gui/main.py` | PySide6 `MainWindow`. Hosts 4 scenario tabs, all dialogs, calculation orchestration. |
| `core/models.py` | All dataclasses: `AppState`, `FundEntry`, `AllocationChunk`, `GlidePath`, `TaxChunk`, `MonthlyRow`, `YearSummary`, etc. Also: `AppState.from_dict()` / `to_dict()` for JSON persistence. |
| `core/tax_rules.py` | The tax of a year: one calculation for the plan and for the record of investments. |
| `core/engine.py` | 30-year monthly SWP simulation (per-fund FIFO lot tracking, rebalancing, tax, harvesting). Also `optimize_withdrawal_split()`. |
| `optimiser/allocate_funds.py` | Portfolio optimiser: loads `Fund_Metrics_Output.csv`, runs MILP (PuLP) + SLSQP (SciPy), multi-pass aim/track/frontier-walk strategies, sticky-portfolio Mode A & B. |
| `core/glide_path.py` | Builds the year-by-year weight schedule (`GlidePath`) from chunk `target_weights`, with linear interpolation across transition windows. |
| `simulation/monte_carlo.py` | Sequence-of-returns stress test: Historical Block Bootstrap (preferred) or Log-Normal, with optional credit crises. Produces `MCResults` with fan-chart percentile bands and how often income is not met. |
| `config/configuration.py` | Singleton config reader for `config/RetirementTaxPlanning.configuration`. |
| `paths.py` | Project root, `config/`, `data/` sub-folders and `outputs/`; all default paths resolve here. |
| `funddata/get_funds_data.py` | Downloads NAV history from mfapi.in / AMFI; computes rolling CAGR, Sharpe, Sortino, Calmar, Max-DD, Alpha, Beta, Treynor; writes `Fund_Metrics_Output.csv`. |
| `funddata/fetch_amfi_aum.py` | Fetches AMFI AUM data and adds `Fund Size` column to metrics CSV. |
| `funddata/get_amfi_fund_schemes_names.py` | Utility: downloads AMFI master scheme list. |
| `funddata/reclassify_legacy_funds.py` | Utility: reclassifies fund types in saved project JSON. |
| `gui/chunk_editor.py` | Reusable PySide6 widget for editing year-range chunk tables. |
| `gui/dialogs.py` | Various input dialogs (funds, requirements, income, splits, returns, sensitivity). |
| `gui/book_dialog.py` | Record of Investments: orders to carry out, transactions and holdings. |
| `gui/schedule_dialog.py` | Investment Schedule: the money that goes in, and the other income from then on. |
| `funddata/fund_kind.py` | Whether a fund is equity, a mix or debt: from AMFI's category, and from the name where the category does not say. |
| `optimiser/lowest_return.py` | The lowest Min Ret% with which the plan meets the income requirement. |
| `optimiser/best_mix.py` | The least-risk mix for a return, for all periods together (PuLP). |
| `core/inflow_allocator.py` | Which funds to buy when new money arrives, given what is held (a MILP). |
| `gui/fund_dialog.py` | "View Fund Selection & Allocation" dialog (portfolio stats, fund-level CAGR table). |
| `gui/chart_dialog.py` | Non-modal chart windows: Corpus/Cash bar charts, Sensitivity Analysis, Monte Carlo fan charts. |
| `optimiser/optimization_report.py` | Post-optimisation multi-tab report: Glide Path Summary, Fund Selection, Tax Attribution, Robustness. |
| `gui/tax_dialog.py` | Tax rules editor (slab tables for debt/equity, Personal + HUF). |

---

## Data Flow Diagram

<img src="docs/diagrams/02-data-flow.png" alt="End-to-end data flow from fund data acquisition through optimisation, simulation, post-processing and output files">
<sub>Click the diagram to open it full size.</sub>


---

## Core Data Models (Class Diagram)

<img src="docs/diagrams/03-data-models.png" alt="Class diagram of the core data models: AppState and its chunk, fund, tax and result types">
<sub>Click the diagram to open it full size.</sub>


---

## Portfolio Optimisation Logic

The optimiser lives in `optimiser/allocate_funds.py`. The app always uses Mode B. Mode A remains in the code but is no longer offered in the app.

### Mode A — Singular (Buy-and-Hold)

<img src="docs/diagrams/04-optimiser-mode-a.png" width="300" alt="Mode A singular allocation: merged strictest constraints, one MILP aim pass, flat glide path">

### Mode B — Chunked Sticky (Default)

<img src="docs/diagrams/05-optimiser-mode-b.png" width="520" alt="Mode B chunked sticky allocation: candidate generation strategies, cross-chunk scoring, track pass, interpolated glide path">

### Optimiser Constraint Hierarchy

The solver uses a **six-step relaxation ladder** — it only relaxes constraints if infeasible at the previous step:

| Step | Constraint relaxed |
|---|---|
| 0 | All constraints tight |
| 1 | Remove per-type cap |
| 2 | Relax `max_dd` |
| 3 | Relax `max_std_dev` |
| 4 | Lower `min_return` |
| 5 | Raise `max_per_fund` |

`min_per_fund` is enforced via **iterative pruning** at every step and is never relaxed.

### Fund Scoring Metrics

| Derived column | Definition |
|---|---|
| `adj_ret` | The average yearly return that Run Calculations gives the fund over the plan; for metrics files without `Forward_Model`, `min(Avg_CAGR_3Y … 10Y)` |
| `adj_std` | `max(Std_Dev_3Y, 5Y, 10Y)` — the largest of the latest figures. What the limits are on, and what the report, the allocation file and View Fund Selection show |
| `adj_dd` | `min(Max_DD_3Y, 5Y, 10Y)` — the same for the worst fall |
| `ever_std`, `ever_dd` | `max(Max_Std_Dev_3Y … 10Y)` and the deepest `Worst_Max_DD_3Y … 10Y` — the worst in any rolling window. The report lists funds that were much worse in the past |
| `adj_quality` | `Combined_Ratio` (prefer 5Y → 10Y → 3Y) = `√(Sortino × Calmar)` |

---

## Simulation Engine Logic

`engine.py → Engine.run()` loops over 360 months (30 FYs × 12 months). Each entity (Personal, HUF) maintains **per-fund FIFO lot buckets**.

<img src="docs/diagrams/06-engine-month-loop.png" width="420" alt="Engine month loop: growth, withdrawal waterfall, FIFO gains, LTCG harvest, rebalancing, HUF top-up, yearly summaries">

### Withdrawal Waterfall

At each SWP month, the engine withdraws from funds in this priority order:

1. Funds most **overweight** vs. target (drift correction)
2. Within the same drift tier: funds with the **highest individual expected return** (sell the richest first)
3. Respects category allocation (debt/equity/other ratios)

---

### Return in the Years Ahead

Used for funds whose metrics hold a `Forward_Model` (any fetch since December 2026); see `core/forward_return.py`. Hover over a fund's name in the fund list to see its curve.

- **Debt funds**: the 36-month rolling return goes on as a sine curve. The latest major low and the high after it are half a wave. From today's value it falls to that low, rises to low + 5/6 × (high − low), and repeats. Each month of the plan grows the fund at the curve's value in that month. Point at a fund in the allocation window to see the curve.
- **Equity and hybrid funds**: the lowest of the return since inception and the average 5, 7 and 10-year rolling returns, at most 12% (equity) or 10% (hybrid, gold, silver); the excess of the last three years over that is given back over the next five; then 90% of that or of the fund's usual figure, whichever is lower.

### Weekly Fund Metrics

While the app is open it keeps `data/funds/Fund_Metrics_Output.csv` fresh by itself: every Monday, or at the next start if a Monday was missed. A background job (`funddata/weekly_metrics.py`) fills the NAV tables forward, works out every fund and swaps the files in only when it has succeeded. Your funds then take the new figures; the bottom right of the window shows their date, with a light that blinks red during a refresh, turns green when it is done and stays red if the last one failed. The file holds the 36-month figure for each weightage from 0.20 to 0.80 (`Low_High_3Y_0.20` ...). The log is `data/logs/weekly_metrics.log`. `Latest_NAV` in the file turns amounts into units in the result tables.

## Tax Logic

The plan and the Record of Investments use the same rules (`core/tax_rules.py`): short-term equity at 20%, the 87A limit on the whole income with gains, and losses that lapse after eight years. In the plan's first tax year, income from before it began counts for the rate and the rebate, but the tax on it is not charged to the plan.

The engine computes tax annually in April (India FY end). Tax is calculated separately for **Personal** and **HUF** entities.

<img src="docs/images/05_tax_rules.png" width="720" alt="Tax Rules dialog: time chunks with 87A limits on the left, slab table for the selected chunk on the right">

*My Plan → Tax Rules (Individual & HUF): slab tables are defined per block of years (here years 1–5), separately for Personal and HUF debt and equity.*

<img src="docs/diagrams/07-tax-logic.png" alt="Tax computation per entity: slab tax, equity LTCG with exemption, rebalancing tax and tax saved">

**Tax-Optimal HUF–Personal Split Optimizer** (`optimize_withdrawal_split`, the **Minimise taxes** box): tries drawing more from the HUF year by year, and drawing an even ration of what the HUF holds over the years left. It solves the plan again after each, so the cash requirement is still met, and keeps whichever run pays the least tax, the plan without it included.

Not in the engine yet: opening new folios and selling into them to reset the purchase price of debt funds. That exists only in the research model `scripts/swp_dp_model.py`. `folio_cohort_threshold` opens folios for new money but changes little without it.

---

## Glide Path & Rebalancing

<img src="docs/diagrams/08-glide-path.png" alt="Glide path construction from allocation chunks and spread years, consumed by the engine each year">

The transition window of `spread_years` is **centred on the chunk boundary**. Because monthly SWP naturally sells overweighted funds first, the glide path rebalancing is mostly accomplished by the normal withdrawal flow — only residual imbalances require explicit sell/buy operations.

---

## Monte Carlo Analysis

![Monte Carlo fan chart: P5–P95 and P25–P75 bands, median and deterministic base case over 30 financial years](docs/images/04_monte_carlo.png)

*2,000 block-bootstrap paths of the total corpus. The header strip gives σ, the per-period return floors, how often income is not met and the median and P5 final corpus; the View selector also offers a net-cash fan chart, income not met by year, sample sequence-of-returns paths and summary statistics.*

<img src="docs/diagrams/09-monte-carlo.png" width="380" alt="Monte Carlo flow: bootstrap or log-normal returns, 360-month paths, MCResults and chart views">

**Blended portfolio return** for each simulated year:

```
r = r_plan + w_equity × k_equity × (Nifty 50 − its average)
           + w_debt   × k_debt   × (debt index − its average)
```

- `w` is what the plan holds in that very year; gold, hybrid and foreign funds count as equity. `k` is how much the funds held move compared with the index (standard deviations).
- Both indices are taken from the same financial years, March to March, in blocks of consecutive years. Both are part of the program; nothing is downloaded.
- Without volatility the simulation gives the plan itself, including the short first year and money that comes in later.
- **Credit crises**: with a chance you set (5% a year), debt funds other than gilt and overnight lose a further share of their value (5%). These two figures are assumptions, not estimates.
- A simulation fails when the income of a year is not met, even after one purse has helped the other. *Nothing left* is shown separately.

---

## Output File Formats

All outputs are written to `<project_root>/outputs/<user_name>/`.

### `*_Personal_Monthly.csv` / `*_HUF_Monthly.csv`
349 rows (months 1–349 of the 30-year plan), 21–23 columns.

| Column | Description |
|---|---|
| `Month#` | Sequential month number (1–349) |
| `Cal Month` | Calendar month label (e.g., `Apr-2025`) |
| `FY Year` | Financial year index (1–30) |
| `Corpus Debt/Eq/Other Start` | Corpus at start of month (₹ lakhs) |
| `WD Debt/Equity/Other/Total` | Gross withdrawal this month |
| `Principal Debt/Equity/Other` | Principal component of withdrawal |
| `Gain Debt/Equity/Other` | Gain component of withdrawal (taxable) |
| `Reinvested`, `Reinvested In` | The part of the sales that went back into funds, and which funds |
| `Net from Sales` | Sold less reinvested: the cash that left the funds |
| `Actions` | What to buy and sell, and in which account |
| `Ind Tax Paid (Apr)` | Tax paid in April (FY-end settlement) |
| `FD Tax Benchmark` | Equivalent tax if invested in FD |
| `Corpus Debt/Eq/Other End` | Corpus at end of month |
| `Invested Personal` | Money from the investment schedule that goes in this month |

### `*_Personal_Monthly_FundDetail.csv` / `*_HUF_Monthly_FundDetail.csv`
3822 / 1626 rows (months × funds). Per-fund breakdown.

| Column | Description |
|---|---|
| `Month#`, `Cal Month`, `FY Year` | Time identifiers |
| `Fund Name` | Fund name |
| `Fund Type` | `debt` / `equity` / `other` |
| `Corpus Start` | Fund corpus at start of month |
| `Withdrawal` | Amount withdrawn from this fund |
| `Principal` | Principal component of withdrawal |
| `Gain` | Gain component |
| `Corpus End` | Fund corpus at end of month |

### `*_Personal_Annual_Summary.csv` / `*_HUF_Annual_Summary.csv` / `*_Combined_Annual_Summary.csv`
One row per financial year, amounts in ₹ lakhs. The first two hold one purse
each. The combined file puts the group in front of the name, as in `HUF: Tax`.

| Column | Description |
|---|---|
| `FY Year` | Financial year index, from 1 |
| `Corpus Debt/Equity/Other` | Year-end corpus by category |
| `Debt/Equity/Other Sold`, `Tax on … Sold` | Units sold in the year and the tax on them |
| `Reinvested`, `Reinvested In` | The part of the sales that went back into funds, and which funds. Not in the combined file |
| `Net from Sales` | Sold less reinvested: the cash that left the funds. Not in the combined file |
| `Actions` | What to buy and sell in the year, and in which account. Not in the combined file |
| `Tax` | All income tax of that purse for the year |
| `Net Cash` | Spendable cash after tax, other income included. In the combined file: `Fund Withdrawals` + `Other Income` - `Total Tax Paid` = `Total` |
| `Other Non-taxable Income`, `Other Taxable Income` | Income besides the funds, as received. Personal in the combined file; the HUF's own are among its columns |
| `Total Personal Taxable Income: …` | Gains by category, and their total with other taxable income after standard deductions |
| `Total Tax Paid` | Personal + HUF tax |
| `FD Tax Benchmark` | Tax if the purse had kept its money in FDs: each amount from the month it is invested. Each at its own slabs, on top of its other income. The combined file also has the total |
| `Tax Saved` | Benchmark less the tax paid, if positive, for the same purse |

### `*_Actions.csv`
One row for each thing to do, both purses, in order of time: month, purse, action (`Open account`, `Buy`, `Sell`, `Reinvest`), fund, account, units and amount in ₹ lakhs. `Buy` is new money; `Reinvest` is paid for by sales. The `Actions` column of the monthly and annual tables shows the same.

**My Plan → Accounts per Fund** sets how many accounts a fund may be held in: 1 (the default), 2 or 3. More than one can lower tax, because units are sold oldest first within each account: money reinvested in a second account can be drawn on before the older, dearer units in the first. It also means more trades, and often a smaller final corpus, because the plan stays closer to its target mix. `folio_names` in the configuration names the accounts.

### `*.option1.results.json.gz` to `*.option4.results.json.gz`
The last cash flows of each option, next to the project file. Opening the project shows them again; if anything has changed since, the line next to **Minimise taxes** says so. Safe to delete.

### `Fund_Metrics_Output.csv`
742 rows (one per fund), 60 columns. Key columns:

| Column | Description |
|---|---|
| `Fund Type` | AMFI regulatory sub-category |
| `Fund Name` | Fund full name |
| `Fund Size` | AUM (₹ crores) |
| `AMFI Code` | Scheme code |
| `Worst_Exp_Ret_%` | Min historical rolling CAGR (conservative return) |
| `Std_Dev_XY` | Annualised std dev over X-year period |
| `Sharpe_XY` | Sharpe ratio |
| `Sortino_XY` | Sortino ratio |
| `Max_DD_XY` | Maximum drawdown |
| `Calmar_XY` | Calmar ratio |
| `Avg_CAGR_XY` | Mean of rolling XY-year CAGRs |
| `Min_CAGR_XY` | Minimum rolling XY-year CAGR |
| `Max_Std_Dev_XY` | Maximum std dev in any rolling XY window |
| `Worst_Max_DD_XY` | Worst drawdown in any rolling XY window |
| `Combined_Ratio_XY` | `√(Sortino × Calmar)` |
| `Alpha_10Y`, `Beta_10Y`, `Treynor_10Y` | Equity funds vs Nifty 50, hybrids vs 65% Nifty + 35% debt index, debt funds vs the debt index |
| `History_Months` | Number of months of NAV history |
| `1Y_CAGR` … `10Y_CAGR` | Point-in-time CAGRs |

---

## Input File Format: Fund_Metrics_Output.csv

This file is the **primary input** to the optimiser. It is generated by `get_funds_data.py` (see [CLI: get_funds_data.py](#cli-get_funds_datapy)).

The GUI reads it from `outputs/<user>/`. The command-line allocator defaults to `data/funds/Fund_Metrics_Output.csv` (the `allocator_default_input` configuration key, relative to the project root).

---

## Project Save File Format (.swp.json)

The application saves and loads the entire `AppState` as a JSON file (`*.swp.json`). Top-level keys:

```json
{
  "investment_date": "2025-04-01",
  "funds": [ { "name": "...", "fund_type": "debt", "allocation": 35.0, ... } ],
  "allocation_chunks": [
    {
      "year_from": 1, "year_to": 10,
      "funds": [...],
      "target_weights": { "Fund Name": 0.07, ... },
      "min_return": 0.0685,
      "max_std_dev": 0.0099,
      "max_dd": 0.0075,
      "max_per_fund": 0.08,
      "min_per_fund": 0.02,
      "min_equity_frac": 0.0
    }
  ],
  "individual_debt_chunks": [ { "year_from": 1, "year_to": 30, "slabs": [...] } ],
  "individual_equity_chunks": [ { "year_from": 1, "year_to": 30, "tax_rate": 0.125, "exempt_limit": 1.25 } ],
  "huf_debt_chunks": [...],
  "huf_equity_chunks": [...],
  "return_chunks": [ { "year_from": 1, "year_to": 30, "annual_return": 0.075 } ],
  "annual_requirements": { "1": 12.0, "2": 12.5, ... },
  "schedule_only": true,
  "huf_income": { ... },
  "windfalls": [ { "year": 2031, "month": 4, "amount": 20.0, "target": "personal" } ],
  "income_changes": [ { "year": 2031, "month": 4, "personal": { "taxable_interest": 2.0 }, "huf": {} } ],
  "huf_withdrawal_chunks": [ { "year_from": 1, "year_to": 30, "annual_withdrawal": 6.0 } ],
  "allocation_mode": "chunked_sticky",
  "rebalance_spread_years": 4
}
```

---

## Configuration File

`config/RetirementTaxPlanning.configuration` — plain `key = value` properties file.

Key parameters (auto-cast to int/float/bool):

| Key | Example | Description |
|---|---|---|
| `cess_rate` | `0.04` | Health & Education Cess (4%) |
| `equity_ltcg_rate` | `0.125` | Equity LTCG flat rate |
| `other_ltcg_rate` | `0.125` | Other (Debt post-2023) LTCG flat rate |
| `stcg_holding_months` | `12` | Holding period threshold for STCG vs LTCG |
| `exit_load_rate` | `0.01` | Exit load for STCG redemptions |
| `drift_cap_personal` | `0.0015` | Max weight drift before forced rebalance (Personal) |
| `drift_cap_huf` | `0.005` | Max weight drift before forced rebalance (HUF) |
| `max_simulation_years` | `30` | Number of FYs to simulate |
| `allocator_default_input` | `data/funds/Fund_Metrics_Output.csv` | Default fund metrics file (relative to project root) |
| `allocator_default_output` | `outputs/allocation_result.csv` | Default allocator output (relative to project root) |

---

## Prerequisites & Installation

**Python:** 3.10 or later

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt     # or requirements.txt without the test tools
pip install -e . --no-deps              # makes `swp_planner` importable everywhere
```

`pip install -e .` is optional: `python run.py`, the scripts and the test suite
all add `src/` to the path themselves. In PyCharm, mark `src/` as a Sources Root.

Moving an existing checkout to this layout: after `git pull`, run
`python3 scripts/migrate_local_layout.py` (dry run) and then with `--apply`
to move untracked inputs, caches and `<user>/` folders into `data/` and `outputs/`.

**Verify dependencies:**
```bash
python -c "import PySide6, matplotlib, pandas, numpy, scipy, pulp; print('OK')"
```

---

## Steps to Execute the Program

### 1. Generate Fund Metrics (one-time / periodic refresh)

```bash
python -m swp_planner.funddata.get_funds_data
```

This fetches NAV history from mfapi.in for all AMFI-listed funds, computes all 60 metrics, and writes `data/funds/Fund_Metrics_Output.csv` (input: `data/funds/Fund Details.csv`, or every fund in the database with `--input db`, which is what the app does). This can take **20–60 minutes** depending on network speed.

The app plans from its own copy, `outputs/<user>/Fund_Metrics_Output.csv`. **Allocation → Allocate Capital** shows that copy's date and offers the `data/funds` file when it is newer.

Two optional lines in `config/RetirementTaxPlanning.configuration` change which funds it picks. Both are off if absent; the file as supplied sets `min_credit_score` and, below, `yearly_harvest`:

```
# prefer debt and hybrid funds with a high Sharpe for their category
category_quality = true
# leave out funds whose debt scores lower, or is unrated (needs the database)
min_credit_score = 65
```

A third optional line changes how the plan is sold, not which funds it holds:

```
# each March, sell and rebuy up to the tax-free limit
yearly_harvest = true
```

Each March both purses sell what is over its target weight, then other units held over 12 months, until the year's tax-free limit is used, and buy the funds that are under target. Withdrawals then come from the units with the least gain. Equity funds are sold down to their target even where that is taxed, but no faster than keeps total income inside the tax-free limit. The **Sold** columns of the result tables include these sales; point at a figure to see the funds and units. **Save CSVs** lists the trades in `<name>_Opt<n>_March_Trades.csv`. It pays only in years when income leaves some of the limit unused. Exit loads and gains on equity held under 12 months are not modelled. Check the s.87A treatment with a tax adviser.

Optionally add AUM data:
```bash
python -m swp_planner.funddata.fetch_amfi_aum
```

### 2. Launch the GUI

```bash
python -m swp_planner      # after pip install -e .
python run.py              # equivalent, from the project root
```

At the welcome dialog, pick a name from the list to open the project saved last for it, or choose **Add a new name...** (e.g., `Uddi`). All outputs are written to `<project_root>/outputs/Uddi/`.

<img src="docs/images/01_welcome.png" width="420" alt="Welcome dialog with a list of names and the saved project that will open">

### 3. Typical GUI Workflow

<img src="docs/diagrams/10-gui-workflow.png" width="260" alt="Typical GUI workflow from opening the app to saving the project">

### 4. Command-Line Allocator (single chunk)

```bash
python -m swp_planner.optimiser.allocate_funds \
  --input data/funds/Fund_Metrics_Output.csv \
  --total 500 \
  --min-return 6.85 \
  --max-std-dev 0.99 \
  --max-dd 0.75 \
  --min-history 5 \
  --max-per-fund 7.0 \
  --max-per-type 20.0 \
  --min-per-fund 1.0 \
  --max-fund-std 2.0 \
  --max-fund-dd 2.25 \
  --max-per-amc 16.0 \
  --output allocation_output.csv
```

Or interactively (no arguments):
```bash
python -m swp_planner.optimiser.allocate_funds
```

### 5. Command-Line Allocator (multi-chunk / sticky portfolio)

```bash
python -m swp_planner.optimiser.allocate_funds \
  --input data/funds/Fund_Metrics_Output.csv \
  --chunks-file chunks_config.json \
  --output-dir ./my_allocation/ \
  --mode coarse \
  --frontier-walk
```

Where `chunks_config.json` is an array of chunk objects:
```json
[
  {
    "year_from": 1, "year_to": 10,
    "total": 500,
    "min_return": 6.85, "max_std_dev": 0.99, "max_dd": 0.75,
    "min_history": 5, "max_per_fund": 7.0, "max_per_type": 20.0,
    "min_per_fund": 1.0, "max_fund_std": 2.0, "max_fund_dd": 2.25,
    "max_per_amc": 16.0
  },
  {
    "year_from": 11, "year_to": 20,
    "total": 500,
    "min_return": 6.50, "max_std_dev": 1.20, "max_dd": 1.00,
    ...
  }
]
```

All numeric constraint values in the JSON are in **percentage points** (e.g., `6.85` for 6.85%), not fractions.

---

## CLI: allocate_funds.py

```
usage: python -m swp_planner.optimiser.allocate_funds [-h] [--input INPUT] [--total TOTAL]
                                                      [--chunks-file CHUNKS_FILE] [--output-dir OUTPUT_DIR]
                                                      [--mode {coarse,fine}]
                                                      [--frontier-walk] [--pulp-commonality]
                                                      [--pulp-max-portfolios N] [--pulp-max-std PCT]
                                                      [--risk-ref {portfolio,pct75}]
                                                      [--output OUTPUT]
                                                      [--min-return PCT] [--max-std-dev PCT] [--max-dd PCT]
                                                      [--min-history YRS] [--max-per-fund PCT]
                                                      [--max-per-type PCT] [--min-per-fund PCT]
                                                      [--max-fund-std PCT] [--max-fund-dd PCT]
                                                      [--max-per-amc PCT]
```

**Multi-chunk outputs** (in `--output-dir`):
- `chunk_01.csv`, `chunk_02.csv`, … — per-chunk allocation tables
- `summary.csv` — cross-chunk fund commonality summary
- `portfolio_viz.html` — interactive HTML visualisation of all chunks

**Single-chunk output** (`--output`):
- `allocation_output.csv` — fund allocations with portfolio summary row

---

## CLI: get_funds_data.py

```bash
python -m swp_planner.funddata.get_funds_data [--input CSV] [--output OUTPUT_CSV] [--workers N]
```

Downloads NAV history from `https://api.mfapi.in/mf/{scheme_code}` for all active AMFI schemes, computes rolling metrics, and writes `Fund_Metrics_Output.csv`.

Key metrics computed per fund per time window (3Y, 5Y, 7Y, 10Y):

- **CAGR**: Point-in-time and rolling average/minimum
- **Std Dev**: Annualised from monthly returns (rolling max)
- **Sharpe**: `(CAGR - rf) / std_dev` where `rf` = 6% (repo rate proxy)
- **Sortino**: `(CAGR - rf) / downside_std`
- **Max Drawdown**: Peak-to-trough from NAV series (rolling worst)
- **Calmar**: `CAGR / |Max_DD|`
- **Combined Ratio**: `√(Sortino × Calmar)` — quality composite
- **Alpha, Beta, Treynor**: vs. the Nifty 50 for equity funds, 65% Nifty 50 + 35% Nifty Composite Debt for hybrids, and Nifty Composite Debt for debt funds

---

## GUI Walkthrough

The main window (`main.py → MainWindow`) has **4 scenario tabs** — each scenario is an independent `AppState`. Shared fields (tax rules, requirements, income) are synchronised across scenarios.

The numbered menus follow the order in which a plan is built. **Advanced** is not needed for a normal plan. The menus as they were before this layout are at the tag `v0.10.0`.

| Dialog / Section | Access | Purpose |
|---|---|---|
| **Plan Period** | 1. My Plan | Start month and length of the plan |
| **Annual Income Requirement** | 1. My Plan | The cash needed in each FY, after tax. Other income counts towards it, and the plan withdraws the rest |
| **Investment Schedule** | 1. My Plan | All the money of the plan, which starts with none: a row for each amount, with month, year and whether it is yours or the HUF's. **Repeat Above Row** copies a row to the next month; **Many Times** does so as often as you like. The **Other Income** button of a row sets salary, pension, rent, interest and so on from that month; until then a row carries on from the one before, and before the first there is none. An amount with growth goes up every 12 months from the month it was entered, and a later row that leaves it alone does not move that date. A row with an amount of 0 changes the income alone. The money of the first month buys the first period's funds in the shares allocated; later amounts are placed by `core/inflow_allocator.py`. Opening a project from before this turns its starting corpus and income into a first row |
| **HUF Withdrawals** | 1. My Plan | HUF scheduled withdrawal chunks |
| **Tax Rules** | 1. My Plan | Edit slab tables for debt/equity, Personal + HUF |
| **FD Rates** | 1. My Plan | FD rates used for the tax comparison |
| **Accounts per Fund** | 1. My Plan | 1, 2 or 3 accounts for each fund, for all four options; see `*_Actions.csv` |
| **Use conservative returns derived from 36-month rolling window with … weightage for minima** | 1. My Plan | A checkbox and a number from 0.2 to 0.8 in steps of 0.05 (0.5 to begin with), which take effect on leaving the menu. Adds one more candidate to each fund's expected return, which is always the lowest candidate: weightage × the first major low of its 36-month rolling return + (1 − weightage) × the high after that low. A low is major if the series fell at least half of its own range to reach it and then won back at least half. Allocate Capital uses it too. Debt funds with a forward curve (below) grow along that instead |
| **Fetch** | 2. Fund Data | Download scheme names; work out the metrics of every fund in the database. After fetching metrics it offers to update the funds already in your options, keeping the funds and amounts |
| **Allocate Capital** | 3. Allocation | Choose funds and weights for each period. It needs an Investment Schedule first; amounts are shown as shares of all the money in it. The periods must cover every year of the plan once, in order. **Vol%≤** and **Fall%≤** are the volatility and worst fall of the whole portfolio, **FStd%≤** and **FDD%≤** those of any one fund. With **Find the lowest…** ticked (the default) you set Min Ret% and these four are results: the least risk that earns it, with the periods chosen together so that little money changes funds between them. The log shows what a higher or lower return would cost in risk. Method: `optimiser/best_mix.py`. **Find the Lowest Min Ret%** tries returns on the whole plan and enters the lowest one that meets every year's income requirement and leaves the amount you ask for at the end; the log shows what higher ones leave, and how low the funds' returns could go before the plan fails (`optimiser/lowest_return.py`). No fund may carry more than twice its fair share of the mix's risk (16% with 8% a fund), and the riskiest fund is left out where that costs little: 1% more risk in the mix is accepted for each 10% less in that fund. Each period must also earn at least 99.25% of its Min Ret% in its own years, not only on the average of the whole plan; the log shows what each earns. Any fund must have beaten the risk-free rate, and have at most three times its category's median volatility and worst fall. Not ticked, they are limits you set; if the return does not fit them, it chooses nothing and gives the highest return that does. **Apply Substitutions** then changes each period to a mix that returns as much with a lower worst fall and no more volatility, if there is one: all the funds are chosen together (`better_mix()` in `optimiser/best_mix.py`), as little money as possible moves, and no more of it is taxed as debt. With the box ticked there is normally none, as the run has found it already. Either way, once a mix is found, and again after **Apply Substitutions**, the table shows that mix's own figures; the log keeps the limits you had set |
| **View Fund Selection** | 3. Allocation | See and edit the chosen funds and weights. Grouped by sub-category, the highest average combined ratio first, and by amount within each |
| **Run Calculations** | 4. Results, or the button on each option | Run engine; populates tables |
| **Monte Carlo Simulation** | 4. Results | Sequence-of-returns stress test; opens fan charts |
| **Compare Options** | 4. Results | Rates the options by **reward for risk** = (CAGR − risk-free rate) ÷ Risk. CAGR counts every investment, withdrawal and the final corpus. Risk is half of volatility plus half of worst fall, each month counting by what its money grows to by the end. Options within 15% of the best share first place. Also shows the riskiest period, what a worst fall would cost by the end, and the likely range of the final corpus (`core/option_rating.py`) |
| **Sensitivity Analysis** | 4. Results | Multi-scenario return comparison; opens comparison chart |
| **Record of Investments** | 5. Investments | What the followed plan says to buy and sell, what was done, and what is held. Kept in PostgreSQL (`db/book_schema.sql`). Entries are never changed, only reversed; holdings, purchase lots (oldest sold first in each account) and gains are worked out from them (`book/ledger.py`). **Follow Option N's Plan** keeps a copy of the plan and its orders. Once something is bought the button becomes **Plan Again from Holdings...**: it plans the rest from the real lots, their dates and prices, this tax year's gains and the money already drawn, using the option as it now stands (`book/replan.py`, `engine.Holdings`), and shows the outcome before you accept it. Plans buy only with money that is certain: a row of the **Investment Schedule** with a **Confidence** below 100% is left out, and **Outlook...** shows the plan without any of that money, with all of it, and the chance that the income is met. **Yearly Check...** compares what is held with what the plan expected and, if the income does not last, suggests how many percent less would; you decide. **Emergency Withdrawal...** shows two ways to raise cash (least tax, or keeping the mix), their tax and what they leave (`book/emergency.py`); such sales count for tax but not as planned income. **Unplanned Income...** records money such as a consulting fee, with its TDS, expenses and the tax on half of professional fees (s.58): it lowers what is redeemed from the month it came, and raises that tax year's tax and advance tax (`book/receipts.py`). **Tax Year...** takes other income as received, shows the tax so far, what is still tax-free, losses carried forward and advance tax, and closes a year that is over (`book/taxes.py`; who you are goes under **1. My Plan → Taxpayer Details...**). **Stress Test...** projects the plan after a fall, with lower returns, and with a dearer life (`book/stress.py`). **Import Statement...** compares with a CAMS or KFintech CAS (PDF, needs `pip install casparser`) or a broker's tradebook (CSV) and enters what is missing (`book/statement.py`). **Split or Merger...** turns units into others at the same cost and dates, and **Check Funds...** points out splits, stopped NAVs, changed categories and unusual falls (`book/fund_check.py`). A **test book** has **Market...** (falls, lower returns, ups and downs) and **Run Ahead...**, which lives through years in one go (`book/market.py`, `book/simulate.py`). It has a date you can move, NAVs that grow as the plan assumes, and a button that does everything due; it never touches your real record |
| **Sticky portfolio tools** | Advanced | Optimiser, glide-path parameters and charts, optimisation report, rebalancing audit |
| **Overrides** | Advanced | Best chunk, return rate chunks, debt:equity split |
| **Personal Monthly Table** | Main tab | 349-row monthly detail, Personal corpus |
| **HUF Monthly Table** | Main tab | 349-row monthly detail, HUF corpus |
| **Personal / HUF Annual Summary** | Main tab | One row per FY, one purse each |
| **Annual Combined Summary** | Main tab | Both purses side by side, income, tax and net cash |

**Show Chart** above any results table opens a non-modal Matplotlib window; this is the Annual Combined Summary's corpus view:

![Stacked area chart of total corpus by entity and asset class over 30 years](docs/images/03_annual_chart.png)

**Allocation → View Fund Selection** shows each allocation chunk's funds with their risk/return metrics. Weights are editable in place, and row colour marks whether a fund appears in all, some or one chunk:

![Fund Selection & Allocation dialog listing funds, sub-categories, allocations, weights and metrics for chunk 1](docs/images/06_fund_allocation.png)

---

*© 2025 Uddipan Bagchi. All rights reserved.*