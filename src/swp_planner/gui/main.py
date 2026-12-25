# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.

"""
SWP Financial Planner – Main Window v3.

Changes vs v2:
  1. CSV export: all files written with encoding='utf-8-sig' (BOM) so Excel on
     Windows reads UTF-8 correctly; unicode chars in headers replaced with ASCII
     equivalents to avoid charmap errors on legacy Windows code-pages.
  2. "Save All CSVs" – prompts for a folder + user prefix, writes 5 files:
       {prefix}_Personal_Monthly.csv
       {prefix}_Personal_Annual_Summary.csv
       {prefix}_HUF_Monthly.csv
       {prefix}_HUF_Annual_Summary.csv
       {prefix}_Combined_Annual_Summary.csv
       {prefix}_Actions.csv
       {prefix}_Sensitivity.csv  (if sensitivity has been run)
  3. Each output table has a "Show Chart" button above it that opens a
     non-modal chart pop-up window (using matplotlib).
"""
import csv
import datetime as dt
import json
import subprocess
import sys
import traceback
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Callable, List, Optional

from PySide6.QtCore import QDate, QEventLoop, QObject, QRect, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QSpinBox,
    QStatusBar,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from swp_planner.config.chunk_defaults import (
    MAX_FUND_DD_PCT,
    MAX_FUND_STD_PCT,
    TROUGH_WEIGHT,
    TROUGH_WEIGHT_RANGE,
    TROUGH_WEIGHT_STEP,
)
from swp_planner.core import results_file
from swp_planner.core.engine import (
    FundWithdrawalDetail,
    MonthlyRow,
    YearSummary,
    optimize_withdrawal_split,
    reinvested,
    run_sensitivity,
    sold,
)
from swp_planner.core.models import (
    MAX_ACCOUNTS,
    AppState,
    clamp_trough_weight,
    empty_state,
    tax_category,
)
from swp_planner.funddata import weekly_metrics
from swp_planner.gui.fund_dialog import FundAllocationDialog
from swp_planner.gui.metrics_file import describe, lacks_low_and_high, newer_metrics, use_metrics
from swp_planner.gui.schedule_dialog import InvestmentScheduleDialog
from swp_planner.gui.tax_dialog import TaxRulesDialog
from swp_planner.paths import LOGS_DIR, child_env, module_command

try:
    from swp_planner.optimiser.optimization_report import show_optimization_report
    _OPT_REPORT_AVAILABLE = True
except ImportError:
    _OPT_REPORT_AVAILABLE = False
from swp_planner.gui.dialogs import (
    HUFWithdrawalDialog,
    MonteCarloDialog,
    RequirementsDialog,
    ReturnRateDialog,
    SensitivityDialog,
    SplitDialog,
)

# ── Colours ────────────────────────────────────────────────────────────────────
CLR_DEBT   = QColor("#ddeeff")
CLR_EQUITY = QColor("#dff0d8")
CLR_OTHER  = QColor("#fef3e2")
CLR_TAX    = QColor("#fce8e8")
CLR_CASH   = QColor("#fff3cd")
CLR_HUF    = QColor("#e8d5f5")
CLR_ALT    = QColor("#f5f5f5")


def _ro_item(text: str, bg: Optional[QColor] = None) -> QTableWidgetItem:
    item = QTableWidgetItem(text)
    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
    if bg:
        item.setBackground(bg)
    return item


def _fmt(val: float, d: int = 2) -> str:
    return f"{round(val, d) + 0.0:,.{d}f}"        # + 0.0: never "-0.00"


def _fund_choice() -> str:
    """How Allocate Capital picks funds, from the configuration."""
    from swp_planner.optimiser.allocate_funds import min_credit_score, use_category_quality
    try:
        floor = min_credit_score()
    except ValueError as exc:
        return str(exc)
    return (f"credit score {floor:g} or better" if floor
            else "no credit filter (min_credit_score)") + "; " + (
        "prefers a high Sharpe for the category" if use_category_quality()
        else "category quality off (category_quality)")



def _all_sold(sales: list) -> float:
    return sum(s.value for s in sales)


def _bought_text(buys: list) -> str:
    """The funds bought, for a CSV cell: "Fund A 5.10; Fund B 3.20"."""
    return "; ".join(f"{b.fund_name} {_fmt(b.value)}"
                     for b in sorted(buys, key=lambda b: -b.value))


def _trade_text(t) -> str:
    """"Sell 1,234.567 units of Fund A from B1-FA (0.95 L)"."""
    what = "" if t.units is None else f"{t.units:,.3f} units of "
    where = "from" if t.action == "Sell" else "in"
    return f"{t.action} {what}{t.fund_name} {where} {t.account} ({_fmt(t.value)} L)"


def _actions_text(accounts: list, trades: list) -> str:
    """Everything to do, for a CSV cell."""
    first = [f"Open {', '.join(accounts)}"] if accounts else []
    return "; ".join(first + [_trade_text(t) for t in trades])


def _actions_short(accounts: list, trades: list) -> str:
    """The same for a table cell: in full if it is one thing, else counted."""
    if len(trades) == 1 and not accounts:
        return _trade_text(trades[0])
    out = [f"Open {len(accounts)} account{'s' if len(accounts) > 1 else ''}"] if accounts else []
    for action in ("Buy", "Sell", "Reinvest"):
        n = sum(t.action == action for t in trades)
        if n:
            out.append(f"{action} {n}")
    return ",  ".join(out)


# ASCII-safe column headers (no unicode arrows/rupee signs in CSV headers)
# The first three are text. The tables and the CSVs both read from here.
MONTHLY_VALUES = {
    "Month#":             lambda r: str(r.month_idx + 1),
    "Cal Month":          lambda r: f"{r.calendar_year}-{r.calendar_month:02d}",
    "FY Year":            lambda r: str(r.fy_year),
    "Corpus Debt Start":  lambda r: r.corpus_debt_start,
    "Corpus Eq Start":    lambda r: r.corpus_equity_start,
    "Corpus Other Start": lambda r: r.corpus_other_start,
    "WD Debt":            lambda r: r.wd_debt,
    "WD Equity":          lambda r: r.wd_equity,
    "WD Other":           lambda r: r.wd_other,
    "WD Total":           lambda r: r.wd_debt + r.wd_equity + r.wd_other,
    "Debt Sold":           lambda r: sold(r.sales, "debt"),
    "Tax on Debt Sold":    lambda r: r.sales_tax.get("debt", 0.0),
    "Equity Sold":         lambda r: sold(r.sales, "equity"),
    "Tax on Equity Sold":  lambda r: r.sales_tax.get("equity", 0.0),
    "Other Sold":          lambda r: sold(r.sales, "other"),
    "Tax on Other Sold":   lambda r: r.sales_tax.get("other", 0.0),
    "Reinvested":         lambda r: reinvested(r.buys),
    "Reinvested In":      lambda r: _bought_text(r.buys),
    "Net from Sales":     lambda r: _all_sold(r.sales) - reinvested(r.buys),
    "Actions":            lambda r: _actions_text(r.accounts, r.trades),
    "Principal Debt":     lambda r: r.principal_debt,
    "Gain Debt":          lambda r: r.gain_debt,
    "Principal Equity":   lambda r: r.principal_equity,
    "Gain Equity":        lambda r: r.gain_equity,
    "Principal Other":    lambda r: r.principal_other,
    "Gain Other":         lambda r: r.gain_other,
    "Ind Tax Paid (Apr)": lambda r: r.ind_tax_paid,
    "FD Tax Benchmark":   lambda r: r.fd_tax_paid,
    "Corpus Debt End":    lambda r: r.corpus_debt_end,
    "Corpus Eq End":      lambda r: r.corpus_equity_end,
    "Corpus Other End":   lambda r: r.corpus_other_end,
    "Invested Personal":  lambda r: r.windfall_personal,
    "Invested HUF":       lambda r: r.windfall_huf,
}
PERSONAL_MONTHLY_COLS = [c for c in MONTHLY_VALUES if c != "Invested HUF"]
HUF_MONTHLY_COLS = [c for c in MONTHLY_VALUES if c not in (
    "Ind Tax Paid (Apr)", "FD Tax Benchmark", "Invested Personal")]

ACTIONS_TIP = (
    "What to buy and sell, and in which account. The first month opens every\n"
    "account that the plan will use. Double-click a cell for the whole list.")

# Column -> the kind of fund its sales are of
SOLD_COLS = {f"{tax}{kind} Sold": kind.lower()
             for kind in ("Debt", "Equity", "Other") for tax in ("", "Tax on ")}
# In the CSVs only: the tables list these funds when you point at the amount
CSV_ONLY = ("Reinvested In",)
REINVESTED_TIP = (
    "Part of the sales that went straight back into funds, the same or others\n"
    "(the March selling, and changes of period). New money is not in here.\n"
    "Point at a figure to see the funds.")
NET_SALES_TIP = (
    "Everything sold - Reinvested: the cash that left the funds.\n"
    "It pays for spending and tax.")
SOLD_TIP = (
    "Value of all units sold: cash paid out, plus anything reinvested\n"
    "(the March selling, and changes of period).\n"
    "Point at a figure to see the funds and units.")
SOLD_TAX_TIP = (
    "Tax caused by these sales. Tax is worked out on the whole year's gains,\n"
    "so each month shows its share, by gain. It is paid the following April.\n"
    "Tax you would owe on your other income alone is not in here.")

# Per-fund breakdown CSV — written as a companion to Personal_Monthly.csv.
# Each month that has per-fund data produces one row per fund here.
FUND_DETAIL_COLS = [
    "Month#", "Cal Month", "FY Year",
    "Fund Name", "Fund Type",
    "Corpus Start", "Withdrawal", "Principal", "Gain", "Corpus End",
]

ACTION_CSV_COLS = ["Month", "FY Year", "Purse", "Action", "Fund Name",
                   "Fund Type", "Account", "Units", "Amount (L)"]

MARCH_TRADE_COLS = ["FY Year", "Purse", "Action", "Fund Name", "Amount (L)",
                    "Gain (L)"]

SENSITIVITY_COLS_BASE = ["FY Year"]

# ── Shared by the tables and the CSVs ─────────────────────────────────────────
def _cells(cols: list, values: dict, row) -> list:
    out = [values[c](row) for c in cols]
    return [v if isinstance(v, str) else _fmt(v) for v in out]


def _shown(cols: list, values: dict, rows: list) -> list:
    """`cols` without the gold, silver and similar ones, unless some money is
    or was in such funds."""
    other = [c for c in cols if "Other" in c]
    if any(abs(values[c](r)) >= .005 for c in other for r in rows):
        return cols
    return [c for c in cols if c not in other]


def _rupees(lakh: float) -> str:
    return f"₹{lakh * 1e5:,.0f}"


def _sales_tip(when: str, sales: list, kind: str, tax: float,
               share_of: Optional[float] = None) -> str:
    """The hover text of the four Sold and Tax cells: funds and units."""
    from html import escape
    mine = [s for s in sales if s.fund_type == kind and s.value >= 1e-5]
    if not mine:
        return ""
    def cell(x, right=True):
        return f"<td{' align=right' if right else ''} style='padding:1px 8px;white-space:nowrap'>{x}</td>"
    lines = "".join("<tr>" + cell(escape(s.fund_name), False)
                    + cell("not known" if s.units is None else f"{s.units:,.3f}")
                    + cell(_rupees(s.value)) + cell(_rupees(s.gain))
                    + cell(_rupees(s.reinvested) if s.reinvested >= 1e-5 else "–")
                    + "</tr>" for s in sorted(mine, key=lambda s: -s.value))
    head = "".join(cell(f"<b>{h}</b>", i > 0) for i, h in enumerate(
        ("Fund", "Units sold", "Amount", "Gain in it", "Reinvested")))
    tax_line = f"Tax on these sales: {_rupees(tax)}"
    if share_of is not None and share_of >= 1e-5:
        tax_line += f", this month's share of the year's {_rupees(share_of)}"
    note = ("Units need fund metrics that hold NAVs. The next refresh brings "
            "them; then Run Calculations." if any(s.units is None for s in mine)
            else "Units are at the plan's own future NAVs, so an estimate.")
    if any(s.reinvested >= 1e-5 for s in mine):
        note += "<br>Reinvested: sold, then put into funds below their target."
    return (f"<b>{escape(when)}: {kind} funds sold</b>"
            f"<table cellspacing=0><tr>{head}</tr>{lines}</table>"
            f"{tax_line}<br><i>{note}</i>")


def _buys_tip(when: str, buys: list) -> str:
    """The hover text of a Reinvested cell."""
    from html import escape
    mine = [b for b in buys if b.value >= 1e-5]
    if not mine:
        return ""
    def cell(x, right=True):
        return f"<td{' align=right' if right else ''} style='padding:1px 8px;white-space:nowrap'>{x}</td>"
    lines = "".join("<tr>" + cell(escape(b.fund_name), False)
                    + cell(b.fund_type.capitalize(), False)
                    + cell("not known" if b.units is None else f"{b.units:,.3f}")
                    + cell(_rupees(b.value)) + "</tr>"
                    for b in sorted(mine, key=lambda b: -b.value))
    head = "".join(cell(f"<b>{h}</b>", i > 1) for i, h in enumerate(
        ("Fund", "Type", "Units bought", "Amount")))
    return (f"<b>{escape(when)}: reinvested in</b>"
            f"<table cellspacing=0><tr>{head}</tr>{lines}</table>"
            f"Total: {_rupees(reinvested(mine))}")


_ACTION_COLS = ("Action", "Fund", "Account", "Units", "Amount")


def _action_cells(t) -> tuple:
    return (t.action, t.fund_name, t.account,
            "not known" if t.units is None else f"{t.units:,.3f}",
            _rupees(t.value))


def _actions_tip(when: str, accounts: list, trades: list, most: int = 25) -> str:
    from html import escape
    if not accounts and not trades:
        return ""
    def cell(x, right=False):
        return f"<td{' align=right' if right else ''} style='padding:1px 8px;white-space:nowrap'>{x}</td>"
    lines = "".join(
        "<tr>" + "".join(cell(escape(x), i > 2)
                         for i, x in enumerate(_action_cells(t))) + "</tr>"
        for t in trades[:most])
    head = "".join(cell(f"<b>{h}</b>", i > 2) for i, h in enumerate(_ACTION_COLS))
    more = len(trades) - most
    return (f"<b>{escape(when)}: what to do</b><br>"
            + (f"Open these accounts: {escape(', '.join(accounts))}<br>"
               if accounts else "")
            # Without a width, a long list is drawn too narrow for its columns
            + f"<table width=720 cellspacing=0><tr>{head}</tr>{lines}</table>"
            + (f"<i>and {more} more. </i>" if more > 0 else "")
            + "<i>Double-click for a list you can copy.</i>")


class ActionsDialog(QDialog):
    """Every trade of a month or a year, to work through or to copy."""

    def __init__(self, when: str, accounts: list, trades: list, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(f"{when}: what to do")
        self.resize(900, 560)
        self._rows = [_action_cells(t) for t in trades]
        box = QVBoxLayout(self)
        if accounts:
            box.addWidget(QLabel("Open these accounts: " + ", ".join(accounts)))
        t = self.table = QTableWidget(len(self._rows), len(_ACTION_COLS))
        t.setHorizontalHeaderLabels(_ACTION_COLS)
        t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        t.setAlternatingRowColors(True)
        t.verticalHeader().hide()
        t.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents)
        for i, row in enumerate(self._rows):
            for j, x in enumerate(row):
                item = QTableWidgetItem(x)
                if j > 2:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight
                                          | Qt.AlignmentFlag.AlignVCenter)
                t.setItem(i, j, item)
        box.addWidget(t)
        note = ("Units need fund metrics that hold NAVs; then Run Calculations."
                if any(x.units is None for x in trades) else
                "Units are at the plan's own future NAVs. On the day, go by "
                "the amount.")
        box.addWidget(QLabel(note))
        row = QHBoxLayout()
        row.addStretch()
        copy_all = QPushButton("Copy")
        copy_all.clicked.connect(self.copy)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        row.addWidget(copy_all)
        row.addWidget(close)
        box.addLayout(row)

    def copy(self):
        QApplication.clipboard().setText("\n".join(
            "\t".join(r) for r in (_ACTION_COLS, *self._rows)))


def _reinvested_text(buys: list) -> str:
    n = sum(b.value >= .005 for b in buys)
    return _fmt(reinvested(buys)) + (
        f"  ({n} fund{'s' if n > 1 else ''})" if n else "")


# ── Annual tables: Personal, HUF and combined ─────────────────────────────────
@dataclass
class AnnualCol:
    name: str
    value: Callable
    tip: str = ""
    colour: str = None
    group: str = ""             # the heading above `name`, if any
    only_if: str = ""           # columns sharing this appear only when used
    sale: tuple = ()            # (purse, fund type): lists the units sold
    cell_tip: Callable = None   # row -> hover text
    text: Callable = None       # row -> what the table shows, if not `value`
    csv_only: bool = False


_PURSES = {"personal": "Personal", "huf": "HUF"}
_KINDS = {"debt": "Debt", "equity": "Equity", "other": "Other"}

_CORPUS_TIPS = {
    "debt": "Value of the debt funds at the end of the year.",
    "equity": "Value of the equity and arbitrage funds at the end of the year.",
    "other": "Value of gold, silver, international and similar funds at the\n"
             "end of the year."}
_TAX_TIPS = {
    "personal": "Your income tax for the year: slab tax on other taxable income\n"
                "plus debt gains, and tax on equity gains above the yearly\n"
                "exemption, with cess and the 87A rebate.\n"
                "It is paid the following April.",
    "huf": "The HUF's income tax for the year: slab tax on its other income\n"
           "plus debt gains, and tax on equity gains after any unused basic\n"
           "exemption, with cess. An HUF has no 87A rebate."}
_NET_TIPS = {
    "personal": "Withdrawals + other income, taxable or not + any top-up from\n"
                "the HUF - the year's tax.",
    "huf": "HUF withdrawals + HUF other income - any top-up paid to you -\n"
           "the HUF's tax.",
    "total": "Personal + HUF: what the household can spend after tax."}
_FD_TIPS = {
    "personal": "Tax you would have paid with your money in fixed deposits, each\n"
                "amount from the month it is invested,\n"
                "at the FD rates you set, on top of your other income.",
    "huf": "Tax the HUF would have paid with its new money in fixed deposits,\n"
           "from the month it is invested, at the FD rates you set and the HUF's\n"
           "own slabs, on top of its other income.",
    "total": "Personal + HUF."}
_SAVED_TIPS = {
    "personal": "Your FD tax benchmark less your own tax for the year, if\n"
                "positive. A comparison only: no money is moved because of it.",
    "huf": "The HUF's FD tax benchmark less its tax for the year, if positive.\n"
           "A comparison only.",
    "total": "Personal + HUF."}
_FREE_TIP = "Tax-free interest and other income that is not taxed."
_OTHER_TIP = ("Salary, pension, rent, interest and other taxable income, as\n"
              "received. Point at a figure for the amount that is taxed.")


def _income(purse: str, what: str) -> Callable:
    return lambda r: r.income.get(purse, {}).get(what, 0.0)


def _taxable_total(r) -> float:
    return sum(_income("personal", k)(r)
               for k in ("assessable", "debt", "equity", "other"))


def _other_cash(r, *purses: str) -> float:
    """Other income received, taxable or not."""
    return sum(_income(p, k)(r) for p in purses
               for k in ("taxable", "non_taxable"))


def _fund_cash(r, *purses: str) -> float:
    """Withdrawn from the funds for spending and tax. A top-up from the HUF
    counts as Personal's."""
    return sum(getattr(r, f"net_cash_{p}") + getattr(r, f"tax_{p}")
               - _other_cash(r, p) for p in purses)


def _net_tip(who: str) -> Callable:
    purses = tuple(_PURSES) if who == "total" else (who,)

    def tip(r):
        tax = sum(getattr(r, f"tax_{p}") for p in purses)
        return (f"Withdrawn from funds: {_rupees(_fund_cash(r, *purses))}\n"
                f"+ Other income: {_rupees(_other_cash(r, *purses))}\n"
                f"- Tax: {_rupees(tax)}\n"
                f"= Net cash: {_rupees(getattr(r, f'net_cash_{who}'))}")
    return tip


def _taxed_tip(purse: str) -> Callable:
    def tip(r):
        cash = _income(purse, "taxable")(r)
        taxed = _income(purse, "assessable")(r)
        return (f"Received {_rupees(cash)}, less standard deductions "
                f"{_rupees(cash - taxed)} = taxed on {_rupees(taxed)}")
    return tip


def _total_tip(r) -> str:
    parts = [("Other taxable income after standard deductions", "assessable"),
             ("Equity gains", "equity"), ("Debt gains", "debt"),
             ("Gold and similar gains", "other")]
    lines = [f"{label}: {_rupees(_income('personal', k)(r))}"
             for label, k in parts if k != "other"
             or abs(_income("personal", k)(r)) >= 1e-5]
    return "\n".join(lines + [f"Total: {_rupees(_taxable_total(r))}"])


def _purse_cols(purse: str, group: str = "") -> List[AnnualCol]:
    """Corpus, sales and tax of one purse."""
    corpus_colour = {"debt": CLR_DEBT, "equity": CLR_EQUITY, "other": CLR_OTHER}
    cols = [AnnualCol(
        f"Corpus {name}", lambda r, k=kind: getattr(r, f"corpus_{k}_{purse}"),
        _CORPUS_TIPS[kind], CLR_HUF if purse == "huf" else corpus_colour[kind],
        group, f"{purse} gold" if kind == "other" else "")
        for kind, name in _KINDS.items()]
    for kind, name in _KINDS.items():
        only_if = f"{purse} gold" if kind == "other" else ""
        cols += [
            AnnualCol(f"{name} Sold",
                      lambda r, k=kind: sold(r.sales.get(purse, []), k),
                      SOLD_TIP, None, group, only_if, (purse, kind)),
            AnnualCol(f"Tax on {name} Sold",
                      lambda r, k=kind: r.sales_tax.get(purse, {}).get(k, 0.0),
                      SOLD_TAX_TIP, CLR_TAX, group, only_if, (purse, kind))]
    if not group:                   # the combined table is wide enough already
        def buys(r):
            return r.buys.get(purse, [])

        def todo(r):
            return r.accounts.get(purse, []), r.trades.get(purse, [])
        cols += [
            AnnualCol("Reinvested", lambda r: reinvested(buys(r)),
                      REINVESTED_TIP, None,
                      cell_tip=lambda r: _buys_tip(
                          f"FY {r.year}, {_PURSES[purse]}", buys(r)),
                      text=lambda r: _reinvested_text(buys(r))),
            AnnualCol("Reinvested In", lambda r: _bought_text(buys(r)),
                      csv_only=True),
            AnnualCol("Net from Sales",
                      lambda r: (_all_sold(r.sales.get(purse, []))
                                 - reinvested(buys(r))),
                      NET_SALES_TIP + ("" if purse == "personal" else
                                       "\nIt includes any top-up paid to you."),
                      CLR_CASH),
            AnnualCol("Actions", lambda r: _actions_text(*todo(r)), ACTIONS_TIP,
                      cell_tip=lambda r: _actions_tip(
                          f"FY {r.year}, {_PURSES[purse]}", *todo(r)),
                      text=lambda r: _actions_short(*todo(r)))]
    if purse == "huf":
        cols += [
            AnnualCol("Other Non-taxable Income", _income("huf", "non_taxable"),
                      _FREE_TIP, None, group, "huf income"),
            AnnualCol("Other Taxable Income", _income("huf", "taxable"),
                      _OTHER_TIP, None, group, "huf income",
                      cell_tip=_taxed_tip("huf"))]
    cols.append(AnnualCol("Tax", lambda r: getattr(r, f"tax_{purse}"),
                          _TAX_TIPS[purse], CLR_TAX, group))
    return cols


_YEAR_COL = AnnualCol("FY Year", lambda r: str(r.year),
                      "FY 1 is the April-March year your investment date is in.")


def fd_tax(r, who: str = "total") -> float:
    """The FD tax benchmark of "personal", "huf" or both."""
    mine = dict(personal=r.fd_tax_benchmark, huf=r.fd_tax_huf)
    return mine.get(who, sum(mine.values()))


def saved(r, who: str = "total") -> float:
    mine = dict(personal=r.tax_saved, huf=r.tax_saved_huf)
    return mine.get(who, sum(mine.values()))


def _fd_col(who: str, name: str = "FD Tax Benchmark", group: str = "") -> AnnualCol:
    return AnnualCol(name, lambda r: fd_tax(r, who), _FD_TIPS[who], CLR_TAX, group)


def _saved_col(who: str, name: str = "Tax Saved", group: str = "") -> AnnualCol:
    return AnnualCol(name, lambda r: saved(r, who), _SAVED_TIPS[who], None, group)


_WHO = (("personal", "Personal"), ("huf", "HUF"), ("total", "Total"))


def _net_col(who: str, name: str, group: str = "") -> AnnualCol:
    return AnnualCol(name, lambda r: getattr(r, f"net_cash_{who}"),
                     _NET_TIPS[who], CLR_CASH, group, cell_tip=_net_tip(who))


_GAINS = "Total Personal Taxable Income"
ANNUAL_COLS = {
    "personal": [_YEAR_COL, *_purse_cols("personal"),
                 _net_col("personal", "Net Cash"), _fd_col("personal"),
                 _saved_col("personal")],
    "huf": [_YEAR_COL, *_purse_cols("huf"), _net_col("huf", "Net Cash"),
            _fd_col("huf"), _saved_col("huf")],
    "combined": [
        _YEAR_COL, *_purse_cols("personal", "Personal"),
        *_purse_cols("huf", "HUF"),
        AnnualCol("Other Non-taxable Income", _income("personal", "non_taxable"),
                  "Personal. " + _FREE_TIP),
        AnnualCol("Other Taxable Income", _income("personal", "taxable"),
                  "Personal. " + _OTHER_TIP, cell_tip=_taxed_tip("personal")),
        AnnualCol("Equity Income", _income("personal", "equity"),
                  "Gains in the equity units sold this year. The part within\n"
                  "the yearly exemption is not taxed.", CLR_EQUITY, _GAINS),
        AnnualCol("Debt Income", _income("personal", "debt"),
                  "Gains in the debt units sold this year.", CLR_DEBT, _GAINS),
        AnnualCol("Gold etc. Income", _income("personal", "other"),
                  "Gains in the gold and similar units sold this year.",
                  CLR_OTHER, _GAINS, "personal gold"),
        AnnualCol("Total", _taxable_total,
                  "These gains + other taxable income after standard deductions.\n"
                  "The March selling takes gains up to the tax-free limit, so\n"
                  "this is often exactly that limit.",
                  None, _GAINS, cell_tip=_total_tip),
        AnnualCol("Total Tax Paid", lambda r: r.tax_personal + r.tax_huf,
                  "Personal + HUF tax for the year, paid the following April.",
                  CLR_TAX, cell_tip=lambda r: (
                      f"Personal {_rupees(r.tax_personal)} + "
                      f"HUF {_rupees(r.tax_huf)}")),
        AnnualCol("Fund Withdrawals", lambda r: _fund_cash(r, *_PURSES),
                  "Taken out of the funds, Personal + HUF.\n"
                  "Fund Withdrawals + Other Income - Total Tax Paid = Total.",
                  CLR_CASH, "Net Cash"),
        AnnualCol("Other Income", lambda r: _other_cash(r, *_PURSES),
                  "Other income received, taxable or not, Personal + HUF.\n"
                  "Fund Withdrawals + Other Income - Total Tax Paid = Total.",
                  CLR_CASH, "Net Cash"),
        *(_net_col(who, name, "Net Cash") for who, name in _WHO),
        *(_fd_col(who, name, "FD Tax Benchmark") for who, name in _WHO),
        *(_saved_col(who, name, "Tax Saved") for who, name in _WHO)],
}


def _annual_shown(which: str, rows: list) -> List[AnnualCol]:
    """The table's columns, less those for funds or income nobody has."""
    cols = [c for c in ANNUAL_COLS[which] if not c.csv_only]
    used = {c.only_if for c in cols if c.only_if
            and any(abs(c.value(r)) >= .005 for r in rows)}
    return [c for c in cols if not c.only_if or c.only_if in used]


def _annual_csv(which: str, rows: list) -> tuple:
    """(headings, rows) with every column, so that files stay comparable."""
    cols = ANNUAL_COLS[which]
    cell = lambda v: v if isinstance(v, str) else _fmt(v)  # noqa: E731
    return ([f"{c.group}: {c.name}" if c.group else c.name for c in cols],
            [[cell(c.value(r)) for c in cols] for r in rows])


# ── CSV writing helper ─────────────────────────────────────────────────────────
def _write_csv(path, headers: list, rows: list):
    """
    Write CSV with utf-8-sig encoding (BOM) so Excel on Windows opens correctly.
    All values are plain strings – no commas inside values.

    Raises PermissionError with a user-friendly message if the file is locked
    (e.g. open in Excel on Windows).
    """
    try:
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            for row in rows:
                writer.writerow(row)
    except PermissionError:
        raise PermissionError(
            f"Cannot write to:\n{path}\n\n"
            "The file is likely open in another application (e.g. Excel).\n"
            "Please close it and try again."
        )


# ── Row extractors ─────────────────────────────────────────────────────────────
def _personal_monthly_rows(p_monthly):
    return [_cells(PERSONAL_MONTHLY_COLS, MONTHLY_VALUES, r) for r in p_monthly]


def _action_rows(p_monthly, h_monthly) -> list:
    """One row for each thing to do, both purses, in order of time."""
    out = []
    for p, h in zip(p_monthly, h_monthly):
        for purse, r in (("Personal", p), ("HUF", h)):
            when = [MONTHLY_VALUES["Cal Month"](r), str(r.fy_year), purse]
            out += [when + ["Open account", "", "", a, "", ""]
                    for a in r.accounts]
            out += [when + [t.action, t.fund_name, t.fund_type, t.account,
                            "" if t.units is None else f"{t.units:.3f}",
                            f"{t.value:.5f}"] for t in r.trades]
    return out


def _huf_monthly_rows(h_monthly):
    return [_cells(HUF_MONTHLY_COLS, MONTHLY_VALUES, r) for r in h_monthly]


def _fund_detail_rows(p_monthly):
    """
    Build per-fund withdrawal detail rows for the companion Fund Detail CSV.

    For every MonthlyRow that has per-fund breakdown data (fund_withdrawals),
    emit one row per FundWithdrawalDetail.  Months with no fund detail (e.g.
    pre-SWP months) produce no output rows — the companion CSV is sparse by
    design.
    """
    out = []
    for r in p_monthly:
        if not r.fund_withdrawals:
            continue
        cal = f"{r.calendar_year}-{r.calendar_month:02d}"
        for fd in r.fund_withdrawals:
            out.append([
                r.month_idx + 1,
                cal,
                r.fy_year,
                fd.fund_name,
                fd.fund_type,
                _fmt(fd.corpus_start),
                _fmt(fd.withdrawal),
                _fmt(fd.principal),
                _fmt(fd.gain),
                _fmt(fd.corpus_end),
            ])
    return out


def _march_trade_rows(p_yearly):
    """What to sell and buy each March, one row per fund (yearly_harvest)."""
    out = []
    for r in p_yearly:
        for purse, t in r.march_trades.items():
            rows = [("Sell", n, d["value"], d["gain"])
                    for n, d in t["sells"].items()]
            rows += [("Buy", n, v, 0.0) for n, v in t["buys"].items()]
            # Under Rs 1,000 is not worth a transaction
            out += [[r.year, {"huf": "HUF"}.get(purse, "Personal"), action, n,
                     _fmt(v), _fmt(g)] for action, n, v, g in rows if v >= .01]
    return out


def _sensitivity_rows(sens_results: dict):
    """sensitivity_results: {name: [YearSummary]}"""
    if not sens_results:
        return [], []
    names = list(sens_results.keys())
    headers = ["FY Year"] + \
              [f"{n} - Net Cash (L)" for n in names] + \
              [f"{n} - Total Corpus (L)" for n in names]
    rows = []
    _n = max((len(v) for v in sens_results.values()), default=0)
    for i in range(_n):
        row = [i + 1]
        for name in names:
            ys = sens_results[name]
            r = ys[i] if i < len(ys) else None
            row.append(_fmt(r.net_cash_total) if r else "")
        for name in names:
            ys = sens_results[name]
            r = ys[i] if i < len(ys) else None
            corpus = (r.corpus_debt_personal + r.corpus_equity_personal +
                      r.corpus_other_personal +
                      r.corpus_debt_huf + r.corpus_equity_huf +
                      r.corpus_other_huf) if r else 0
            row.append(_fmt(corpus) if r else "")
        rows.append(row)
    return headers, rows


# ── Prefix prompt dialog ───────────────────────────────────────────────────────
class PrefixDialog(QDialog):
    def __init__(self, parent=None, default_prefix: str = "SWP"):
        super().__init__(parent)
        self.setWindowTitle("Save All CSVs")
        self.resize(380, 120)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.prefix_edit = QLineEdit(default_prefix)
        form.addRow("File prefix / user name:", self.prefix_edit)
        layout.addLayout(form)
        layout.addWidget(QLabel(
            "Files will be saved as:\n"
            "  {prefix}_Personal_Monthly.csv\n"
            "  {prefix}_Personal_Annual_Summary.csv\n"
            "  {prefix}_HUF_Monthly.csv\n"
            "  {prefix}_HUF_Annual_Summary.csv\n"
            "  {prefix}_Combined_Annual_Summary.csv\n"
            "  {prefix}_Actions.csv\n"
            "  {prefix}_Sensitivity.csv  (if available)"))
        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

    def prefix(self) -> str:
        return self.prefix_edit.text().strip() or "SWP"


# ── Expandable monthly table ───────────────────────────────────────────────────
CLR_FUND_DEBT   = QColor("#eaf4fb")   # light blue for debt fund sub-rows
CLR_FUND_EQUITY = QColor("#eafaf1")   # light green for equity fund sub-rows
CLR_FUND_OTHER  = QColor("#fdf5e6")   # light gold for other fund sub-rows (Gold/Intl ETFs)
CLR_EXPAND_BTN  = QColor("#d6eaf8")   # button cell highlight
CLR_CHUNK_BOUND = QColor("#f5cba7")   # amber: chunk-boundary separator row

FUND_SUB_COLS = [
    "Fund Name", "Type",
    "Corpus Start", "Withdrawal", "Principal", "Gain", "Corpus End"
]

class ExpandableMonthlyTable(QTableWidget):
    """
    Monthly table where each parent row has a +/- toggle in col 0.
    Clicking expands/collapses per-fund breakdown rows beneath it.
    """

    def __init__(self, rows: List[MonthlyRow], entity: str = "personal",
                 chunk_boundary_fys: Optional[List[int]] = None, parent=None):
        self.entity   = entity
        self.src_rows = rows          # original MonthlyRow list
        self._expanded: set = set()   # set of parent logical indices (0-based)
        # Set of FY numbers where a new chunk begins — used to insert separator rows.
        self._chunk_boundary_fys: set = set(chunk_boundary_fys or [])

        # Map: table row index -> (kind, data)
        # kind = "parent" | "child" | "boundary"
        # data = logical_idx (int) for parent/child; chunk_fy (int) for boundary
        self._row_map: List[tuple] = []

        self.cols = cols = _shown(
            [c for c in (PERSONAL_MONTHLY_COLS if entity == "personal"
                         else HUF_MONTHLY_COLS) if c not in CSV_ONLY],
            MONTHLY_VALUES, rows)
        # fund type -> tax on such sales in each year, for the hover text
        self._year_tax: dict = {}
        for r in rows:
            for kind, tax in r.sales_tax.items():
                key = (r.fy_year, kind)
                self._year_tax[key] = self._year_tax.get(key, 0.0) + tax
        super().__init__(0, len(cols), parent)
        self.setHorizontalHeaderLabels(cols)
        for j, c in enumerate(cols):
            if c in SOLD_COLS:
                self.horizontalHeaderItem(j).setToolTip(
                    SOLD_TAX_TIP if c.startswith("Tax") else SOLD_TIP)
            elif c == "Actions":
                self.horizontalHeaderItem(j).setToolTip(ACTIONS_TIP)
            elif c in ("Reinvested", "Net from Sales"):
                self.horizontalHeaderItem(j).setToolTip(
                    REINVESTED_TIP if c == "Reinvested" else NET_SALES_TIP)
        self.setAlternatingRowColors(False)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.verticalHeader().setDefaultSectionSize(22)
        self.verticalHeader().hide()
        self.cellDoubleClicked.connect(self._show_actions)

        self._rebuild()

    # ── Public interface ──────────────────────────────────────────────────────

    def toggle_expand(self, logical_idx: int):
        if logical_idx in self._expanded:
            self._expanded.discard(logical_idx)
        else:
            # Only expand if there are fund details
            if self.src_rows[logical_idx].fund_withdrawals:
                self._expanded.add(logical_idx)
        self._rebuild()

    def _when(self, row) -> str:
        return (f"{MONTHLY_VALUES['Cal Month'](row)}, "
                f"{'HUF' if self.entity == 'huf' else 'Personal'}")

    def _show_actions(self, tr: int, j: int):
        kind, li = self._row_map[tr]
        if kind == "parent" and self.cols[j] == "Actions":
            row = self.src_rows[li]
            if row.trades:
                ActionsDialog(self._when(row), row.accounts, row.trades,
                              self).open()

    # ── Internal rebuild ──────────────────────────────────────────────────────

    def _rebuild(self):
        self.setUpdatesEnabled(False)
        self.clearContents()
        self._row_map = []

        # Pre-compute which logical indices are the FIRST month of a new chunk.
        # A boundary separator is inserted immediately above that row.
        _boundary_at: dict = {}  # logical_idx → chunk_fy
        if self._chunk_boundary_fys:
            _seen_fys: set = set()
            for li, row in enumerate(self.src_rows):
                if row.fy_year in self._chunk_boundary_fys and row.fy_year not in _seen_fys:
                    _seen_fys.add(row.fy_year)
                    _boundary_at[li] = row.fy_year

        # Count total rows needed
        total = len(_boundary_at)  # one separator per boundary
        for li, row in enumerate(self.src_rows):
            total += 1  # parent
            if li in self._expanded:
                total += len(row.fund_withdrawals)

        self.setRowCount(total)

        tr = 0  # table row index
        for li, row in enumerate(self.src_rows):
            # Insert chunk-boundary separator before the first row of a new chunk
            if li in _boundary_at:
                self._fill_boundary_row(tr, _boundary_at[li])
                self._row_map.append(("boundary", _boundary_at[li]))
                tr += 1

            self._fill_parent_row(tr, li, row)
            self._row_map.append(("parent", li))
            tr += 1
            if li in self._expanded:
                for fd in row.fund_withdrawals:
                    self._fill_fund_row(tr, li, fd)
                    self._row_map.append(("child", li))
                    tr += 1

        self.setUpdatesEnabled(True)

    def _fill_boundary_row(self, tr: int, chunk_fy: int):
        """Insert a full-width amber separator row at chunk boundaries."""
        n_cols  = self.columnCount()
        bg      = CLR_CHUNK_BOUND
        label   = (f"  ── Chunk boundary: FY {chunk_fy} starts here  "
                   f"(allocation rebalanced to new fund set) ──")
        item = QTableWidgetItem(label)
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        item.setBackground(bg)
        f = QFont(); f.setBold(True); f.setItalic(True)
        item.setFont(f)
        item.setForeground(QColor("#784212"))
        self.setItem(tr, 0, item)
        self.setSpan(tr, 0, 1, n_cols)   # span all columns

    def _fill_parent_row(self, tr: int, li: int, row: MonthlyRow):
        entity  = self.entity
        has_fd  = bool(row.fund_withdrawals)
        expanded = li in self._expanded
        is_april = (row.calendar_month == 4 and row.fy_year >= 2)
        base_bg  = CLR_ALT if li % 2 == 0 else None

        # Col 0: toggle button cell
        symbol = "−" if expanded else "+"
        toggle_text = f" {symbol}  {row.month_idx + 1}" if has_fd else f"     {row.month_idx + 1}"
        toggle_item = QTableWidgetItem(toggle_text)
        toggle_item.setFlags(toggle_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        if has_fd:
            toggle_item.setBackground(CLR_EXPAND_BTN)
            toggle_item.setForeground(QColor("#1a5276"))
            f = QFont(); f.setBold(True); toggle_item.setFont(f)
            toggle_item.setToolTip("Click to expand/collapse per-fund breakdown")
        else:
            toggle_item.setBackground(base_bg or QColor("white"))
        self.setItem(tr, 0, toggle_item)

        april = ("Ind Tax Paid (Apr)", "FD Tax Benchmark")
        for j, (c, v) in enumerate(zip(
                self.cols, _cells(self.cols, MONTHLY_VALUES, row))):
            if j == 0:
                continue
            bg = base_bg
            if is_april and c in april:
                bg = CLR_TAX
            elif c.startswith("Invested") and MONTHLY_VALUES[c](row) > 0:
                bg = CLR_CASH
            item = _ro_item(v, bg)
            if c in SOLD_COLS:
                kind = SOLD_COLS[c]
                item.setToolTip(_sales_tip(
                    MONTHLY_VALUES["Cal Month"](row), row.sales, kind,
                    row.sales_tax.get(kind, 0.0),
                    self._year_tax.get((row.fy_year, kind), 0.0)))
            elif c == "Actions":
                item.setText(_actions_short(row.accounts, row.trades))
                item.setToolTip(_actions_tip(self._when(row), row.accounts,
                                             row.trades))
            elif c == "Reinvested":
                item.setText(_reinvested_text(row.buys))
                item.setToolTip(_buys_tip(
                    MONTHLY_VALUES["Cal Month"](row), row.buys))
            self.setItem(tr, j, item)

    def _fill_fund_row(self, tr: int, li: int, fd: "FundWithdrawalDetail"):
        """Fill a fund sub-row. Uses first 7 cols for fund detail, rest blank."""
        n_cols = self.columnCount()
        bg = CLR_FUND_DEBT if fd.fund_type == "debt" else (
             CLR_FUND_EQUITY if fd.fund_type == "equity" else CLR_FUND_OTHER)

        # Indent marker in col 0
        indent_item = QTableWidgetItem("    ↳")
        indent_item.setFlags(indent_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        indent_item.setBackground(bg)
        indent_item.setForeground(QColor("#555"))
        self.setItem(tr, 0, indent_item)

        # Fund name in col 1, truncated to fit
        name_item = _ro_item(fd.fund_name, bg)
        name_item.setFont(QFont("", -1))
        self.setItem(tr, 1, name_item)

        # Type in col 2
        self.setItem(tr, 2, _ro_item(fd.fund_type.capitalize(), bg))

        kind = {"debt": "Debt", "equity": "Equity"}.get(fd.fund_type, "Other")
        short = "Eq" if kind == "Equity" else kind
        for c, v in ((f"Corpus {short} Start", fd.corpus_start),
                     (f"WD {kind}", fd.withdrawal),
                     (f"Principal {kind}", fd.principal),
                     (f"Gain {kind}", fd.gain),
                     (f"Corpus {short} End", fd.corpus_end)):
            if c in self.cols:
                self.setItem(tr, self.cols.index(c), _ro_item(_fmt(v), bg))

        # Fill remaining blanks
        for j in range(n_cols):
            if self.item(tr, j) is None:
                blank = QTableWidgetItem("")
                blank.setFlags(blank.flags() & ~Qt.ItemFlag.ItemIsEditable)
                blank.setBackground(bg)
                self.setItem(tr, j, blank)

    def mousePressEvent(self, event):
        """Intercept clicks on col 0 parent rows to toggle expansion."""
        idx = self.indexAt(event.pos())
        if idx.isValid() and idx.column() == 0:
            tr = idx.row()
            if tr < len(self._row_map):
                kind, li = self._row_map[tr]
                # Boundary rows are not interactive; skip them
                if kind == "boundary":
                    super().mousePressEvent(event)
                    return
                if kind == "parent" and self.src_rows[li].fund_withdrawals:
                    self.toggle_expand(li)
                    return
        super().mousePressEvent(event)


def build_monthly_table(
    rows: List[MonthlyRow],
    entity: str = "personal",
    chunk_boundary_fys: Optional[List[int]] = None,
) -> ExpandableMonthlyTable:
    """
    Build an ExpandableMonthlyTable.

    chunk_boundary_fys : list of FY numbers where a new allocation chunk begins
        (e.g. [11, 21] for a 3-chunk 10/10/10-yr plan).  A highlighted separator
        row is inserted immediately before the first month of each such FY so the
        user can see exactly when the fund set changes.
    """
    return ExpandableMonthlyTable(rows, entity, chunk_boundary_fys=chunk_boundary_fys)


class GroupedHeader(QHeaderView):
    """Column headings with a second line above them, shared by neighbours."""

    def __init__(self, groups: List[str], parent=None):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.groups = groups
        self.setSectionsClickable(True)
        self.setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
        if parent is not None:
            # The shared heading is centred in what is visible of its columns
            parent.horizontalScrollBar().valueChanged.connect(
                lambda _: self.viewport().update())

    def sizeHint(self):
        size = super().sizeHint()
        if any(self.groups):
            size.setHeight(size.height() * 2)
        return size

    def band(self, i: int) -> QRect:
        """Where the shared heading over column `i` is drawn."""
        first = last = i
        while first and self.groups[first - 1] == self.groups[i]:
            first -= 1
        while (last + 1 < len(self.groups)
               and self.groups[last + 1] == self.groups[i]):
            last += 1
        left = self.sectionViewportPosition(first)
        right = self.sectionViewportPosition(last) + self.sectionSize(last)
        return QRect(left, 0, right - left, self.height() // 2)

    def paintSection(self, painter, rect, i):
        if not self.groups[i]:
            super().paintSection(painter, rect, i)
            return
        half = self.height() // 2
        painter.save()
        super().paintSection(painter, rect.adjusted(0, half, 0, 0), i)
        painter.restore()
        band = self.band(i)
        painter.save()
        painter.setClipRect(QRect(rect.left(), 0, rect.width(), half))
        painter.fillRect(band, QColor(GROUP_COLOURS.get(self.groups[i], "#dfe6ee")))
        painter.setPen(QColor("#8a97a5"))
        painter.drawRect(band.adjusted(0, 0, -1, -1))
        painter.setPen(QColor("#1c2b3a"))
        font = painter.font()
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(band.intersected(self.viewport().rect()),
                         Qt.AlignmentFlag.AlignCenter, self.groups[i])
        painter.restore()


GROUP_COLOURS = {"Personal": "#bcd9f5", "HUF": "#d6c1ec",
                 "Net Cash": "#f7e3a1", "FD Tax Benchmark": "#f5c6c2",
                 "Tax Saved": "#bfe6cc"}


def build_annual_table(rows: List[YearSummary], which: str) -> QTableWidget:
    """`which` is "personal", "huf" or "combined"."""
    cols = _annual_shown(which, rows)
    t = QTableWidget(len(rows), len(cols))
    t.setAlternatingRowColors(True)
    t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    t.setHorizontalHeader(GroupedHeader([c.group for c in cols], t))
    t.horizontalHeader().setSectionResizeMode(
        QHeaderView.ResizeMode.ResizeToContents)
    t.verticalHeader().hide()                   # it only repeated the year

    # Pointing at a heading explains the column
    for j, c in enumerate(cols):
        item = QTableWidgetItem(c.name)
        item.setToolTip(c.tip)
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        font = item.font()
        font.setBold(True)
        item.setFont(font)
        t.setHorizontalHeaderItem(j, item)

    for i, row in enumerate(rows):
        for j, c in enumerate(cols):
            v = c.value(row)
            item = _ro_item(c.text(row) if c.text else
                            v if isinstance(v, str) else _fmt(v), c.colour)
            if "Tax Saved" in (c.name, c.group) and v > 0:
                font = item.font()
                font.setBold(True)
                item.setFont(font)
                item.setForeground(QColor("#27ae60"))
            if c.sale:
                purse, kind = c.sale
                item.setToolTip(_sales_tip(
                    f"FY {row.year}, {_PURSES[purse]}",
                    row.sales.get(purse, []), kind,
                    row.sales_tax.get(purse, {}).get(kind, 0.0)))
            elif c.cell_tip:
                item.setToolTip(c.cell_tip(row))

            t.setItem(i, j, item)

    names = [c.name for c in cols]
    if which in _PURSES:
        def show(i, j):
            if names[j] == "Actions" and rows[i].trades.get(which):
                ActionsDialog(f"FY {rows[i].year}, {_PURSES[which]}",
                              rows[i].accounts.get(which, []),
                              rows[i].trades[which], t).open()
        t.cellDoubleClicked.connect(show)
    return t


def build_sensitivity_table(results: dict) -> QTableWidget:
    names = list(results.keys())
    cols = (["FY Year"] +
            [f"{n} - Net Cash (L)" for n in names] +
            [f"{n} - Total Corpus (L)" for n in names])
    rows = max((len(ys) for ys in results.values()), default=0)
    t = QTableWidget(rows, len(cols))
    t.setHorizontalHeaderLabels(cols)
    t.setAlternatingRowColors(True)
    t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)

    for i in range(t.rowCount()):
        t.setItem(i, 0, _ro_item(str(i + 1)))
        for j, name in enumerate(names):
            ys = results[name]
            if i < len(ys):
                r = ys[i]
                net = r.net_cash_total
                corpus = (r.corpus_debt_personal + r.corpus_equity_personal +
                          r.corpus_other_personal +
                          r.corpus_debt_huf + r.corpus_equity_huf +
                          r.corpus_other_huf)
                t.setItem(i, 1 + j, _ro_item(_fmt(net), CLR_CASH))
                t.setItem(i, 1 + len(names) + j,
                          _ro_item(_fmt(corpus), CLR_DEBT if j == 0 else CLR_EQUITY))
    return t


# ── Chart button helper ────────────────────────────────────────────────────────
def _chart_btn(label: str, slot) -> QPushButton:
    """Chart button. Wraps slot to absorb Qt's 'checked' boolean argument."""
    btn = QPushButton(f"  {label}")
    btn.setStyleSheet(
        "background:#3498db;color:white;font-weight:bold;"
        "padding:4px 12px;border-radius:4px;font-size:11px;")
    btn.clicked.connect(lambda checked=False: slot())
    return btn


def _placeholder(words: str) -> QLabel:
    ph = QLabel(words)
    ph.setAlignment(Qt.AlignmentFlag.AlignCenter)
    ph.setStyleSheet("color:#888;font-size:14px;")
    return ph


class _Job(QThread):
    """Runs `work` in a thread; then holds its result, or its exception."""

    def __init__(self, work: Callable):
        super().__init__()
        self._work, self.result, self.error = work, None, None

    def run(self):
        try:
            self.result = self._work()
        except Exception as exc:
            self.error = exc


def _calculate(state: AppState, minimise: bool) -> tuple:
    """(personal months, years, HUF months, solution, HUF draws, whether
    Minimise taxes failed). Touches no widget.

    annual_requirements is a NET target since Phase B -- cash the plan must
    leave in hand. The withdrawal schedule that delivers it is solved here,
    then projected.
    """
    from swp_planner.core.net_income_plan import project_plan
    p_monthly, p_yearly, h_monthly, _, solution = project_plan(
        state, glide_path=state.glide_path)
    huf_draws, problem = {}, False
    if minimise:
        try:
            p_monthly, p_yearly, h_monthly, solution, huf_draws = (
                optimize_withdrawal_split(
                    state, p_monthly, h_monthly, p_yearly, solution,
                    user_cap=7.5, glide_path=state.glide_path))
        except Exception:
            traceback.print_exc()
            problem = True
    return p_monthly, p_yearly, h_monthly, solution, huf_draws, problem


# ── Main window ────────────────────────────────────────────────────────────────
class MainWindow(QMainWindow):
    def __init__(self, output_dir: Path = None, user_name: str = ""):
        super().__init__()
        # ── Per-user output directory ─────────────────────────────────────────
        # Defaults to a sibling "outputs" folder if run without run.py
        self.output_dir: Path = output_dir or Path(".") / "outputs"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.user_name: str = user_name or "SWP"

        title = "SWP Financial Planner"
        if user_name:
            title += f"  –  {user_name}"
        self.setWindowTitle(title)
        self.resize(1400, 900)

        # ── 4-scenario state model ────────────────────────────────────────────
        import copy as _copy
        _s0 = empty_state()
        self.scenarios: list = [_s0, _copy.deepcopy(_s0),
                                _copy.deepcopy(_s0), _copy.deepcopy(_s0)]
        self._active_scenario_idx: int = 0
        # Per-scenario results and bookkeeping
        self._scenario_results = [None, None, None, None]
        self._scenario_yearly  = [None, None, None, None]
        self._scenario_sensitivity = [None, None, None, None]
        self._scenario_mc = [None, None, None, None]
        self._scenario_huf_draws = [{}, {}, {}, {}]
        self._scenario_info = [None, None, None, None]

        # output_dir is a window-level concept, never stored on AppState
        self._chart_windows = []         # keep references so GC doesn't kill them

        # Fields that are SHARED across all 4 scenarios.  When a shared dialog
        # saves, changes propagate from the active scenario to all others.
        self._SHARED_FIELDS = [
            'investment_date',
            'horizon_years',
            'individual_debt_chunks', 'individual_equity_chunks',
            'individual_other_chunks',
            'huf_debt_chunks', 'huf_equity_chunks', 'huf_other_chunks',
            'annual_requirements',
            'personal_income', 'huf_income',
            'windfalls', 'income_changes', 'schedule_only',
            'huf_withdrawal_chunks', 'huf_annual_requirements',
            'fd_rate_chunks', 'fd_rate',
            # NOTE: return_chunks and split_chunks are deliberately NOT shared.
            # Each scenario derives its own from its portfolio allocation yields.
        ]

        self._calculating = False
        self._close_after = False        # closed while calculating
        self._project_path = None        # where results are kept, see _keep_results
        self._setup_ui()
        self._setup_menus()
        self._metrics_job = None         # see _look_after_metrics
        self._figures_from = None        # (metrics file, its date) in use
        self._fetching = None            # the Fetch Fund Metrics window

    # ── Active-scenario property ──────────────────────────────────────────────
    # Provides backward compatibility: existing code that uses self.state
    # continues to work, transparently hitting the active scenario's AppState.
    @property
    def state(self):
        return self.scenarios[self._active_scenario_idx]

    @state.setter
    def state(self, value):
        self.scenarios[self._active_scenario_idx] = value

    @property
    def _last_results(self):
        return self._scenario_results[self._active_scenario_idx]

    @_last_results.setter
    def _last_results(self, value):
        self._scenario_results[self._active_scenario_idx] = value

    @property
    def _last_sensitivity(self):
        return self._scenario_sensitivity[self._active_scenario_idx]

    @_last_sensitivity.setter
    def _last_sensitivity(self, value):
        self._scenario_sensitivity[self._active_scenario_idx] = value

    @property
    def _last_mc(self):
        return self._scenario_mc[self._active_scenario_idx]

    @_last_mc.setter
    def _last_mc(self, value):
        self._scenario_mc[self._active_scenario_idx] = value

    @property
    def _last_yearly(self):
        return self._scenario_yearly[self._active_scenario_idx]

    @_last_yearly.setter
    def _last_yearly(self, value):
        self._scenario_yearly[self._active_scenario_idx] = value

    @property
    def _last_yearly_rows(self):
        return self._scenario_yearly[self._active_scenario_idx]

    @_last_yearly_rows.setter
    def _last_yearly_rows(self, value):
        self._scenario_yearly[self._active_scenario_idx] = value

    def _propagate_shared_fields(self):
        """Copy shared fields from the active scenario to all other scenarios."""
        import copy as _copy
        src = self.scenarios[self._active_scenario_idx]
        for i, tgt in enumerate(self.scenarios):
            if i == self._active_scenario_idx:
                continue
            for field in self._SHARED_FIELDS:
                setattr(tgt, field, _copy.deepcopy(getattr(src, field)))

    # ── UI ─────────────────────────────────────────────────────────────────────
    def _setup_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(6, 6, 6, 6)

        top = QHBoxLayout()
        top.addWidget(QLabel("Investment Date:"))
        self.date_edit = QDateEdit()
        self.date_edit.setDisplayFormat("dd-MMM-yyyy")
        self.date_edit.setCalendarPopup(True)
        inv = self.state.investment_date
        self.date_edit.setDate(QDate(inv.year, inv.month, inv.day))
        self.date_edit.dateChanged.connect(self._on_date_changed)
        top.addWidget(self.date_edit)

        top.addWidget(QLabel("  FD Rate:"))
        self.btn_fd_rate = QPushButton("Configure FD Rates...")
        self.btn_fd_rate.setStyleSheet(
            "background:#e67e22;color:white;font-weight:bold;"
            "padding:4px 12px;border-radius:3px;font-size:11px;")
        self.btn_fd_rate.clicked.connect(self._open_fd_rate_chunks)
        top.addWidget(self.btn_fd_rate)
        self.lbl_fd_rate = QLabel("")
        self.lbl_fd_rate.setStyleSheet("color:#555;font-size:10px;")
        top.addWidget(self.lbl_fd_rate)
        self._update_fd_rate_label()

        top.addStretch()
        root.addLayout(top)

        # ── Outer 4-scenario tab widget ───────────────────────────────────
        self.outer_tabs = QTabWidget()
        self.outer_tabs.currentChanged.connect(self._on_scenario_changed)
        root.addWidget(self.outer_tabs)

        # Each scenario gets its own controls and inner result tabs.
        # We store per-scenario UI refs in dicts keyed by scenario index.
        self._stabs = {}          # i → dict of inner tab layouts
        self._swidgets = {}       # i → dict of per-scenario widgets

        for si in range(4):
            scenario_w = QWidget()
            scenario_l = QVBoxLayout(scenario_w)
            scenario_l.setContentsMargins(4, 4, 4, 4)

            # ── Per-scenario toolbar ──────────────────────────────────────
            stbar = QHBoxLayout()

            btn_run = QPushButton("Run Calculations")
            btn_run.setStyleSheet(
                "QPushButton{background:#2ecc71;color:white;font-weight:bold;"
                "padding:6px 18px;border-radius:4px;}"
                "QPushButton:disabled{background:#c3c9c6;color:#f4f4f4;}")
            btn_run.clicked.connect(self._run_calculations)
            stbar.addWidget(btn_run)

            stbar.addSpacing(12)
            chk_tax = QCheckBox("Minimise taxes")
            chk_tax.setChecked(False)
            chk_tax.setToolTip(
                "Tries drawing more from the HUF, in several ways, and keeps\n"
                "whichever plan pays the least tax over its whole length.\n"
                "The cash requirement is still met. Takes up to a minute.")
            stbar.addWidget(chk_tax)
            busy = QLabel("")
            stbar.addWidget(busy)

            stbar.addStretch()
            scenario_l.addLayout(stbar)

            # ── Inner result tabs ─────────────────────────────────────────
            inner_tabs = QTabWidget()
            scenario_l.addWidget(inner_tabs)

            tabs_dict = {}
            for title_key, tab_title in [
                ("pm",    "Personal - Monthly"),
                ("py",    "Personal - Annual Summary"),
                ("hm",    "HUF - Monthly"),
                ("hy",    "HUF - Annual Summary"),
                ("ann",   "Annual Combined Summary"),
                ("sens",  "Sensitivity Analysis"),
                ("mc",    "Monte Carlo"),
                ("drift", "Allocation Glide Path"),
                ("rebal", "Rebalancing Cost"),
            ]:
                w = QWidget()
                l = QVBoxLayout(w)
                inner_tabs.addTab(w, tab_title)
                tabs_dict[title_key + "_w"] = w
                tabs_dict[title_key + "_l"] = l

            # Add placeholder messages
            placeholders = {
                "pm_l":    "Run calculations to see monthly personal SWP detail.",
                "py_l":    "Run calculations to see annual personal summary.",
                "hm_l":    "Run calculations to see monthly HUF detail.",
                "hy_l":    "Run calculations to see annual HUF summary.",
                "ann_l":   "Run calculations to see combined annual summary.",
                "sens_l":  "Use Results → Sensitivity Analysis...",
                "mc_l":    "Use Results → Monte Carlo Simulation...",
                "drift_l": "Run Advanced → Optimize Sticky Portfolio first, then Run Calculations.",
                "rebal_l": "Run Advanced → Optimize Sticky Portfolio first, then Run Calculations.",
            }
            self._placeholders = placeholders
            for key, msg in placeholders.items():
                tabs_dict[key].addWidget(_placeholder(msg))

            self._stabs[si] = tabs_dict
            self._swidgets[si] = {
                'btn_run': btn_run,
                'chk_tax_optimise': chk_tax,
                'busy': busy,
                'inner_tabs': inner_tabs,
            }

            self.outer_tabs.addTab(scenario_w, f"Option {si+1}")

        # ── Convenience aliases for the active scenario's tabs ────────────
        # These are resolved dynamically via properties so that existing
        # code (e.g. _populate_tabs) still works unchanged.
        self._update_active_tab_aliases()

        self.setStatusBar(QStatusBar())

    def _setup_menus(self):
        """The numbered menus are the steps of a plan, in order."""
        mb = self.menuBar()

        m = mb.addMenu("&File")
        self._act(m, "New",                  self._new_project)
        self._act(m, "Open...",              self._open_project)
        self._act(m, "Save...",              self._save_project)
        m.addSeparator()
        self._act(m, "Save All CSVs...",     self._save_all_csvs)
        m.addSeparator()
        self._act(m, "Quit",                 self.close)

        m = mb.addMenu("&1. My Plan")
        m.addSection("Shared by all four options")
        self._act(m, "Plan Period (start && length)...", self._open_plan_period)
        self._act(m, "Annual Income Requirement...", self._open_requirements)
        self._act(m, "Investment Schedule...", self._open_schedule)
        self._act(m, "HUF Withdrawals...",     self._open_huf_withdrawals)
        m.addSeparator()
        self._act(m, "Tax Rules (Individual && HUF)...", self._open_tax_rules)
        self._act(m, "FD Rates (tax comparison)...", self._open_fd_rate_chunks)
        m.addSeparator()
        self._accounts_menu(m)
        m.addAction(self._conservative_item())
        # The tick and the weightage take effect together, once, on leaving
        # the menu: it stays open while the two are being set.
        m.aboutToHide.connect(self._set_conservative, Qt.QueuedConnection)

        m = mb.addMenu("&2. Fund Data")
        self._act(m, "Fetch Scheme Names...",  self._fetch_scheme_names)
        self._act(m, "Fetch Fund Metrics...",  self._fetch_fund_metrics)

        m = mb.addMenu("&3. Allocation")
        m.addSection("For the option on screen")
        self._act(m, "Allocate Capital...",    self._run_capital_allocation)
        self._act(m, "View Fund Selection...", self._open_funds)

        m = mb.addMenu("&4. Results")
        m.addSection("For the option on screen")
        # click() does nothing while the button is disabled, so a second run
        # cannot start on top of one in progress.
        self._act(m, "Run Calculations", lambda: self.btn_run.click())
        m.addSeparator()
        self._act(m, "Monte Carlo Simulation...", self._run_monte_carlo)
        self._act(m, "Sensitivity Analysis...",   self._run_sensitivity)

        m = mb.addMenu("&Advanced")
        m.addSection("For the option on screen")
        self._act(m, "Optimize Sticky Portfolio...", self._run_sticky_optimization)
        self._act(m, "Glide-Path Parameters...",     self._open_glide_path_params)
        self._act(m, "Glide Path Charts...",         self._show_glide_path_charts)
        self._act(m, "Optimization Report...",       self._show_optimization_report)
        self._act(m, "Rebalancing Audit...",         self._open_rebal_constraints)
        m.addSeparator()
        self._act(m, "Evaluate && Apply Best Chunk...", self._evaluate_best_chunk)
        self._act(m, "Return Rate Chunks...",        self._open_return_rate)
        self._act(m, "Debt:Equity Split...",         self._open_split)

    def _accounts_menu(self, menu):
        sub = menu.addMenu("Accounts per Fund")
        sub.setToolTipsVisible(True)
        group = QActionGroup(self)
        self._accounts_actions = {}
        for n in range(1, MAX_ACCOUNTS + 1):
            a = sub.addAction(f"{n} account{'s' if n > 1 else ''}")
            a.setCheckable(True)
            a.setToolTip(
                "Each fund stays in one account." if n == 1 else
                f"Each fund may be held in up to {n} accounts. Units are sold\n"
                "oldest first in each account, so money reinvested in another\n"
                "one can be drawn on before older units with more gain.\n"
                "Less tax, but more trades, and often a smaller corpus.")
            a.triggered.connect(lambda _=False, n=n: self._set_accounts(n))
            group.addAction(a)
            self._accounts_actions[n] = a
        self._show_accounts()

    def _show_accounts(self):
        self._accounts_actions[self.state.accounts_per_fund].setChecked(True)

    def _set_accounts(self, n: int):
        """For all four options at once."""
        if all(s.accounts_per_fund == n for s in self.scenarios):
            return
        for s in self.scenarios:
            s.accounts_per_fund = n
        self._show_accounts()
        for si in range(4):
            self._show_results_age(si)
        self.statusBar().showMessage(
            f"Up to {n} account{'s' if n > 1 else ''} for each fund. "
            "Run Calculations on each option to see the effect.")

    def _act(self, menu, label, slot):
        a = QAction(label, self)
        a.triggered.connect(slot)
        menu.addAction(a)

    # ── Scenario management ───────────────────────────────────────────────────

    def _on_scenario_changed(self, idx):
        """Called when the user switches outer tabs."""
        self._active_scenario_idx = idx
        self._update_active_tab_aliases()

    def _update_active_tab_aliases(self):
        """
        Point the legacy self.tab_*_l / self.tab_*_w aliases to the
        active scenario's inner tab widgets, so _populate_tabs, chart
        callbacks, and other existing code works unchanged.
        """
        si = self._active_scenario_idx
        t = self._stabs[si]
        for key in ('pm', 'py', 'hm', 'hy', 'ann', 'sens', 'mc', 'drift', 'rebal'):
            setattr(self, f'tab_{key}_w', t[key + '_w'])
            setattr(self, f'tab_{key}_l', t[key + '_l'])
        # Also alias per-scenario widgets so existing code works
        sw = self._swidgets[si]
        self.btn_run = sw['btn_run']
        self.chk_tax_optimise = sw['chk_tax_optimise']
        self.lbl_busy = sw['busy']
        self.tabs = sw['inner_tabs']

    # ── Helpers ────────────────────────────────────────────────────────────────
    def _on_date_changed(self, qd: QDate):
        self.state.investment_date = date(qd.year(), qd.month(), qd.day())
        self._propagate_shared_fields()

    def _update_fd_rate_label(self):
        if self.state.fd_rate_chunks:
            parts = [f"Yr{c.year_from}-{c.year_to}: {c.fd_rate*100:.1f}%"
                     for c in self.state.fd_rate_chunks]
            self.lbl_fd_rate.setText("  " + " | ".join(parts))
        else:
            self.lbl_fd_rate.setText(f"  {self.state.fd_rate*100:.2f}%")

    def _clear_layout(self, layout):
        while layout.count():
            item = layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def _keep_chart(self, win):
        """Keep a chart window alive and show it.
        Automatically removes the reference when the window is closed/destroyed
        (WA_DeleteOnClose is True) so Matplotlib figures are freed."""
        self._chart_windows.append(win)
        win.destroyed.connect(lambda: self._chart_windows.remove(win)
                              if win in self._chart_windows else None)
        win.show()
        win.raise_()

    # ── Menu actions ───────────────────────────────────────────────────────────
    def _open_tax_rules(self):
        TaxRulesDialog(self.state, self).exec()
        self._propagate_shared_fields()

    def _open_funds(self):
        import logging
        import os
        log_path = os.environ.get("SWP_DEBUG_LOG")
        _log = logging.getLogger("main.debug")
        if log_path and not _log.handlers:
            _fh = logging.FileHandler(log_path, mode="a", encoding="utf-8")
            _fh.setFormatter(logging.Formatter("%(message)s"))
            _log.addHandler(_fh)
            _log.setLevel(logging.DEBUG)

        _log.debug("\n" + "=" * 70)
        _log.debug("_open_funds CALLED (Fund Dialog opening)")
        _log.debug(f"  chunks: {len(self.state.allocation_chunks)}")
        for i, ac in enumerate(self.state.allocation_chunks):
            d = sum(f.allocation for f in ac.funds if f.fund_type == 'debt')
            e = sum(f.allocation for f in ac.funds if f.fund_type == 'equity')
            o = sum(f.allocation for f in ac.funds if f.fund_type == 'other')
            _log.debug(f"    chunk[{i}] yr{ac.year_from}-{ac.year_to}: D={d:.2f} E={e:.2f} O={o:.2f}")

        if FundAllocationDialog(self.state, self, output_dir=self.output_dir).exec():
            _log.debug("  Fund Dialog ACCEPTED (OK clicked)")
            _log.debug(f"  chunks after dialog: {len(self.state.allocation_chunks)}")
            for i, ac in enumerate(self.state.allocation_chunks):
                d = sum(f.allocation for f in ac.funds if f.fund_type == 'debt')
                e = sum(f.allocation for f in ac.funds if f.fund_type == 'equity')
                o = sum(f.allocation for f in ac.funds if f.fund_type == 'other')
                _log.debug(f"    chunk[{i}] yr{ac.year_from}-{ac.year_to}: D={d:.2f} E={e:.2f} O={o:.2f}")
                for f in ac.funds:
                    if f.allocation > 0:
                        _log.debug(f"      {f.name[:45]:<45s} type={f.fund_type:<6s} alloc={f.allocation:.2f}")
            self._update_fd_rate_label()
        else:
            _log.debug("  Fund Dialog CANCELLED")
    def _open_requirements(self):
        RequirementsDialog(self.state, self).exec()
        self._propagate_shared_fields()
    def _open_return_rate(self):    ReturnRateDialog(self.state, parent=self).exec()
    def _open_split(self):          SplitDialog(self.state, self).exec()
    def _open_schedule(self):
        if InvestmentScheduleDialog(self.state, self).exec():
            self._propagate_shared_fields()
            for s in self.scenarios:
                s.scale_allocations(s.money_in())
    def _open_huf_withdrawals(self):
        HUFWithdrawalDialog(self.state, self).exec()
        self._propagate_shared_fields()

    def _open_glide_path_params(self):
        from swp_planner.gui.dialogs import GlidePathParametersDialog
        dlg = GlidePathParametersDialog(self.state, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            # Persist BI tolerances so the next optimization picks them up
            tols = dlg.get_tolerances()
            self.state.bi_tolerances = tols
            self.statusBar().showMessage(
                f"Glide-path parameters saved — "
                f"tolerances: ret={tols['return']*100:.3f}pp "
                f"std={tols['std_dev']*100:.3f}pp "
                f"dd={tols['max_dd']*100:.3f}pp"
            )

    def _open_rebal_constraints(self):
        from swp_planner.gui.dialogs import RebalancingConstraintsDialog
        dlg = RebalancingConstraintsDialog(self.state, self)
        dlg.exec()
    def _open_plan_period(self):
        """Start month and plan length -- previously unreachable.

        horizon_years existed, round-tripped and was honoured everywhere,
        but nothing could change it from 30. Changing either invalidates the
        computed results, so the toolbar date picker is resynced and the
        status line refreshed; the user re-runs to see the effect.
        """
        from swp_planner.gui.dialogs import PlanPeriodDialog
        dlg = PlanPeriodDialog(self.state, self)
        if not dlg.exec():
            return
        # Keep the toolbar picker in step; it holds the same field.
        inv = self.state.investment_date
        self.date_edit.blockSignals(True)
        self.date_edit.setDate(QDate(inv.year, inv.month, inv.day))
        self.date_edit.blockSignals(False)
        self._propagate_shared_fields()
        extended = getattr(dlg, "extended", [])
        if extended:
            lines = "\n".join(f"  \u2022 {label}: FY{old} \u2192 FY{new}"
                               for label, old, new in extended)
            QMessageBox.information(
                self, "Chunks extended",
                "The final chunk of each of these was extended to cover the "
                "new plan period:\n\n" + lines +
                "\n\nReview them: the last tax band, return rate or "
                "withdrawal level has been assumed to continue.")
        self._log(f"Plan period: starts {inv.isoformat()}, "
                  f"{self.state.horizon} financial years.")

    def _open_fd_rate_chunks(self):
        from swp_planner.gui.dialogs import FDRateChunksDialog
        if FDRateChunksDialog(self.state, self).exec():
            self._propagate_shared_fields()
            self._update_fd_rate_label()

    # ── Calculations ───────────────────────────────────────────────────────────
    # While the numbers are worked out in another thread, the window goes on
    # drawing but takes no input: the plan must not change underneath.
    def _while_busy(self, message: str, work: Callable):
        """`work()`, with `message` flashing next to Minimise taxes."""
        job, loop = _Job(work), QEventLoop()
        parts = self.menuBar(), self.centralWidget()
        beat = QTimer()
        shades = ["#c0392b", "#e8b4ae"]

        def flash():
            shades.reverse()
            self.lbl_busy.setStyleSheet(
                f"color:{shades[1]};font-weight:bold;padding-left:12px;")
        beat.timeout.connect(flash)
        self._calculating = True
        self.lbl_busy.setText(message)
        flash()
        for part in parts:
            part.setEnabled(False)
        try:
            job.finished.connect(loop.quit)
            beat.start(500)
            job.start()
            loop.exec()
            job.wait()
        finally:
            beat.stop()
            self._calculating = False
            self.lbl_busy.setText("")
            for part in parts:
                part.setEnabled(True)
            if self._close_after:
                QTimer.singleShot(0, self.close)
        if job.error is not None:
            raise job.error
        return job.result

    def closeEvent(self, event):  # noqa: N802
        if self._calculating:
            self._close_after = True
            self.statusBar().showMessage("Closing when the calculation ends...")
            event.ignore()
            return
        super().closeEvent(event)

    def _no_money(self, title: str) -> bool:
        """Whether the investment schedule is still empty; says so if it is."""
        if not self.state.schedule_only or self.state.money_in() > 0:
            return False
        QMessageBox.information(
            self, title,
            "The plan has no money yet. Enter when it goes in, and how "
            "much, in My Plan \u2192 Investment Schedule.")
        return True

    def _run_calculations(self):
        if self._calculating:
            return
        if self._no_money("Run Calculations"):
            return
        self.btn_run.setEnabled(False)
        self.statusBar().showMessage("Calculating...")

        # ── Debug logging ──────────────────────────────────────────────
        import logging
        import os
        log_path = os.environ.get("SWP_DEBUG_LOG")
        if log_path:
            _log = logging.getLogger("main.debug")
            _fh = logging.FileHandler(log_path, mode="a", encoding="utf-8")
            _fh.setFormatter(logging.Formatter("%(message)s"))
            _log.addHandler(_fh)
            _log.setLevel(logging.DEBUG)
            _log.debug("\n" + "=" * 70)
            _log.debug("_run_calculations CALLED")
            _log.debug(f"  allocation_chunks: {len(self.state.allocation_chunks)}")
            for i, ac in enumerate(self.state.allocation_chunks):
                d = sum(f.allocation for f in ac.funds if f.fund_type == 'debt')
                e = sum(f.allocation for f in ac.funds if f.fund_type == 'equity')
                o = sum(f.allocation for f in ac.funds if f.fund_type == 'other')
                _log.debug(f"    chunk[{i}] yr{ac.year_from}-{ac.year_to}: "
                            f"D={d:.2f} E={e:.2f} O={o:.2f}")
                for f in ac.funds:
                    if f.allocation > 0:
                        _log.debug(f"      {f.name[:45]:<45s} type={f.fund_type:<6s} "
                                    f"alloc={f.allocation:.2f}")
            _log.debug(f"  state.funds: {len(self.state.funds)} entries")
            fd = sum(f.allocation for f in self.state.funds if f.fund_type == 'debt')
            fe = sum(f.allocation for f in self.state.funds if f.fund_type == 'equity')
            fo = sum(f.allocation for f in self.state.funds if f.fund_type == 'other')
            _log.debug(f"    flat: D={fd:.2f} E={fe:.2f} O={fo:.2f}")
            _log.debug(f"  return_chunks: {[(c.year_from, c.year_to, c.annual_return) for c in self.state.return_chunks]}")


        # ── Diagnostic logging before engine run ──────────────────────────
        import logging as _clo
        import os as _cos
        _clog = _clo.getLogger("main.calc")
        _clog.setLevel(_clo.DEBUG)
        _clp = _cos.environ.get("SWP_DEBUG_LOG")
        if _clp and not _clog.handlers:
            _cfh = _clo.FileHandler(_clp, mode="a", encoding="utf-8")
            _cfh.setFormatter(_clo.Formatter("%(message)s"))
            _clog.addHandler(_cfh)
        _clog.debug("\n" + "="*70)
        _clog.debug("RUN CALCULATIONS — glide_path and chunk state:")
        _gp = self.state.glide_path
        _clog.debug(f"  state.glide_path is None: {_gp is None}")
        if _gp is not None:
            _trans = sorted(_gp.transition_years())
            _clog.debug(f"  transition_years: {_trans}  (empty = flat/broken)")
            for _yr in [1, 10, 11, 20, 21, 30]:
                _yw = _gp.weights_for_year(_yr)
                _clog.debug(
                    f"  yr{_yr}: {len(_yw)} funds  "
                    f"top={sorted(_yw.items(),key=lambda x:-x[1])[:2] if _yw else 'EMPTY'}"
                )
        for _i, _c in enumerate(self.state.allocation_chunks or []):
            _tw = _c.target_weights or {}
            _tr = getattr(_c, "_type_ratios", {})
            _same = all(
                _c2.target_weights == _tw
                for _c2 in self.state.allocation_chunks
            ) if len(self.state.allocation_chunks) > 1 else False
            _clog.debug(
                f"  Chunk {_i+1} Yr{_c.year_from}-{_c.year_to}: "
                f"{len(_tw)} target_weights  _type_ratios={_tr}  ALL_SAME={_same}"
            )

        try:
            # Nothing in the app sets HUF draws by year except the option
            # below, which used to leave its own behind in saved projects.
            self.state.huf_annual_requirements = {}
            minimise = bool(self.chk_tax_optimise.isChecked()
                            and self.state.huf_withdrawal_chunks)
            (p_monthly, p_yearly, h_monthly, solution, huf_draws,
             problem) = self._while_busy(
                f"Calculating the {self.state.horizon}-year cash flow",
                lambda: _calculate(self.state, minimise))
            if problem:
                QMessageBox.warning(
                    self, "Tax Optimisation Skipped",
                    "The tax minimisation optimizer encountered an error "
                    "and was skipped.\n\n"
                    "Results shown use the standard (unoptimised) "
                    "withdrawal schedule.\n\n"
                    "You can uncheck 'Minimise taxes' or adjust HUF "
                    "withdrawal settings and try again.")

            self._scenario_huf_draws[self._active_scenario_idx] = huf_draws
            self._last_yearly  = p_yearly
            self._last_results = (p_monthly, p_yearly, h_monthly, p_yearly)
            self._last_yearly_rows = p_yearly
            self._scenario_info[self._active_scenario_idx] = dict(
                print_=results_file.fingerprint(self.state.to_dict()),
                minimise=self.chk_tax_optimise.isChecked(),
                saved_at=dt.datetime.now().isoformat(timespec="minutes"))
            self._populate_tabs(p_monthly, p_yearly, h_monthly)
            self._show_results_age(self._active_scenario_idx)
            self._keep_results(self._active_scenario_idx)
            self.statusBar().showMessage(
                f"Done. "
                f"{len(p_monthly)} personal months, {len(h_monthly)} HUF months.")
            if solution.shortfalls:
                worst = solution.worst_year()
                QMessageBox.warning(
                    self, "Plan Falls Short",
                    f"The plan cannot meet its target in "
                    f"{len(solution.shortfalls)} year(s). The worst is "
                    f"FY{worst}, short by {solution.shortfalls[worst]:.2f} L.")
        except Exception:
            QMessageBox.critical(self, "Calculation Error", traceback.format_exc())
            self.statusBar().showMessage("Error.")
        finally:
            self.btn_run.setEnabled(True)

    def _populate_tabs(self, p_monthly, p_yearly, h_monthly):
        for l in (self.tab_pm_l, self.tab_py_l, self.tab_hm_l, self.tab_hy_l,
                  self.tab_ann_l, self.tab_drift_l, self.tab_rebal_l):
            self._clear_layout(l)

        # ── Personal Monthly ──
        hdr = QHBoxLayout()
        hdr.addWidget(QLabel(
            f"Personal SWP - {len(p_monthly)} months (FY 1-{self.state.horizon}).  "
            "April rows: red = tax paid.  All amounts Rs Lakhs."))
        hdr.addStretch()
        hdr.addWidget(_chart_btn("Show Chart", lambda: self._show_chart_pm(p_monthly)))
        hdr_w = QWidget(); hdr_w.setLayout(hdr)
        self.tab_pm_l.addWidget(hdr_w)
        _p_chunk_bfys = [ac.year_from for ac in self.state.allocation_chunks[1:]]             if len(getattr(self.state, "allocation_chunks", [])) > 1 else []
        self.tab_pm_l.addWidget(build_monthly_table(p_monthly, "personal",
                                                    chunk_boundary_fys=_p_chunk_bfys))

        # ── Personal Annual ──
        hdr2 = QHBoxLayout()
        hdr2.addWidget(QLabel(
            "Personal - by financial year. Tax is paid the following April. (Rs Lakhs)"))
        hdr2.addStretch()
        hdr2.addWidget(_chart_btn("Show Chart", lambda: self._show_chart_py(p_yearly)))
        hdr2_w = QWidget(); hdr2_w.setLayout(hdr2)
        self.tab_py_l.addWidget(hdr2_w)
        self.tab_py_l.addWidget(build_annual_table(p_yearly, "personal"))

        # ── HUF Monthly ──
        hdr3 = QHBoxLayout()
        hdr3.addWidget(QLabel(
            f"HUF - {len(h_monthly)} months.  All amounts Rs Lakhs."))
        hdr3.addStretch()
        hdr3.addWidget(_chart_btn("Show Chart", lambda: self._show_chart_hm(h_monthly)))
        hdr3_w = QWidget(); hdr3_w.setLayout(hdr3)
        self.tab_hm_l.addWidget(hdr3_w)
        _h_chunk_bfys = [ac.year_from for ac in self.state.allocation_chunks[1:]]             if len(getattr(self.state, "allocation_chunks", [])) > 1 else []
        self.tab_hm_l.addWidget(build_monthly_table(h_monthly, "huf",
                                                    chunk_boundary_fys=_h_chunk_bfys))

        # ── HUF Annual ──
        hdr_hy = QHBoxLayout()
        hdr_hy.addWidget(QLabel(
            "HUF - by financial year. Tax is paid the following April. (Rs Lakhs)"))
        hdr_hy.addStretch()
        hdr_hy.addWidget(_chart_btn("Show Chart", lambda: self._show_chart_hy(p_yearly)))
        hdr_hy_w = QWidget(); hdr_hy_w.setLayout(hdr_hy)
        self.tab_hy_l.addWidget(hdr_hy_w)
        self.tab_hy_l.addWidget(build_annual_table(p_yearly, "huf"))

        # ── Combined Annual ──
        hdr4 = QHBoxLayout()
        hdr4.addWidget(QLabel("30-Year Combined Annual Summary (Rs Lakhs)"))
        hdr4.addStretch()
        hdr4.addWidget(_chart_btn("Show Chart", lambda: self._show_chart_ann(p_yearly)))
        hdr4_w = QWidget(); hdr4_w.setLayout(hdr4)
        self.tab_ann_l.addWidget(hdr4_w)
        self.tab_ann_l.addWidget(build_annual_table(p_yearly, "combined"))
        self._add_kpi_strip(p_yearly)

        # ── Allocation Glide Path tab ──
        gp = self.state.glide_path
        if gp is not None and not gp.is_flat():
            hdr_gp = QHBoxLayout()
            hdr_gp.addWidget(QLabel(
                f"Portfolio allocation glide path — "
                f"{len(gp.transition_years())} transition year(s). "
                "Open chart window for interactive views."
            ))
            hdr_gp.addStretch()
            hdr_gp.addWidget(_chart_btn(
                "Open Drift Chart",
                lambda: self._show_chart_drift(gp)
            ))
            hdr_gp_w = QWidget(); hdr_gp_w.setLayout(hdr_gp)
            self.tab_drift_l.addWidget(hdr_gp_w)
            self.tab_drift_l.addWidget(self._build_glide_path_table(gp))
        else:
            msg = QLabel(
                "No glide path available.\n\n"
                "Run Advanced → Optimize Sticky Portfolio to generate a glide path,\n"
                "then click Run Calculations."
            )
            msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
            msg.setStyleSheet("color:#888;font-size:13px;")
            self.tab_drift_l.addWidget(msg)

        # ── Rebalancing Cost tab ──
        has_rebal = gp is not None and any(
            r.rebalance_tax_paid + getattr(r, 'rebalance_exit_loads', 0.0) > 0
            for r in p_yearly
        )
        if has_rebal:
            total_rebal_tax   = sum(r.rebalance_tax_paid for r in p_yearly)
            total_exit_loads  = sum(getattr(r, 'rebalance_exit_loads', 0.0) for r in p_yearly)
            total_rebal       = total_rebal_tax + total_exit_loads
            total_tax         = sum(r.tax_personal for r in p_yearly)
            total_saved       = sum(saved(r) for r in p_yearly)
            hdr_rb = QHBoxLayout()
            hdr_rb.addWidget(QLabel(
                f"30-yr rebalancing cost: ₹{total_rebal:.2f}L  "
                f"(tax ₹{total_rebal_tax:.2f}L + exit loads ₹{total_exit_loads:.2f}L)  |  "
                f"Total 30-yr tax: ₹{total_tax:.2f}L  |  "
                f"Total 30-yr savings vs FD: ₹{total_saved:.2f}L"
            ))
            hdr_rb.addStretch()
            hdr_rb.addWidget(_chart_btn(
                "Open Rebalancing Chart",
                lambda _gp=gp, _yr=p_yearly: self._show_chart_rebal(_gp, _yr)
            ))
            hdr_rb_w = QWidget(); hdr_rb_w.setLayout(hdr_rb)
            self.tab_rebal_l.addWidget(hdr_rb_w)
            self.tab_rebal_l.addWidget(self._build_rebal_table(p_yearly))
        else:
            msg2 = QLabel(
                "No rebalancing activity detected.\n\n"
                "Rebalancing costs appear here after running\n"
                "Advanced → Optimize Sticky Portfolio, then Run Calculations."
            )
            msg2.setAlignment(Qt.AlignmentFlag.AlignCenter)
            msg2.setStyleSheet("color:#888;font-size:13px;")
            self.tab_rebal_l.addWidget(msg2)

    def _add_kpi_strip(self, yearly):
        if not yearly:
            return
        last = yearly[-1]
        strip = QGroupBox("30-Year End Summary")
        sl = QHBoxLayout(strip)

        def kpi(lbl, val, colour, tooltip=""):
            w = QWidget()
            vl = QVBoxLayout(w)
            num = QLabel(f"Rs {val:,.1f}L")
            num.setFont(QFont("", 16, QFont.Weight.Bold))
            num.setStyleSheet(f"color:{colour};")
            tag = QLabel(lbl)
            tag.setStyleSheet("color:#555;font-size:11px;")
            if tooltip:
                num.setToolTip(tooltip)
                tag.setToolTip(tooltip)
            vl.addWidget(num, alignment=Qt.AlignmentFlag.AlignCenter)
            vl.addWidget(tag, alignment=Qt.AlignmentFlag.AlignCenter)
            return w

        p_corpus = (last.corpus_debt_personal + last.corpus_equity_personal +
                    last.corpus_other_personal)
        h_corpus = (last.corpus_debt_huf + last.corpus_equity_huf +
                    last.corpus_other_huf)
        total_tax        = sum(y.tax_personal         for y in yearly)
        total_rebal_tax  = sum(y.rebalance_tax_paid   for y in yearly)
        total_rebal_loads = sum(y.rebalance_exit_loads for y in yearly)
        total_saved      = sum(saved(y) for y in yearly)
        total_net_cash   = sum(y.net_cash_total       for y in yearly)

        sl.addWidget(kpi("Personal Corpus (Yr 30)", p_corpus,  "#2980b9"))
        sl.addWidget(kpi("HUF Corpus (Yr 30)",       h_corpus,  "#8e44ad"))
        sl.addWidget(kpi("Total Tax Paid (30 yrs)",  total_tax, "#c0392b"))
        sl.addWidget(kpi(
            "Rebalancing Tax Paid",
            total_rebal_tax,
            "#d35400",
            tooltip=(
                "Total income tax paid specifically due to chunk-boundary "
                "rebalancing gains over the plan (Rs Lakhs). "
                "= portion of Total Tax Paid attributable to gains realised "
                "when switching fund allocations at chunk boundaries. "
                "This is the switching cost of your allocation strategy -- "
                "the tax you pay to rebalance rather than for SWP withdrawals."
            )
        ))
        if total_rebal_loads > 0:
            sl.addWidget(kpi(
                "Glide-Path Exit Loads",
                total_rebal_loads,
                "#8e44ad",
                tooltip=(
                    "Total exit loads paid during glide-path micro-rebalancing "
                    "over the plan (Rs Lakhs). Applies to lots redeemed within "
                    "12 months of purchase during an inter-chunk rebalancing step."
                )
            ))
        sl.addWidget(kpi("Total Tax Saved vs FD",   total_saved,        "#27ae60"))
        sl.addWidget(kpi("Net Cash - Year 30",       last.net_cash_total,"#e67e22"))
        sl.addWidget(kpi("Total Net Cash (30 yrs)", total_net_cash,     "#16a085"))
        self.tab_ann_l.addWidget(strip)

    # ── Chart launchers ────────────────────────────────────────────────────────
    def _show_chart_pm(self, rows):
        from swp_planner.gui.chart_dialog import PersonalMonthlyChart
        self._keep_chart(PersonalMonthlyChart(rows, self))

    def _show_chart_py(self, rows):
        from swp_planner.gui.chart_dialog import PersonalAnnualChart
        self._keep_chart(PersonalAnnualChart(rows, self))

    def _show_chart_hm(self, rows):
        from swp_planner.gui.chart_dialog import HUFMonthlyChart
        self._keep_chart(HUFMonthlyChart(rows, self))

    def _show_chart_hy(self, rows):
        from swp_planner.gui.chart_dialog import HUFAnnualChart
        self._keep_chart(HUFAnnualChart(rows, self))

    def _show_chart_ann(self, rows):
        from swp_planner.gui.chart_dialog import AnnualSummaryChart
        self._keep_chart(AnnualSummaryChart(rows, self))

    def _show_chart_sens(self, results):
        from swp_planner.gui.chart_dialog import SensitivityChart
        self._keep_chart(SensitivityChart(results, self))

    def _show_chart_mc(self, results):
        from swp_planner.gui.chart_dialog import MonteCarloChart
        self._keep_chart(MonteCarloChart(results, self))

    def _show_optimization_report(self):
        """Open the post-optimization report dialog."""
        if not _OPT_REPORT_AVAILABLE:
            QMessageBox.warning(self, "Not Available",
                "optimization_report.py not found in the project directory.")
            return
        gp = self.state.glide_path
        if gp is None:
            QMessageBox.information(
                self, "No Optimization",
                "No glide path available.\n\n"
                "Run Advanced \u2192 Optimize Sticky Portfolio first.")
            return
        yearly = getattr(self, "_last_yearly", None)
        show_optimization_report(self.state, yearly_rows=yearly, parent=self)

    def _show_chart_drift(self, glide_path):
        from swp_planner.gui.chart_dialog import AllocationDriftChart
        self._keep_chart(AllocationDriftChart(glide_path, self.state, self))

    def _show_chart_rebal(self, glide_path, yearly_rows):
        from swp_planner.gui.chart_dialog import RebalancingCostChart
        self._keep_chart(RebalancingCostChart(yearly_rows, glide_path, self.state, self))

    def _build_glide_path_table(self, gp) -> QTableWidget:
        """Mini table showing weight changes at each transition year."""
        from PySide6.QtWidgets import QTableWidget, QTableWidgetItem
        trans = gp.transition_years()
        if not trans:
            t = QTableWidget(1, 1)
            t.setItem(0, 0, QTableWidgetItem("No transitions — flat glide path."))
            return t

        # Columns: Year | Fund | Prior Weight | New Weight | Change
        cols = ["Year", "Fund", "Prior Weight %", "New Weight %", "Change (pp)"]
        rows_data = []
        for y in sorted(trans):
            curr = gp.weights_for_year(y)
            prev = gp.weights_for_year(y - 1) if y > 1 else curr
            all_keys = sorted(set(curr.keys()) | set(prev.keys()))
            for fn in all_keys:
                cw = curr.get(fn, 0.0)
                pw = prev.get(fn, 0.0)
                delta = cw - pw
                if abs(delta) > 0.001:
                    rows_data.append((y, fn, pw * 100, cw * 100, delta * 100))

        t = QTableWidget(len(rows_data), len(cols))
        t.setHorizontalHeaderLabels(cols)
        t.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for c in (0, 2, 3, 4):
            t.horizontalHeader().setSectionResizeMode(
                c, QHeaderView.ResizeMode.ResizeToContents)
        t.setAlternatingRowColors(True)
        t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        t.setMaximumHeight(320)

        for i, (yr, fn, pw, cw, delta) in enumerate(rows_data):
            def _it(txt, bold=False):
                item = QTableWidgetItem(txt)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if bold:
                    f = QFont(); f.setBold(True); item.setFont(f)
                return item

            t.setItem(i, 0, _it(str(yr)))
            t.setItem(i, 1, _it(fn))
            t.setItem(i, 2, _it(f"{pw:.2f}%"))
            t.setItem(i, 3, _it(f"{cw:.2f}%"))
            delta_item = _it(f"{delta:+.2f}pp", bold=abs(delta) > 5)
            delta_item.setForeground(QColor("#27ae60") if delta > 0 else QColor("#c0392b"))
            t.setItem(i, 4, delta_item)
        return t

    def _build_rebal_table(self, yearly_rows) -> QTableWidget:
        """Table showing per-year rebalancing tax and exit loads."""
        from PySide6.QtWidgets import QTableWidget, QTableWidgetItem
        cols = ["FY", "Rebal Tax (₹L)", "Exit Loads (₹L)", "Total Cost (₹L)",
                "Regular Tax (₹L)", "Rebal % of Tax"]
        t = QTableWidget(len(yearly_rows), len(cols))
        t.setHorizontalHeaderLabels(cols)
        t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        t.setAlternatingRowColors(True)
        t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        t.setMaximumHeight(360)

        for i, r in enumerate(yearly_rows):
            rt   = r.rebalance_tax_paid
            el   = getattr(r, 'rebalance_exit_loads', 0.0)
            cost = rt + el
            reg  = r.tax_personal - rt
            pct  = 100 * cost / max(r.tax_personal, 1e-9) if r.tax_personal > 0 else 0.0

            def _it(txt, highlight=False):
                item = QTableWidgetItem(txt)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if highlight:
                    item.setBackground(QColor("#fff3e0"))
                return item

            t.setItem(i, 0, _it(str(r.year)))
            t.setItem(i, 1, _it(f"{rt:.3f}",   highlight=(rt > 0)))
            t.setItem(i, 2, _it(f"{el:.3f}",   highlight=(el > 0)))
            t.setItem(i, 3, _it(f"{cost:.3f}", highlight=(cost > 0)))
            t.setItem(i, 4, _it(f"{reg:.3f}"))
            pct_item = _it(f"{pct:.1f}%", highlight=(pct > 10))
            if pct > 20:
                pct_item.setForeground(QColor("#c0392b"))
            t.setItem(i, 5, pct_item)
        return t

    def _build_mc_table(self, res) -> QTableWidget:
        """Inline summary table shown in the Monte Carlo tab."""
        cols = ["FY", "P5 Corpus", "P25 Corpus", "Median Corpus",
                "P75 Corpus", "P95 Corpus", "Det. Corpus",
                "P5 Net Cash", "Median Cash", "Det. Cash", "Ruin %"]
        t = QTableWidget(30, len(cols))
        t.setHorizontalHeaderLabels(cols)
        t.setAlternatingRowColors(True)
        t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)

        CLR_RISK  = QColor("#fdecea")
        CLR_MED   = QColor("#eaf4fb")
        CLR_UP    = QColor("#eafaf1")

        for i, fy in enumerate(res.fy_labels):
            rp = res.ruin_by_fy[i]
            row_bg = CLR_RISK if rp > 0.05 else None

            def it(txt, bg=None):
                item = QTableWidgetItem(txt)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if bg: item.setBackground(bg)
                return item

            t.setItem(i, 0,  it(str(fy), row_bg))
            t.setItem(i, 1,  it(f"{res.corpus_p5[i]:,.0f}",
                                 CLR_RISK if res.corpus_p5[i] < 50 else row_bg))
            t.setItem(i, 2,  it(f"{res.corpus_p25[i]:,.0f}", row_bg))
            t.setItem(i, 3,  it(f"{res.corpus_p50[i]:,.0f}", CLR_MED))
            t.setItem(i, 4,  it(f"{res.corpus_p75[i]:,.0f}", row_bg))
            t.setItem(i, 5,  it(f"{res.corpus_p95[i]:,.0f}", CLR_UP))
            t.setItem(i, 6,  it(f"{res.corpus_det[i]:,.0f}", row_bg))
            t.setItem(i, 7,  it(f"{res.cash_p5[i]:,.1f}",   row_bg))
            t.setItem(i, 8,  it(f"{res.cash_p50[i]:,.1f}",  CLR_MED))
            t.setItem(i, 9,  it(f"{res.cash_det[i]:,.1f}",  row_bg))
            ruin_item = it(f"{rp*100:.1f}%", CLR_RISK if rp > 0 else None)
            if rp > 0:
                ruin_item.setForeground(QColor("#c0392b"))
                f = QFont(); f.setBold(True); ruin_item.setFont(f)
            t.setItem(i, 10, ruin_item)
        return t

    def _build_marginal_ruin_panel(self, res) -> QWidget:
        """
        Detailed panel for the marginal ruin path:
        the best-performing (highest cumulative return) simulation that still
        results in personal corpus depletion.  This is the most instructive
        near-miss — it shows the best-case sequence of returns that still fails.
        """
        import numpy as np

        geom_ret = float(np.exp(np.log1p(res.marginal_ruin_returns).mean()) - 1)

        container = QGroupBox(
            f"⚠  Marginal Ruin Path Detail  —  "
            f"Simulation #{res.marginal_ruin_idx + 1}  |  "
            f"Ruin in FY {res.marginal_ruin_fy}  |  "
            f"Geometric mean return: {geom_ret*100:.3f}%  "
            f"(best performer among all {int(res.ruin_probability * res.n_sims):,} ruined paths)"
        )
        container.setStyleSheet(
            "QGroupBox { font-weight:bold; color:#c0392b; "
            "border:2px solid #c0392b; border-radius:5px; margin-top:8px; padding-top:6px; }"
            "QGroupBox::title { subcontrol-origin:margin; left:10px; padding:0 4px; }"
        )
        layout = QVBoxLayout(container)

        # Explanation label
        expl = QLabel(
            "This path had the highest cumulative portfolio return among all simulations that still depleted "
            "the personal corpus.  The sequence-of-returns effect is visible: even with an above-average "
            f"geometric mean return of {geom_ret*100:.3f}%, an unfavourable sequence of early low / negative "
            "returns forced excess withdrawals from a shrunken corpus, creating a death spiral."
        )
        expl.setWordWrap(True)
        expl.setStyleSheet("color:#555;font-size:11px;padding:2px 4px 6px 4px;")
        layout.addWidget(expl)

        # Year-by-year table
        cols = ["FY", "Annual Return (%)", "Corpus (Total)", "vs Deterministic", "vs Median P50"]
        t = QTableWidget(30, len(cols))
        t.setHorizontalHeaderLabels(cols)
        t.setAlternatingRowColors(True)
        t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        t.setMaximumHeight(520)

        CLR_BAD   = QColor("#fdecea")
        CLR_GOOD  = QColor("#eafaf1")
        CLR_WARN  = QColor("#fef9e7")
        CLR_RUIN  = QColor("#c0392b")

        # MC_FIXED_HORIZON, not the plan horizon: Monte Carlo output is
        # 30-element until Phase D, and run_monte_carlo() refuses any other
        # horizon rather than silently truncating.
        from swp_planner.simulation.monte_carlo import MC_FIXED_HORIZON
        for i in range(MC_FIXED_HORIZON):
            fy       = i + 1
            ret_pct  = res.marginal_ruin_returns[i] * 100
            corpus   = res.marginal_ruin_corpus[i]
            det      = res.corpus_det[i]
            med      = res.corpus_p50[i]
            vs_det   = corpus - det
            vs_med   = corpus - med
            is_ruin  = (fy == res.marginal_ruin_fy)

            # Row background: red at ruin year, warning for bad return years
            if is_ruin:
                row_bg = CLR_BAD
            elif ret_pct < float(res.marginal_ruin_returns.mean() * 100) - 1:
                row_bg = CLR_WARN   # below-average return year
            else:
                row_bg = None

            def ri(txt, bg=None, bold=False, fg=None):
                item = QTableWidgetItem(txt)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if bg:  item.setBackground(bg)
                if fg:  item.setForeground(fg)
                if bold:
                    f = QFont(); f.setBold(True); item.setFont(f)
                return item

            t.setItem(i, 0, ri(str(fy), row_bg, bold=is_ruin,
                               fg=QColor("#c0392b") if is_ruin else None))

            ret_item = ri(f"{ret_pct:+.3f}%", row_bg,
                          bold=(ret_pct < 0),
                          fg=QColor("#c0392b") if ret_pct < 0 else
                             QColor("#27ae60") if ret_pct > geom_ret * 100 else None)
            t.setItem(i, 1, ret_item)

            corp_item = ri(f"{corpus:,.1f}", row_bg, bold=is_ruin,
                           fg=QColor("#c0392b") if corpus < 50 else None)
            t.setItem(i, 2, corp_item)

            t.setItem(i, 3, ri(
                f"{vs_det:+,.1f}", row_bg,
                fg=QColor("#c0392b") if vs_det < 0 else QColor("#27ae60")
            ))
            t.setItem(i, 4, ri(
                f"{vs_med:+,.1f}", row_bg,
                fg=QColor("#c0392b") if vs_med < 0 else QColor("#27ae60")
            ))

            # Annotate the ruin row
            if is_ruin:
                t.item(i, 0).setToolTip(f"Personal corpus depleted in FY {fy}")
                for j in range(len(cols)):
                    if t.item(i, j):
                        t.item(i, j).setBackground(CLR_BAD)

        layout.addWidget(t)
        return container
    def _planned_state(self):
        """The state as last calculated: with the HUF draws that 'Minimise
        taxes' chose, if it chose any."""
        import copy as _copy
        st = _copy.copy(self.state)
        st.huf_annual_requirements = dict(
            self._scenario_huf_draws[self._active_scenario_idx])
        return st

    def _run_sensitivity(self):
        dlg = SensitivityDialog(self.state, self)
        if not dlg.exec():
            return
        scenarios = dlg.get_scenarios()
        if not scenarios:
            return
        try:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                results = run_sensitivity(
                    self._planned_state(), scenarios,
                    glide_path=self.state.glide_path)
            finally:
                QApplication.restoreOverrideCursor()
            self._last_sensitivity = results
            self._clear_layout(self.tab_sens_l)

            hdr = QHBoxLayout()
            hdr.addWidget(QLabel(
                f"{len(results)} scenarios (Base + {len(results)-1} alternates). Rs Lakhs."))
            hdr.addStretch()
            hdr.addWidget(_chart_btn("Show Chart",
                                     lambda: self._show_chart_sens(self._last_sensitivity)))
            hdr_w = QWidget(); hdr_w.setLayout(hdr)
            self.tab_sens_l.addWidget(hdr_w)
            self.tab_sens_l.addWidget(build_sensitivity_table(results))
            self.tabs.setCurrentWidget(self.tab_sens_w)
        except Exception:
            import traceback
            QMessageBox.critical(self, "Error", traceback.format_exc())

    def _run_monte_carlo(self):

        dlg = MonteCarloDialog(self.state, self)
        if not dlg.exec():
            return

        n_sims, sigma_override, floor_multiplier, cap_multiplier, seed, \
            use_bootstrap, block_length = dlg.get_params()

        method_str = (f"Block Bootstrap (block={block_length}yr)"
                      if use_bootstrap else "Log-Normal")

        # ── Progress dialog ───────────────────────────────────────────────────
        prog = QProgressDialog(
            f"Running {n_sims:,} Monte Carlo simulations [{method_str}]…",
            None,           # no Cancel button
            0, 6,           # determinate: 6 named stages
            self,
        )
        prog.setWindowTitle("Monte Carlo Simulation")
        prog.setWindowModality(Qt.WindowModal)
        prog.setMinimumDuration(0)
        prog.setMinimumWidth(420)
        prog.setValue(0)
        prog.show()
        QApplication.processEvents()

        def _stage(msg: str, step: int) -> None:
            """Update progress dialog label + bar and flush the event queue."""
            print(msg, flush=True)
            prog.setLabelText(msg)
            prog.setValue(step)
            QApplication.processEvents()

        # ── Run directly on the main thread ──────────────────────────────────
        # Previously this used a QThread + spin-wait (worker.wait(50 ms)).
        # That pattern blocks the main thread during each 50 ms wait slice,
        # preventing signals from the worker being delivered, so the progress
        # dialog never updated and prints were buffered.  Running directly on
        # the main thread with QApplication.processEvents() between stages is
        # simpler and gives immediate, reliable feedback.
        try:
            from swp_planner.simulation.monte_carlo import (
                MonteCarloHorizonUnsupported,
                _fetch_debt_index_annual_returns,
                _fetch_nifty50_annual_returns,
                run_monte_carlo,
            )

            self.statusBar().showMessage(f"Running Monte Carlo [{method_str}]…")

            eq_hist = dbt_hist = None
            if use_bootstrap:
                _stage("Fetching Nifty 50 NAV history…", 1)
                eq_hist = _fetch_nifty50_annual_returns()

                _stage("Loading Debt Index data…", 2)
                dbt_hist = _fetch_debt_index_annual_returns()

                if eq_hist is not None and dbt_hist is not None:
                    _stage(f"Running {n_sims:,} bootstrap simulations…", 3)
                else:
                    _stage(
                        f"Running {n_sims:,} log-normal simulations "
                        f"(data fetch failed)…", 3)
            else:
                _stage(f"Running {n_sims:,} log-normal simulations…", 3)

            _stage("Computing 30-year corpus paths…", 4)

            # Monte Carlo stress-tests the schedule the deterministic solve
            # chose; it does not re-plan per path. Without this it would read
            # the NET target as a gross withdrawal. Solved here rather than
            # kept from Run Calculations: the inputs, or the option tab, may
            # have changed since.
            plan_state = self._planned_state()
            from swp_planner.core.net_income_plan import project_plan
            *_, _sol = project_plan(plan_state)
            mc_kwargs = dict(
                n_sims=n_sims, sigma_override=sigma_override,
                floor_multiplier=floor_multiplier,
                cap_multiplier=cap_multiplier,
                seed=seed, use_bootstrap=use_bootstrap, block_length=block_length,
                gross_schedule=_sol.gross,
                transition_plan=_sol.transition_plan,
            )
            res = run_monte_carlo(plan_state, **mc_kwargs)

            _stage("Calculating percentiles & ruin statistics…", 5)
            _stage("Done.", 6)

        except MonteCarloHorizonUnsupported as exc:
            # Not a crash: the module refuses a horizon its 30-element arrays
            # cannot represent, rather than returning thirty numbers for a
            # plan of another length. Lifting this is Phase D.
            prog.close()
            QMessageBox.warning(self, "Monte Carlo unavailable", str(exc))
            self.statusBar().showMessage(
                "Monte Carlo unavailable at this plan length.")
            return
        except Exception:
            prog.close()
            QMessageBox.critical(self, "Monte Carlo Error", traceback.format_exc())
            self.statusBar().showMessage("Monte Carlo error.")
            return

        prog.close()
        try:
            self._last_mc = res
            self._clear_layout(self.tab_mc_l)

            # Header strip
            hdr = QHBoxLayout()
            rp   = res.ruin_probability * 100
            rp_colour = "#c0392b" if rp > 5 else "#e67e22" if rp > 1 else "#27ae60"
            # Build method details string
            if res.method_used == "block_bootstrap":
                method_detail = (
                    f"<b>Block Bootstrap</b> (block={res.block_length}yr  |  "
                    f"Nifty50: {res.n_equity_years}yr  |  "
                    f"Debt idx: {res.n_debt_years}yr history)"
                )
            else:
                method_detail = (
                    f"<b>Log-Normal</b>  |  σ = {res.sigma_used*100:.2f}%"
                    + (" <i>(bootstrap data unavailable)</i>"
                       if use_bootstrap else "")
                )
            # Build per-chunk band summary for display (HANDOVER 2.2:
            # floor AND cap; getattr keeps this readable against an
            # MCResults pickled before caps existed).
            _floor_parts = []
            _caps = getattr(res, 'caps', None)
            if hasattr(res, 'floors') and hasattr(res, 'sigmas'):
                seen = {}
                from swp_planner.simulation.monte_carlo import MC_FIXED_HORIZON
                for fy in range(MC_FIXED_HORIZON):
                    fl = res.floors[fy]
                    cp = _caps[fy] if _caps is not None else None
                    sig = res.sigmas[fy]
                    key = (round(fl, 5), round(cp, 5) if cp is not None else None,
                           round(sig, 5))
                    if key not in seen:
                        seen[key] = [fy + 1, fy + 1]
                    else:
                        seen[key][1] = fy + 1
                for (fl, cp, sig), (yr_from, yr_to) in seen.items():
                    _band = (f"[{fl*100:.2f}%, {cp*100:.2f}%]"
                             if cp is not None else f"floor={fl*100:.2f}%")
                    _floor_parts.append(
                        f"FY{yr_from}–{yr_to}: {_band} (σ={sig*100:.2f}%)")
            floor_str = "  |  ".join(_floor_parts) if _floor_parts else (
                f"Floor FY1–10: {res.floor_fy1_10*100:.2f}%  |  "
                f"Floor FY11–30: {res.floor_fy11_30*100:.2f}%")

            # Assemble the full info string then insert <br> every 128 plain-text chars
            # so the QLabel wraps neatly regardless of window width.
            _raw_info = (
                f"{method_detail}  |  "
                f"<b>{res.n_sims:,} simulations</b>  |  "
                f"{floor_str}  |  "
                f"30-yr ruin: <span style='color:{rp_colour};font-weight:bold'>"
                f"{rp:.1f}%</span>  |  "
                f"Median final corpus: <b>Rs {res.median_final_corpus:,.0f}L</b>  |  "
                f"P5 final corpus: <b>Rs {res.p5_final_corpus:,.0f}L</b>"
            )
            # Insert <br> at word boundaries past every 128 plain-text characters.
            # We walk the HTML string counting only non-tag characters so that HTML
            # tags themselves don't affect the break position.
            def _wrap_html(html: str, limit: int = 128) -> str:
                out, plain_count, in_tag = [], 0, False
                i = 0
                while i < len(html):
                    ch = html[i]
                    if ch == '<':
                        in_tag = True
                    elif ch == '>':
                        in_tag = False
                        out.append(ch)
                        i += 1
                        continue
                    if not in_tag:
                        plain_count += 1
                        if plain_count > limit and ch == ' ':
                            out.append('<br>')
                            plain_count = 0
                            i += 1
                            continue
                    out.append(ch)
                    i += 1
                return ''.join(out)

            info = QLabel(_wrap_html(_raw_info))
            info.setWordWrap(True)
            info.setStyleSheet("padding:4px;background:#ecf0f1;border-radius:4px;")
            hdr.addWidget(info)
            hdr.addStretch()
            hdr.addWidget(_chart_btn(
                "Show Charts",
                lambda: self._show_chart_mc(self._last_mc)
            ))
            hdr_w = QWidget(); hdr_w.setLayout(hdr)
            self.tab_mc_l.addWidget(hdr_w)

            # Mini results table
            self.tab_mc_l.addWidget(self._build_mc_table(res))

            # Marginal ruin detail panel (only if ruin was observed)
            if res.ruin_probability > 0 and res.marginal_ruin_idx is not None:
                self.tab_mc_l.addWidget(self._build_marginal_ruin_panel(res))

            self.tabs.setCurrentWidget(self.tab_mc_w)
            self.statusBar().showMessage(
                f"Monte Carlo done. {n_sims:,} paths. "
                f"30-yr ruin probability: {rp:.1f}%."
            )
        except Exception:
            # NO local `import traceback` here. It bound the name as local for
            # the whole of _run_monte_carlo, so the handler ~100 lines above
            # raised UnboundLocalError instead of showing the real error.
            QMessageBox.critical(self, "Monte Carlo Error — display",
                                 traceback.format_exc())
            self.statusBar().showMessage("Monte Carlo display error.")

    # ── Fund data and allocation actions ──────────────────────────────────────────────────────

    def _fetch_scheme_names(self):
        """Open dialog to run get_amfi_fund_schemes_names.py."""
        dlg = FetchSchemeNamesDialog(self.output_dir, self)
        dlg.exec()

    def _fetch_fund_metrics(self):
        """Open dialog to run get_funds_data.py and save Fund_Metrics_Output.csv."""
        dlg = FetchFundMetricsDialog(self.output_dir, self,
                                     on_done=self._offer_refresh)
        self._fetching = dlg
        try:
            dlg.exec()
        finally:
            self._fetching = None

    def _conservative_item(self) -> QWidgetAction:
        """My Plan's last line: a checkbox with a weightage inside it."""
        self.chk_conservative = QCheckBox(
            "Use conservative returns derived from 36-month rolling window with")
        self.spn_trough = QDoubleSpinBox()
        self.spn_trough.setRange(*TROUGH_WEIGHT_RANGE)
        self.spn_trough.setSingleStep(TROUGH_WEIGHT_STEP)
        self.spn_trough.setDecimals(2)
        self.spn_trough.setValue(TROUGH_WEIGHT)
        self.spn_trough.setEnabled(False)
        # A number typed in goes to the nearest step.
        self.spn_trough.editingFinished.connect(
            lambda: self.spn_trough.setValue(
                clamp_trough_weight(self.spn_trough.value())))
        self.chk_conservative.toggled.connect(self.spn_trough.setEnabled)
        box = QWidget()
        box.setToolTip(
            "Adds one more candidate to each fund's expected return, which is "
            "always the lowest one:\nweightage × minima + (1 − weightage) × "
            "maxima\nof its 36-month rolling return.")
        row = QHBoxLayout(box)
        row.setContentsMargins(10, 3, 14, 3)
        row.addWidget(self.chk_conservative)
        row.addWidget(self.spn_trough)
        row.addWidget(QLabel("weightage for minima."))
        row.addStretch()
        item = QWidgetAction(self)
        item.setText(self.chk_conservative.text())
        item.setDefaultWidget(box)
        return item

    def _show_conservative(self):
        """Put the project's setting into the menu."""
        self.chk_conservative.setChecked(self.state.conservative_36m)
        self.spn_trough.setValue(self.state.trough_weight)

    def _set_conservative(self):
        """Take over the menu's checkbox and weightage, for all four options
        at once. Does nothing if neither has changed."""
        import copy as _copy
        on = self.chk_conservative.isChecked()
        weight = clamp_trough_weight(self.spn_trough.value())
        self.spn_trough.setValue(weight)
        if (on == self.state.conservative_36m
                and (not on or abs(weight - self.state.trough_weight) < 1e-9)):
            return
        old = [_copy.deepcopy(s) for s in self.scenarios]
        for s in self.scenarios:
            s.set_conservative_36m(on, weight)
        held = set().union(*(s.held_funds() for s in self.scenarios))
        if not held:
            return
        have = {f.name for s in self.scenarios for f in s._every_fund()
                if f.low_high_return() is not None}
        only_average = any(f.trough_cagr is None and f.name in held & have
                           for s in self.scenarios for f in s._every_fund())
        without = sorted(held - have)
        if on and len(without) == len(held):
            QMessageBox.information(
                self, "Conservative Returns",
                "Ticked, but nothing has changed yet: your funds' figures "
                "were fetched before this one existed.\n\n"
                "Run Fund Data → Fetch Fund Metrics and choose Yes when it "
                "offers to update your funds.")
            return
        text = self._yields_before_and_after(old, self.scenarios)
        if on and without:
            text += ("\n\nNo 36-month figure, so these keep their usual "
                     "return:\n" + "\n".join(without))
        if on and only_average and abs(weight - TROUGH_WEIGHT) > 1e-9:
            text += (f"\n\nThe weightage of {weight:.2f} is not in use yet for "
                     "some or all of your funds: they hold only the plain "
                     "average of minima and maxima.\n\n"
                     "Run Fund Data → Fetch Fund Metrics and choose Yes when it offers to update "
                     "your funds.")
        if any(f.forward_model == "cycle" and f.name in held
               for s in self.scenarios for f in s._every_fund()):
            text += ("\n\nDebt funds grow along their own 36-month cycle. For "
                     "them this setting only affects which funds Allocate "
                     "Capital picks.")
        text += ("\n\nPress Run Calculations on each option to see the "
                 "effect.\n\nThe funds themselves were chosen without this "
                 "change. Allocate Capital will take it into account."
                 if on else
                 "\n\nPress Run Calculations on each option to see the "
                 "effect.")
        QMessageBox.information(self, "Conservative Returns", text)

    @staticmethod
    def _yields_before_and_after(old, new) -> str:
        lines = []
        for i, (a, b) in enumerate(zip(old, new), 1):
            for x, y in zip(a.allocation_chunks or [a],
                            b.allocation_chunks or [b]):
                years = (f"years {x.year_from}–{x.year_to}"
                         if a.allocation_chunks else "all years")
                lines.append(f"Option {i}, {years}: "
                             f"{x.portfolio_yield()*100:.2f}% → "
                             f"{y.portfolio_yield()*100:.2f}%")
        return ("Expected return a year, before and after:\n\n"
                + "\n".join(lines))

    def _offer_refresh(self, metrics: Path, parent=None):
        """After a fetch: bring the funds already chosen up to date, keeping
        the funds and the amounts. For a plan that is already invested."""
        box = parent or self
        try:
            with open(metrics, newline="", encoding="utf-8-sig") as f:
                names = {(r.get("Fund Name") or "").strip().lower()
                         for r in csv.DictReader(f)}
            held = set().union(*(s.held_funds() for s in self.scenarios))
            if not any(n.strip().lower() in names for n in held):
                return
            buttons = QMessageBox.StandardButton
            if QMessageBox.question(
                    box, "Update Your Funds?",
                    "Update the funds in your four options with these new "
                    "figures?\n\nYour funds and amounts will not change.\n\n"
                    "Choose No if you are about to run Allocate Capital: it "
                    "reads the new figures itself.",
                    buttons.Yes | buttons.No, buttons.No) != buttons.Yes:
                return
            # Work on copies, so that a problem half-way changes nothing.
            import copy as _copy
            new = [_copy.deepcopy(s) for s in self.scenarios]
            old_names = set().union(
                *(s.refresh_fund_figures(str(metrics)) for s in new))
        except Exception as exc:
            QMessageBox.critical(box, "Update Error",
                                 f"Nothing was changed.\n\n{exc}")
            return
        finally:
            self._figures_from = self._stamp(metrics)    # asked once is enough

        text = self._yields_before_and_after(self.scenarios, new)
        self.scenarios[:] = new
        if old_names:
            text += ("\n\nNot in the new file, so these keep their old "
                     "figures:\n" + "\n".join(sorted(old_names)))
        text += ("\n\nPress Run Calculations on each option to see the "
                 "effect, then File → Save to keep the new figures.")
        QMessageBox.information(box, "Funds Updated", text)
        self.statusBar().showMessage(
            "Fund figures updated. Run Calculations to see the effect.")

    # ── Weekly metrics ────────────────────────────────────────────────────────
    def start_weekly_metrics(self):
        """Keep the fund metrics fresh for as long as the window is open."""
        self.lbl_metrics = QLabel()
        self.statusBar().addPermanentWidget(self.lbl_metrics)
        self.lamp = QLabel()
        self.lamp.setFixedSize(14, 14)
        self.statusBar().addPermanentWidget(self.lamp)
        self._lamp_state, self._beats = "", 0
        blink = QTimer(self)
        blink.timeout.connect(self._beat)
        blink.start(500)
        timer = QTimer(self)
        timer.timeout.connect(self._look_after_metrics)
        timer.start(60_000)
        QTimer.singleShot(0, self._look_after_metrics)

    def _look_after_metrics(self):
        try:
            if self._calculating:
                return                                   # until the next look
            if self._metrics_job is not None:
                self._metrics_job.poll()                 # leaves no zombie
            if weekly_metrics.should_start():
                self._metrics_job = weekly_metrics.start()
            # Not under an open window or menu, which may hold the old plan.
            if not (QApplication.activeModalWidget()
                    or QApplication.activePopupWidget()):
                self._use_latest_metrics()
            self._show_metrics_age()
        except Exception as exc:
            self.lbl_metrics.setText("Fund metrics: refresh problem")
            self.lbl_metrics.setToolTip(str(exc))
            self._lamp_state = "late"
            self._light("#e02020")

    def _metrics_busy(self) -> bool:
        """Is the background job, or Fetch Fund Metrics, at work?"""
        job = self._metrics_job
        fetch = self._fetching and self._fetching._worker
        return bool(weekly_metrics.running()
                    or job is not None and job.poll() is None
                    or fetch and fetch.isRunning())

    def _beat(self):
        """Twice a second: blink while busy, and notice a start or an end."""
        self._beats += 1
        if self._beats % 4 == 0:
            busy = self._metrics_busy()
            if busy != (self._lamp_state == "busy"):
                # The end of a refresh brings new figures to take over
                (self._show_metrics_age if busy else self._look_after_metrics)()
        if self._lamp_state == "busy":
            self._light("#e02020" if self._beats % 2 else "#f7c6c6")

    def _light(self, colour: str):
        self.lamp.setStyleSheet(
            f"background:{colour};border:1px solid #777;border-radius:7px;")

    def _show_metrics_age(self):
        busy = self._metrics_busy()
        mine = self.output_dir / weekly_metrics.METRICS
        text = "Fund metrics: " + (
            f"{dt.date.fromtimestamp(mine.stat().st_mtime):%d %b %Y}"
            if mine.exists() else "none yet")
        failure = weekly_metrics.last_failure()
        tip = "Refreshed by itself every Monday, or at the next start."
        if busy:
            text += " (refreshing in the background)"
        elif failure and weekly_metrics.due():
            text += " (last refresh failed, will try again)"
            tip = (f"{failure[0]:%d %b %Y %H:%M}: {failure[1]}\n"
                   f"Log: {LOGS_DIR / 'weekly_metrics.log'}")
        self.lbl_metrics.setText(text)
        self.lbl_metrics.setToolTip(tip)
        self.lamp.setToolTip(tip)
        self._lamp_state = ("busy" if busy else
                            "late" if weekly_metrics.due() else "done")
        self._light("#1e9e3e" if self._lamp_state == "done" else "#e02020")

    @staticmethod
    def _stamp(path: Path):
        return (path, path.stat().st_mtime) if path.exists() else None

    def _use_latest_metrics(self):
        """Take over the weekly file, and give the plan's funds its figures.
        Funds, amounts and typed-in rates stay as they are."""
        import copy as _copy
        mine = self.output_dir / weekly_metrics.METRICS
        newer = newer_metrics(mine)
        if newer and weekly_metrics.has_weightages(newer):
            use_metrics(newer, mine)
        stamp = self._stamp(mine)
        if (stamp is None or stamp == self._figures_from
                or not weekly_metrics.has_weightages(mine)):
            return
        new = [_copy.deepcopy(s) for s in self.scenarios]
        for s in new:
            s.refresh_fund_figures(str(mine))
        self._figures_from = stamp
        if all(a.to_dict() == b.to_dict() for a, b in zip(self.scenarios, new)):
            return
        self.scenarios[:] = new
        for si in range(4):
            self._show_results_age(si)
        self.statusBar().showMessage(
            f"Your funds now use the figures of "
            f"{dt.date.fromtimestamp(stamp[1]):%d %b %Y}. Run Calculations to "
            "see the effect, then File → Save to keep them.")

    def _offer_newer_metrics(self, metrics_path: Path) -> bool:
        """Offer the data/funds metrics when they are newer than this plan's.
        False if the user cancels, or if the copy fails."""
        newer = newer_metrics(metrics_path)
        if newer is None:
            return True
        mine = (describe(metrics_path) if metrics_path.exists()
                else "no metrics file yet")
        buttons = QMessageBox.StandardButton
        answer = QMessageBox.question(
            self, "Newer Fund Metrics Available",
            f"This plan's fund metrics:\n    {mine}\n\n"
            f"Latest refresh, in {newer.parent}:\n    {describe(newer)}\n\n"
            "Use the latest? Your current file is kept as "
            f"{metrics_path.name}.previous.",
            buttons.Yes | buttons.No | buttons.Cancel, buttons.Yes)
        if answer == buttons.Yes:
            try:
                use_metrics(newer, metrics_path)
            except OSError as exc:
                QMessageBox.critical(self, "Could Not Copy Metrics", str(exc))
                return False
        return answer in (buttons.Yes, buttons.No)

    def _run_capital_allocation(self):
        """Open the Allocate Capital dialog; on success loads result into state."""
        if self._no_money("Allocate Capital"):
            return
        metrics_path = self.output_dir / "Fund_Metrics_Output.csv"
        if not self._offer_newer_metrics(metrics_path):
            return
        if not metrics_path.exists():
            QMessageBox.warning(
                self, "Fund Metrics Required",
                "There are no fund metrics yet. They are being worked out in "
                "the background; the bottom right of the window says when "
                "they are ready."
            )
            return
        dlg = AllocateCapitalDialog(
            metrics_path=metrics_path,
            output_dir=self.output_dir,
            state=self.state,
            parent=self,
            all_scenarios=self.scenarios,
            active_scenario_idx=self._active_scenario_idx,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            # Reload fund list from the allocation result so Allocation →
            # View Fund Selection reflects the new weights.
            self.statusBar().showMessage(
                "Capital allocation complete. Funds updated in state."
            )

    def _show_glide_path_charts(self):
        """
        Menu action: open AllocationDriftChart and/or RebalancingCostChart
        for the current state.glide_path.  If no glide path is set, prompts
        the user to run Optimize Sticky Portfolio first.
        """
        gp = self.state.glide_path
        if gp is None:
            QMessageBox.information(
                self, "No Glide Path",
                "No glide path is available.\n\n"
                "Run Advanced → Optimize Sticky Portfolio to compute one,\n"
                "then run Advanced → Glide Path Charts."
            )
            return

        # Always open the drift chart (always useful even for flat glide paths)
        from swp_planner.gui.chart_dialog import AllocationDriftChart, RebalancingCostChart
        drift_win = AllocationDriftChart(gp, self.state, self)
        drift_win.show()
        self._keep_chart(drift_win)

        # Only open rebalancing cost chart if we have yearly results
        yearly = getattr(self, "_last_yearly_rows", None)
        if yearly:
            has_rebal = any(
                r.rebalance_tax_paid + getattr(r, "rebalance_exit_loads", 0.0) > 0
                for r in yearly
            )
            if has_rebal:
                rebal_win = RebalancingCostChart(yearly, gp, self.state, self)
                rebal_win.show()
                self._keep_chart(rebal_win)
            else:
                self.statusBar().showMessage(
                    "Glide path drift chart opened. "
                    "Run Calculations to generate rebalancing cost data."
                )
        else:
            self.statusBar().showMessage(
                "Drift chart opened. Run Calculations to enable rebalancing cost view."
            )

    def _run_sticky_optimization(self):
        """
        Run optimize_sticky_portfolio using the current
        state.allocation_chunks and all known funds from the metrics CSV.

        On completion, stores state.glide_path so it's used by the next
        Run Calculations call.
        """
        if not self.state.allocation_chunks:
            QMessageBox.warning(
                self, "No Allocation Chunks",
                "No allocation chunks found in state.\n\n"
                "Run Allocation → Allocate Capital first to build per-chunk allocations."
            )
            return

        # Gather all available funds for the expanded universe
        all_funds = []
        for ac in self.state.allocation_chunks:
            all_funds.extend(ac.funds)
        # Deduplicate by name, keep highest combined_ratio
        fund_map: dict = {}
        for f in all_funds:
            if f.name not in fund_map or (f.combined_ratio or 0) > (fund_map[f.name].combined_ratio or 0):
                fund_map[f.name] = f
        all_funds_deduped = list(fund_map.values())

        reply = QMessageBox.question(
            self, "Optimize Sticky Portfolio",
            f"Run sticky portfolio optimization?\n\n"
            f"Chunks: {len(self.state.allocation_chunks)}\n"
            f"Fund universe: {len(all_funds_deduped)} seed funds + up to 50 similar\n\n"
            "This may take 30–120 seconds depending on universe size.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        prog = QProgressDialog("Running optimization…", None, 0, 0, self)
        prog.setWindowTitle("Sticky Portfolio Optimization")
        prog.setWindowModality(Qt.WindowModal)
        prog.setMinimumDuration(0)
        prog.setMinimumWidth(380)
        prog.setValue(0)
        prog.show()
        QApplication.processEvents()

        try:
            from swp_planner.optimiser.allocate_funds import optimize_sticky_portfolio

            def _progress(msg: str):
                # Highlight Pass 1 / Pass 2 headers in the progress dialog
                display = msg
                if "Pass 1" in msg or "[Aim]" in msg:
                    display = f"<b>🎯 {msg}</b>"
                elif "Pass 2" in msg or "[Track]" in msg:
                    display = f"<b>🔗 {msg}</b>"
                prog.setLabelText(display)
                QApplication.processEvents()

            # Log chunk state BEFORE optimizer
            import logging as _lo
            import os as _os2
            _olog = _lo.getLogger("main.optimizer")
            _olog.setLevel(_lo.DEBUG)
            _lp = _os2.environ.get("SWP_DEBUG_LOG")
            if _lp and not _olog.handlers:
                _fh2 = _lo.FileHandler(_lp, mode="a", encoding="utf-8")
                _fh2.setFormatter(_lo.Formatter("%(message)s"))
                _olog.addHandler(_fh2)
            _olog.debug("\n" + "="*70)
            _olog.debug("OPTIMIZER START — target_weights BEFORE:")
            for _i, _c in enumerate(self.state.allocation_chunks):
                _tw = _c.target_weights or {}
                _same = all(_c2.target_weights == _tw for _c2 in self.state.allocation_chunks)
                _olog.debug(f"  Chunk {_i+1} Yr{_c.year_from}-{_c.year_to}: {len(_tw)} funds  all_same={_same}")
                for _fn, _w in sorted(_tw.items(), key=lambda x: -x[1])[:2]:
                    _olog.debug(f"    {_fn}: {_w:.4f}")

            glide_path = optimize_sticky_portfolio(
                self.state,
                all_funds_deduped,
                progress_cb=_progress,
            )
            self.state.glide_path = glide_path

            # ── Sync target_weights back to chunk.funds[].allocation ─────────
            # The optimizer writes target_weights (normalised to 1.0) but does
            # NOT touch chunk.funds[].allocation.  portfolio_yield(), std_dev
            # displays, and the FundAllocationDialog all read from
            # chunk.funds[].allocation, so they would show stale numbers.
            # Fix: redistribute each chunk's total corpus according to the
            # new target_weights.
            for ac in self.state.allocation_chunks:
                tw = ac.target_weights
                if not tw:
                    continue
                total_corpus = sum(f.allocation for f in ac.funds)
                if total_corpus <= 0:
                    continue
                fund_map = {f.name: f for f in ac.funds}
                # Zero out all allocations first
                for f in ac.funds:
                    f.allocation = 0.0
                # Set allocations from target_weights
                for fname, w in tw.items():
                    if fname in fund_map:
                        fund_map[fname].allocation = round(w * total_corpus, 4)
                    else:
                        # New fund from expanded universe — add it to the chunk
                        # with minimal metrics (the user should re-import metrics)
                        from swp_planner.core.models import FundEntry
                        new_f = FundEntry(
                            name=fname, fund_type="debt",
                            allocation=round(w * total_corpus, 4))
                        # Try to copy metrics from seed funds in universe
                        for uf in all_funds_deduped:
                            if uf.name == fname:
                                for attr in ("fund_type", "std_dev", "sharpe",
                                             "sortino", "calmar", "alpha",
                                             "treynor", "max_dd", "beta",
                                             "combined_ratio", "cagr_1", "cagr_3",
                                             "cagr_5", "cagr_10", "worst_exp_ret",
                                             "amfi_fund_type",
                                             "forward_model", "cycle_low",
                                             "cycle_high", "now_cagr_3",
                                             "half_cycle_months",
                                             "long_term_cagr", "nav",
                                             "trough_cagr", "peak_cagr",
                                             "trough_peak_cagr",
                                             "use_trough_peak",
                                             "trough_weight"):
                                    setattr(new_f, attr, getattr(uf, attr))
                                break
                        ac.funds.append(new_f)
                # Remove funds with zero allocation (dropped by optimizer)
                ac.funds = [f for f in ac.funds if f.allocation > 0]
            # Also sync flat funds list from last chunk
            if self.state.allocation_chunks:
                import copy as _copy
                self.state.funds = [
                    _copy.deepcopy(f)
                    for f in self.state.allocation_chunks[-1].funds
                ]

            # Re-import fund metrics so newly-created FundEntry objects (from
            # expanded universe) carry the full score set.  Also normalises
            # max_dd to fraction convention.
            _metrics_csv = self.output_dir / "Fund_Metrics_Output.csv"
            if _metrics_csv.exists():
                try:
                    _n = self.state.import_fund_metrics(str(_metrics_csv))
                    print(f"  Re-imported fund metrics for {_n} unique funds.",
                          flush=True)
                except Exception as _exc:
                    print(f"  ⚠ Could not re-import fund metrics: {_exc}",
                          flush=True)

            # ── Refresh return_chunks from optimizer's updated target_weights ──
            # The optimizer may change fund weights per chunk, so recalculate
            # the per-chunk portfolio yield and update return_chunks accordingly.
            from swp_planner.core.models import ReturnChunk
            new_return_chunks = []
            for ac in self.state.allocation_chunks:
                rate = ac.optimized_yield()
                new_return_chunks.append(ReturnChunk(
                    year_from=ac.year_from, year_to=ac.year_to,
                    annual_return=round(rate, 5)))
            if new_return_chunks:
                if new_return_chunks[-1].year_to < 30:
                    last_rate = new_return_chunks[-1].annual_return
                    new_return_chunks.append(ReturnChunk(
                        new_return_chunks[-1].year_to + 1, 30, last_rate))
                self.state.return_chunks = new_return_chunks
                print(
                    "\n  Return rates refreshed from optimizer:\n" +
                    "\n".join(
                        f"    Yrs {c.year_from}–{c.year_to}: "
                        f"{c.annual_return*100:.3f}%"
                        for c in new_return_chunks
                    ), flush=True
                )

            # Log chunk state AFTER optimizer
            _olog.debug("\nOPTIMIZER DONE — target_weights AFTER:")
            for _i, _c in enumerate(self.state.allocation_chunks):
                _tw = _c.target_weights or {}
                _tr = getattr(_c, "_type_ratios", {})
                _same = all(_c2.target_weights == _tw for _c2 in self.state.allocation_chunks)
                _olog.debug(
                    f"  Chunk {_i+1} Yr{_c.year_from}-{_c.year_to}: "
                    f"{len(_tw)} funds  type_ratios={_tr}  ALL_IDENTICAL={_same}"
                )
                for _fn, _w in sorted(_tw.items(), key=lambda x: -x[1])[:2]:
                    _olog.debug(f"    {_fn}: {_w:.4f}")
            _olog.debug(
                f"  glide_path transition_years: "
                f"{sorted(glide_path.transition_years()) if glide_path else 'NO GLIDE PATH'}"
            )

            prog.close()

            flat = glide_path.is_flat()
            trans = glide_path.transition_years()
            # Show a summary dialog that also offers to open the report
            chunk_summary = ""
            for ci, c in enumerate(self.state.allocation_chunks):
                tr = getattr(c, "_type_ratios", {})
                if tr:
                    chunk_summary += (f"  Chunk {ci+1} (Yr {c.year_from}\u2013{c.year_to}): "
                                      f"D:{tr.get('debt',0)*100:.0f}% "
                                      f"E:{tr.get('equity',0)*100:.0f}% "
                                      f"O:{tr.get('other',0)*100:.0f}%\n")
            reply2 = QMessageBox.question(
                self, "Optimization Complete",
                f"Glide path computed.\n\n"
                f"Flat portfolio: {'Yes' if flat else 'No'}\n"
                f"Transition years: {trans if trans else '(none)'}\n\n"
                + (f"Asset class ratios per chunk:\n{chunk_summary}\n" if chunk_summary else "")
                + "Open Optimization Report for full details?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes
            )
            if reply2 == QMessageBox.StandardButton.Yes and _OPT_REPORT_AVAILABLE:
                # Pass None: _last_yearly predates this new glide path,
                # so tax tabs would show stale data.  The report will show
                # a "Run Calculations first" placeholder on those tabs.
                show_optimization_report(self.state, yearly_rows=None, parent=self)
            self.statusBar().showMessage(
                f"Sticky optimization done. "
                f"{len(trans)} transition years. Click Run Calculations."
            )

        except Exception:
            prog.close()
            QMessageBox.critical(self, "Optimization Error", traceback.format_exc())
            self.statusBar().showMessage("Sticky optimization failed.")

    def _evaluate_best_chunk(self):
        """Evaluate all allocation chunks, show ranked options as radio buttons,
        and apply the user-selected rank."""
        import logging
        import os
        log_path = os.environ.get("SWP_DEBUG_LOG")
        _log = logging.getLogger("main.debug")
        if log_path and not _log.handlers:
            _fh = logging.FileHandler(log_path, mode="a", encoding="utf-8")
            _fh.setFormatter(logging.Formatter("%(message)s"))
            _log.addHandler(_fh)
            _log.setLevel(logging.DEBUG)

        scores = self.state.evaluate_chunk_scores()
        if not scores:
            QMessageBox.warning(self, "No Chunks",
                                "No allocation chunks with active funds found.")
            return

        # ── Build radio-button dialog ──────────────────────────────────────────
        dlg = QDialog(self)
        dlg.setWindowTitle("Chunk Robustness Ranking — Select Allocation")
        dlg.resize(860, 420)
        layout = QVBoxLayout(dlg)

        layout.addWidget(QLabel(
            "<b>Robustness Ranking</b> — select the allocation to apply for Years 1–30.<br>"
            "Rank #1 is the highest-scoring option. Lower ranks may offer different "
            "risk/return trade-offs.<br>"
            "Applying a rank replaces all chunks with a single full-horizon allocation "
            "(no rebalancing = no switching tax)."
        ))

        # Table-style display with radio buttons
        from PySide6.QtWidgets import QTableWidget, QTableWidgetItem
        tbl = QTableWidget(len(scores), 9)
        tbl.setHorizontalHeaderLabels([
            "Select", "Rank", "Chunk Label",
            "Return%", "Std Dev%", "Sharpe", "Comb Ratio",
            "Score", "Debt/Eq (L)"
        ])
        tbl.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        for c in (0, 1, 3, 4, 5, 6, 7, 8):
            tbl.horizontalHeader().setSectionResizeMode(
                c, QHeaderView.ResizeMode.ResizeToContents)
        tbl.setAlternatingRowColors(True)
        tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)

        from PySide6.QtWidgets import QButtonGroup, QRadioButton
        rb_group = QButtonGroup(dlg)
        current_rank = getattr(self.state, 'selected_robustness_rank', 0)

        for i, s in enumerate(scores):
            # Radio button in column 0
            rb = QRadioButton()
            rb.setChecked(i == current_rank)
            rb_group.addButton(rb, i)
            cell_w = QWidget()
            cell_l = QHBoxLayout(cell_w)
            cell_l.addWidget(rb)
            cell_l.setAlignment(Qt.AlignmentFlag.AlignCenter)
            cell_l.setContentsMargins(0, 0, 0, 0)
            tbl.setCellWidget(i, 0, cell_w)

            def _ri(txt, bold=False):
                item = QTableWidgetItem(txt)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if bold:
                    f = QFont(); f.setBold(True); item.setFont(f)
                return item

            tbl.setItem(i, 1, _ri(f"#{i+1}", bold=(i == 0)))
            tbl.setItem(i, 2, _ri(s['label']))
            tbl.setItem(i, 3, _ri(f"{s['port_return']:.2f}"))
            tbl.setItem(i, 4, _ri(f"{s['port_std']:.2f}"))
            tbl.setItem(i, 5, _ri(f"{s['port_sharpe']:.3f}"))
            tbl.setItem(i, 6, _ri(f"{s['port_combined']:.3f}"))
            tbl.setItem(i, 7, _ri(f"{s['score']:.3f}", bold=(i == 0)))
            tbl.setItem(i, 8, _ri(f"{s['debt_alloc']:.0f} / {s['equity_alloc']:.0f}"))

            if i == 0:
                for col in range(1, 9):
                    if tbl.item(i, col):
                        tbl.item(i, col).setBackground(QColor("#e8f8e8"))

        layout.addWidget(tbl)

        formula_lbl = QLabel(
            "<small>Score formula:  return × combined_ratio × √(sharpe / std_dev)  "
            "— higher is better</small>"
        )
        formula_lbl.setStyleSheet("color:#666;")
        layout.addWidget(formula_lbl)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        layout.addWidget(btns)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        selected_rank = rb_group.checkedId()
        if selected_rank < 0:
            selected_rank = 0
        self.state.selected_robustness_rank = selected_rank

        result = self.state.apply_ranked_chunk(selected_rank)
        if result:
            _log.debug(f"  apply_ranked_chunk({selected_rank}) result: {result['label']}")
            self._update_fd_rate_label()
            QMessageBox.information(
                self, "Applied",
                f"Rank #{selected_rank + 1} applied: {result['label']}\n"
                f"Portfolio: Return={result['port_return']:.2f}%  "
                f"Std Dev={result['port_std']:.2f}%  "
                f"Score={result['score']:.3f}"
            )
            self.statusBar().showMessage(
                f"Rank #{selected_rank + 1} applied: {result['label']} "
                f"(score={result['score']:.3f})"
            )

    # ── File operations ────────────────────────────────────────────────────────
    def _new_project(self):
        if QMessageBox.question(
                self, "New Project", "Discard current data?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        ) == QMessageBox.StandardButton.Yes:
            import copy as _copy
            _s0 = empty_state()
            self.scenarios = [_s0, _copy.deepcopy(_s0),
                              _copy.deepcopy(_s0), _copy.deepcopy(_s0)]
            self._scenario_results = [None, None, None, None]
            self._scenario_yearly  = [None, None, None, None]
            self._scenario_sensitivity = [None, None, None, None]
            self._scenario_mc = [None, None, None, None]
            self._scenario_huf_draws = [{}, {}, {}, {}]
            self._scenario_info = [None, None, None, None]
            # Sync all per-scenario widgets to defaults
            for si in range(4):
                sw = self._swidgets[si]
                sw['chk_tax_optimise'].setChecked(False)
            self._project_path = None
            self._update_active_tab_aliases()
            self._update_fd_rate_label()
            self._show_conservative()
            self._show_accounts()

    def _open_project(self):
        start_dir = str(self.output_dir)
        path, _ = QFileDialog.getOpenFileName(
            self, "Open Project", start_dir,
            "SWP Project (*.swp.json);;All Files (*)")
        if path:
            self.load_project(path)

    def load_project(self, path):
        """Open a saved project. A file that cannot be read changes nothing."""
        import copy as _copy
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            # Read everything first, so that a bad file leaves the window as it
            # was. Files from before the four options hold a single plan.
            many = isinstance(data.get("scenarios"), list)
            saved = data["scenarios"][:4] if many else [data]
            plans = [AppState.from_dict(d) if d else None for d in saved]
            first = plans[0] if plans and plans[0] else self.scenarios[0]
            plans += [None] * (4 - len(plans))
            self.scenarios[:] = [p or _copy.deepcopy(first) for p in plans]
            self.outer_tabs.setCurrentIndex(
                data.get("active_scenario", 0) if many else 0)
            self._figures_from = None
            # The app no longer offers the one-portfolio mode.
            for s in self.scenarios:
                s.allocation_mode = "chunked_sticky"
                s.to_schedule()
            # Reset results
            self._scenario_results = [None, None, None, None]
            self._scenario_yearly  = [None, None, None, None]
            self._scenario_sensitivity = [None, None, None, None]
            self._scenario_mc = [None, None, None, None]
            self._scenario_huf_draws = [{}, {}, {}, {}]
            self._scenario_info = [None, None, None, None]
            # Update output_dir to the folder containing the project file
            project_dir = Path(path).parent
            if project_dir.exists():
                self.output_dir = project_dir
            self._update_active_tab_aliases()
            self._update_fd_rate_label()
            # One setting for all four, whatever a hand-edited file says.
            on, weight = self.state.conservative_36m, self.state.trough_weight
            for s in self.scenarios:
                s.set_conservative_36m(on, weight)
            self._show_conservative()
            for s in self.scenarios:
                s.accounts_per_fund = self.state.accounts_per_fund
            self._show_accounts()
            inv = self.state.investment_date
            self.date_edit.setDate(QDate(inv.year, inv.month, inv.day))
            self._project_path = Path(path)
            found = self._load_results()
            self.statusBar().showMessage(f"Loaded: {path}{found}")
        except Exception as e:
            QMessageBox.critical(self, "Load Error", str(e))

    # ── Cash flows kept with the project ──────────────────────────────────────
    def _keep_results(self, si: int):
        """Write option `si`'s cash flows next to the project file, so that
        opening the project shows them again. Nothing depends on them, so a
        full disk or a read-only folder is only mentioned."""
        if self._project_path is None:
            return                              # kept when the project is saved
        path = results_file.path_for(self._project_path, si)
        results, info = self._scenario_results[si], self._scenario_info[si]
        try:
            if results is None or info is None:
                path.unlink(missing_ok=True)
            else:
                results_file.save(
                    path, info["print_"], info["minimise"], *results[:3],
                    self._scenario_huf_draws[si], info["saved_at"])
        except OSError as exc:
            self.statusBar().showMessage(f"Cash flows not kept: {exc}")

    def _show_results_age(self, si: int):
        """When option `si`'s cash flows were calculated, and whether from the
        plan as it is now."""
        info = self._scenario_info[si]
        if info is None:
            return
        old = info["print_"] != results_file.fingerprint(
            self.scenarios[si].to_dict())
        when = dt.datetime.fromisoformat(info["saved_at"])
        label = self._swidgets[si]['busy']
        label.setStyleSheet(
            f"color:{'#c0392b' if old else '#27ae60'};padding-left:12px;")
        label.setText(f"Calculated {when:%d %b %Y, %H:%M}" + (
            ". Something has changed since: Run Calculations again"
            if old else ""))

    def _load_results(self) -> str:
        """Show the cash flows kept with the project; what was found."""
        active, found = self._active_scenario_idx, []
        for si in range(4):
            kept = results_file.load(
                results_file.path_for(self._project_path, si))
            self._active_scenario_idx = si
            self._update_active_tab_aliases()
            for key, words in self._placeholders.items():
                self._clear_layout(self._stabs[si][key])
                self._stabs[si][key].addWidget(_placeholder(words))
            self._swidgets[si]['busy'].setText("")
            self.chk_tax_optimise.setChecked(bool(kept and kept.minimise))
            if kept is None:
                continue
            self._last_results = (kept.p_monthly, kept.p_yearly, kept.h_monthly,
                                  kept.p_yearly)
            self._last_yearly = kept.p_yearly
            self._scenario_huf_draws[si] = kept.huf_draws
            self._scenario_info[si] = dict(
                print_=kept.print_, minimise=kept.minimise,
                saved_at=kept.saved_at)
            self._populate_tabs(kept.p_monthly, kept.p_yearly, kept.h_monthly)
            self._show_results_age(si)
            found.append(si)
        self._active_scenario_idx = active
        self._update_active_tab_aliases()
        if not found:
            return ""
        return ("  Cash flows shown for Option "
                + ", ".join(str(si + 1) for si in found))

    def _save_project(self):
        # Default filename in the user's output directory
        default_path = str(self.output_dir / f"{self.user_name}_project.swp.json")
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Project", default_path,
            "SWP Project (*.swp.json);;All Files (*)")
        if not path:
            return
        try:
            payload = {
                "scenarios": [s.to_dict() for s in self.scenarios],
                "active_scenario": self._active_scenario_idx,
            }
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
            self.statusBar().showMessage(f"Saved: {path}")
            self._project_path = Path(path)
            for si in range(4):
                self._keep_results(si)
        except Exception as e:
            QMessageBox.critical(self, "Save Error", str(e))

    def _save_all_csvs(self):
        # Check if ANY scenario has results
        has_any = any(r is not None for r in self._scenario_results)
        if not has_any:
            QMessageBox.warning(self, "No Data", "Run calculations first.")
            return

        # Ask for prefix (pre-filled with user name)
        dlg = PrefixDialog(self, default_prefix=self.user_name)
        if not dlg.exec():
            return
        prefix = dlg.prefix()

        # Default to user's output directory (user can still change it)
        folder = QFileDialog.getExistingDirectory(
            self, "Choose folder to save CSVs", str(self.output_dir))
        if not folder:
            return
        folder = Path(folder)

        try:
            all_files = []
            for si in range(4):
                results = self._scenario_results[si]
                if results is None:
                    continue

                opt_label = f"Opt{si+1}"
                p_monthly, p_yearly, h_monthly, _ = results

                files = []

                # 1. Personal Monthly
                p = folder / f"{prefix}_{opt_label}_Personal_Monthly.csv"
                _write_csv(p, PERSONAL_MONTHLY_COLS, _personal_monthly_rows(p_monthly))
                files.append(p.name)

                # 1b. Personal Monthly — per-fund breakdown companion CSV
                fd_rows = _fund_detail_rows(p_monthly)
                if fd_rows:
                    p = folder / f"{prefix}_{opt_label}_Personal_Monthly_FundDetail.csv"
                    _write_csv(p, FUND_DETAIL_COLS, fd_rows)
                    files.append(p.name)

                # 2. Personal Annual Summary
                p = folder / f"{prefix}_{opt_label}_Personal_Annual_Summary.csv"
                _write_csv(p, *_annual_csv("personal", p_yearly))
                files.append(p.name)

                # 2b. The March sales and purchases, when yearly_harvest is on
                trades = _march_trade_rows(p_yearly)
                if trades:
                    p = folder / f"{prefix}_{opt_label}_March_Trades.csv"
                    _write_csv(p, MARCH_TRADE_COLS, trades)
                    files.append(p.name)

                # 3. HUF Monthly
                p = folder / f"{prefix}_{opt_label}_HUF_Monthly.csv"
                _write_csv(p, HUF_MONTHLY_COLS, _huf_monthly_rows(h_monthly))
                files.append(p.name)

                # 3b. HUF Monthly — per-fund breakdown companion CSV
                hfd_rows = _fund_detail_rows(h_monthly)
                if hfd_rows:
                    p = folder / f"{prefix}_{opt_label}_HUF_Monthly_FundDetail.csv"
                    _write_csv(p, FUND_DETAIL_COLS, hfd_rows)
                    files.append(p.name)

                # 4. HUF Annual Summary
                p = folder / f"{prefix}_{opt_label}_HUF_Annual_Summary.csv"
                _write_csv(p, *_annual_csv("huf", p_yearly))
                files.append(p.name)

                # 4b. Combined Annual Summary
                p = folder / f"{prefix}_{opt_label}_Combined_Annual_Summary.csv"
                _write_csv(p, *_annual_csv("combined", p_yearly))
                files.append(p.name)

                # 4c. What to buy and sell, one row each
                p = folder / f"{prefix}_{opt_label}_Actions.csv"
                _write_csv(p, ACTION_CSV_COLS, _action_rows(p_monthly, h_monthly))
                files.append(p.name)

                # 5. Sensitivity (if available)
                sens = self._scenario_sensitivity[si]
                if sens:
                    headers, rows = _sensitivity_rows(sens)
                    p = folder / f"{prefix}_{opt_label}_Sensitivity.csv"
                    _write_csv(p, headers, rows)
                    files.append(p.name)

                all_files.extend(files)

            QMessageBox.information(self, "Saved",
                "Files saved to:\n" + str(folder) + "\n\n" + "\n".join(all_files))
        except Exception as e:
            QMessageBox.critical(self, "Export Error", str(e))


# ═══════════════════════════════════════════════════════════════════════════════
# DIALOG 1: Fetch Fund Metrics
# ═══════════════════════════════════════════════════════════════════════════════

class _MCWorkerSignals(QObject):
    """Signals for the Monte Carlo background worker."""
    stage    = Signal(str)   # short progress message to display
    finished = Signal(object)  # MCResults on success
    error    = Signal(str)     # traceback string on failure


class _MCWorker(QThread):
    """
    Runs run_monte_carlo() in a background thread so the UI stays responsive.

    Emits:
      signals.stage(msg)     – human-readable progress stage updates
      signals.finished(res)  – MCResults when complete
      signals.error(tb)      – traceback string if an exception occurs
    """

    def __init__(self, state, kwargs: dict, signals: _MCWorkerSignals):
        super().__init__()
        self._state   = state
        self._kwargs  = kwargs
        self._signals = signals

    def run(self):
        try:
            from swp_planner.simulation.monte_carlo import (
                _fetch_debt_index_annual_returns,
                _fetch_nifty50_annual_returns,
                run_monte_carlo,
            )
            use_bootstrap = self._kwargs.get("use_bootstrap", True)

            if use_bootstrap:
                self._signals.stage.emit("Fetching Nifty 50 NAV history…")
                eq_hist = _fetch_nifty50_annual_returns()

                self._signals.stage.emit("Loading Debt Index data…")
                dbt_hist = _fetch_debt_index_annual_returns()

                if eq_hist is not None and dbt_hist is not None:
                    self._signals.stage.emit(
                        f"Running {self._kwargs['n_sims']:,} bootstrap simulations…")
                else:
                    self._signals.stage.emit(
                        f"Running {self._kwargs['n_sims']:,} log-normal simulations "
                        f"(data fetch failed)…")
            else:
                self._signals.stage.emit(
                    f"Running {self._kwargs['n_sims']:,} log-normal simulations…")

            self._signals.stage.emit("Computing 30-year corpus paths…")
            res = run_monte_carlo(self._state, **self._kwargs)

            self._signals.stage.emit("Calculating percentiles & ruin statistics…")
            self._signals.finished.emit(res)

        except Exception:
            self._signals.error.emit(traceback.format_exc())


class _WorkerSignals(QObject):
    finished  = Signal(int, str)   # returncode, stderr text
    log_line  = Signal(str)


class _SubprocessWorker(QThread):
    """Runs a subprocess in a background thread, emitting log lines as they arrive."""

    def __init__(self, cmd: list, signals: _WorkerSignals):
        super().__init__()
        self._cmd     = cmd
        self._signals = signals

    def run(self):
        try:
            proc = subprocess.Popen(
                self._cmd,
                env=child_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                # Do NOT use text=True without encoding= on Windows — it falls
                # back to the system locale (charmap/cp1252) which can't decode
                # UTF-8 output from the child process.  Read raw bytes instead
                # and decode explicitly.
                text=False,
                bufsize=0,
            )
            for raw in proc.stdout:
                line = raw.decode("utf-8", errors="replace").rstrip()
                self._signals.log_line.emit(line)
            proc.wait()
            self._signals.finished.emit(proc.returncode, "")
        except Exception as exc:
            self._signals.finished.emit(-1, str(exc))


class FetchSchemeNamesDialog(QDialog):
    """
    Dialog for  Fund Data → Fetch Scheme Names.

    Two modes, selected by the Min AUM spinbox:

    • Min AUM = 0  →  fetch all funds from AMFI NAVAll.txt, write mutual_funds.csv.
                      Fast — single HTTP request, no per-fund calls.

    • Min AUM > 0  →  Step 1: download NAVAll.txt (all funds).
                      Step 2: query AMFI fund-performance API (POST) for every
                              category × subcategory combination to get dailyAUM
                              for each fund.  Makes ~40 API calls total, taking
                              roughly 20–40 seconds.
                      Step 3: match fund names, keep those ≥ min AUM, write
                              mutual_funds_min<N>cr.csv.
                      Both the all-funds CSV and the filtered CSV are produced.

    Requires get_amfi_fund_schemes_names.py AND fetch_amfi_aum.py to be in the
    same directory as main.py.
    """

    _SUBDIR = "Schemes_and_Funds"

    def __init__(self, output_dir: Path, parent=None):
        super().__init__(parent)
        self.output_dir = output_dir
        self._worker    = None
        self._out_path  = output_dir / self._SUBDIR / "mutual_funds.csv"

        self.setWindowTitle("Fetch Scheme and Fund Names")
        self.resize(760, 580)

        layout = QVBoxLayout(self)

        # ── Description ───────────────────────────────────────────────────────
        desc = QLabel(
            "Downloads <b>AMFI NAVAll.txt</b> and extracts a de-duplicated fund list.<br>"
            "With <b>Min AUM &gt; 0</b>, queries the AMFI fund-performance API "
            "(~40 calls, ~30 sec) to get <b>dailyAUM</b> per fund and filters accordingly.<br>"
            "<b>AUM Date</b> must be a past business day — not today, not a market holiday."
        )
        desc.setTextFormat(Qt.TextFormat.RichText)
        desc.setWordWrap(True)
        layout.addWidget(desc)

        layout.addSpacing(6)

        # ── Controls grid ─────────────────────────────────────────────────────
        grid = QGridLayout()
        grid.setColumnStretch(2, 1)

        # Row 0: Min AUM
        grid.addWidget(QLabel("<b>Min AUM (₹ Cr):</b>"), 0, 0)
        self.spin_aum = QSpinBox()
        self.spin_aum.setRange(0, 10_000)
        self.spin_aum.setValue(1_000)
        self.spin_aum.setSingleStep(100)
        self.spin_aum.setFixedWidth(90)
        self.spin_aum.setToolTip(
            "0 = no filter (write all funds to mutual_funds.csv).\n"
            "1–10000 = only keep funds with AUM ≥ this value.\n"
            "AUM is fetched from the AMFI fund-performance API (~30 sec)."
        )
        self.spin_aum.valueChanged.connect(self._on_controls_changed)
        grid.addWidget(self.spin_aum, 0, 1)

        self.lbl_aum_note = QLabel("")
        self.lbl_aum_note.setStyleSheet("color:#888; font-size:10px;")
        grid.addWidget(self.lbl_aum_note, 0, 2)

        # Row 1: AUM Date (only relevant when min_aum > 0)
        self.lbl_date_label = QLabel("<b>AUM Date:</b>")
        grid.addWidget(self.lbl_date_label, 1, 0)
        self.date_edit = QDateEdit()
        self.date_edit.setCalendarPopup(True)
        self.date_edit.setDisplayFormat("dd-MMM-yyyy")
        # Default: 7 days ago
        from datetime import date as _date
        from datetime import timedelta as _td
        default_date = _date.today() - _td(days=7)
        self.date_edit.setDate(
            QDate(default_date.year, default_date.month, default_date.day)
        )
        self.date_edit.setMaximumDate(QDate.currentDate().addDays(-1))
        self.date_edit.setFixedWidth(130)
        self.date_edit.setToolTip(
            "Date for AUM data — must be a past business day.\n"
            "Weekends and market holidays will return no data; try the nearest weekday."
        )
        grid.addWidget(self.date_edit, 1, 1)

        lbl_date_hint = QLabel("Must be a past business day (not a holiday)")
        lbl_date_hint.setStyleSheet("color:#888; font-size:10px;")
        grid.addWidget(lbl_date_hint, 1, 2)

        layout.addLayout(grid)

        # ── Output path label ─────────────────────────────────────────────────
        self.lbl_out = QLabel("")
        self.lbl_out.setStyleSheet("color:#2980b9; font-size:10px;")
        self.lbl_out.setWordWrap(True)
        layout.addWidget(self.lbl_out)

        layout.addSpacing(4)

        # ── Log area ──────────────────────────────────────────────────────────
        layout.addWidget(QLabel("Log:"))
        self.log_area = QTextEdit()
        self.log_area.setReadOnly(True)
        self.log_area.setFont(QFont("Courier", 9))
        self.log_area.setStyleSheet("background:#1e1e1e;color:#dcdcdc;")
        layout.addWidget(self.log_area)

        # ── Button row ────────────────────────────────────────────────────────
        btn_row = QHBoxLayout()

        self.btn_run = QPushButton("▶  Fetch Now")
        self.btn_run.setStyleSheet(
            "background:#2ecc71;color:white;font-weight:bold;"
            "padding:6px 20px;border-radius:4px;")
        self.btn_run.clicked.connect(self._run)
        btn_row.addWidget(self.btn_run)

        self.btn_abort = QPushButton("⏹  Abort")
        self.btn_abort.setEnabled(False)
        self.btn_abort.setStyleSheet(
            "background:#e74c3c;color:white;font-weight:bold;"
            "padding:6px 16px;border-radius:4px;")
        self.btn_abort.setToolTip("Terminate the running fetch.")
        self.btn_abort.clicked.connect(self._abort)
        btn_row.addWidget(self.btn_abort)

        self.btn_open = QPushButton("📂  Open CSV")
        self.btn_open.setEnabled(False)
        self.btn_open.setToolTip("Open the output CSV in the default application.")
        self.btn_open.clicked.connect(self._open_csv)
        btn_row.addWidget(self.btn_open)

        btn_row.addStretch()
        btn_close = QPushButton("Close")
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        layout.addLayout(btn_row)

        # Initialise labels
        self._on_controls_changed()
        self._note_existing()

    # ── helpers ───────────────────────────────────────────────────────────────

    def _on_controls_changed(self, *_):
        value  = self.spin_aum.value()
        subdir = self.output_dir / self._SUBDIR
        aum_mode = value > 0

        # Show/hide date row
        self.lbl_date_label.setVisible(aum_mode)
        self.date_edit.setVisible(aum_mode)

        if not aum_mode:
            self._out_path = subdir / "mutual_funds.csv"
            self.lbl_aum_note.setText("(no filter — all funds saved, fast)")
        else:
            self._out_path = subdir / f"mutual_funds_min{value}cr.csv"
            self.lbl_aum_note.setText(
                "AMFI API queried for AUM — ~40 calls, ~30 sec"
            )
        self.lbl_out.setText(f"Output → {self._out_path}")

    def _note_existing(self):
        subdir = self.output_dir / self._SUBDIR
        existing = []
        if (subdir / "mutual_funds.csv").exists():
            existing.append(f"  {subdir / 'mutual_funds.csv'}")
        if subdir.exists():
            for p in sorted(subdir.glob("mutual_funds_min*cr.csv")):
                existing.append(f"  {p}")
        if existing:
            self._log("ℹ  Existing file(s):\n" + "\n".join(existing)
                      + "\n  Click 'Fetch Now' to refresh.\n")

    def _log(self, text: str):
        self.log_area.append(text)
        self.log_area.verticalScrollBar().setValue(
            self.log_area.verticalScrollBar().maximum()
        )

    def _open_csv(self):
        import os
        import subprocess as _sp
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(self._out_path))
            elif sys.platform == "darwin":
                _sp.Popen(["open", str(self._out_path)])
            else:
                _sp.Popen(["xdg-open", str(self._out_path)])
        except Exception as exc:
            QMessageBox.warning(self, "Cannot Open", str(exc))

    def _abort(self):
        if self._worker and self._worker.isRunning():
            self._worker.terminate()
            self._worker.wait(3000)
            self._log("\n⏹  Aborted.")
            self.btn_abort.setEnabled(False)

    def closeEvent(self, event):
        self._abort()
        super().closeEvent(event)

    def reject(self):
        self._abort()
        super().reject()

    # Add this missing method
    def accept(self):
        self._abort()
        super().accept()

    # ── run ───────────────────────────────────────────────────────────────────

    def _run(self):
        min_aum = self.spin_aum.value()
        cmd = module_command("swp_planner.funddata.get_amfi_fund_schemes_names",
                             "--output-dir", str(self.output_dir))
        if min_aum > 0:
            cmd += ["--min-aum", str(min_aum)]
            # Date in DD-Mon-YYYY format (e.g. "17-Feb-2026")
            qd = self.date_edit.date()
            date_str = qd.toString("dd-MMM-yyyy")
            cmd += ["--date", date_str]

        self._log(f"\n$ {' '.join(cmd)}\n")
        self.btn_run.setEnabled(False)
        self.btn_open.setEnabled(False)
        self.btn_abort.setEnabled(True)

        signals = _WorkerSignals()
        signals.log_line.connect(self._log)
        signals.finished.connect(self._on_finished)
        self._worker = _SubprocessWorker(cmd, signals)
        self._worker.setParent(self)  # Tie thread lifecycle to the dialog
        self._worker.start()

    def _on_finished(self, returncode: int, err: str):
        self.btn_run.setEnabled(True)
        self.btn_abort.setEnabled(False)
        min_aum = self.spin_aum.value()

        if returncode == 0 and self._out_path.exists():
            self._log(f"\n✓ Done.  Output: {self._out_path}")
            self.btn_open.setEnabled(True)
            all_csv = self.output_dir / self._SUBDIR / "mutual_funds.csv"
            if min_aum > 0:
                msg = (f"AUM-filtered fund list saved to:\n{self._out_path}\n\n"
                       f"All-funds list also at:\n{all_csv}\n\n"
                       "Use the filtered CSV as input for Fetch Fund Metrics.")
            else:
                msg = (f"All fund names saved to:\n{self._out_path}\n\n"
                       "Use this file as input for Fetch Fund Metrics.")
            QMessageBox.information(self, "Complete", msg)
        else:
            msg = err or f"Process exited with code {returncode}"
            self._log(f"\n✗ Error: {msg}")
            QMessageBox.critical(self, "Fetch Error", msg)


class FetchFundMetricsDialog(QDialog):
    """
    Dialog for  Fund Data → Fetch Fund Metrics.

    1. The funds are the ones in the database (get_funds_data --input db).
    2. Output is written to  <output_dir>/Fund_Metrics_Output.csv.
    3. get_funds_data.py is invoked as a subprocess; live log is shown in a text area.
    4. Optional: number of worker threads (default 4).
    5. `on_done(metrics file, this window)` runs after a successful fetch.
    """

    def __init__(self, output_dir: Path, parent=None, on_done=None):
        super().__init__(parent)
        self.output_dir = output_dir
        self._on_done = on_done
        self.setWindowTitle("Fetch Fund Metrics")
        self.resize(700, 560)

        layout = QVBoxLayout(self)

        layout.addWidget(QLabel(
            "Works out the figures for every fund in your database."))

        # ── Workers spinner ───────────────────────────────────────────────────
        row2 = QHBoxLayout()
        row2.addWidget(QLabel("Parallel workers:"))
        self.workers_spin = QSpinBox()
        self.workers_spin.setRange(1, 16)
        self.workers_spin.setValue(4)
        row2.addWidget(self.workers_spin)
        row2.addStretch()
        lbl_out = QLabel(
            f"Output: {self.output_dir / 'Fund_Metrics_Output.csv'}"
        )
        lbl_out.setStyleSheet("color:#555;font-size:10px;")
        row2.addWidget(lbl_out)
        layout.addLayout(row2)

        # ── Log area ──────────────────────────────────────────────────────────
        layout.addWidget(QLabel("Log:"))
        self.log_area = QTextEdit()
        self.log_area.setReadOnly(True)
        self.log_area.setFont(QFont("Courier", 9))
        self.log_area.setStyleSheet("background:#1e1e1e;color:#dcdcdc;")
        layout.addWidget(self.log_area)

        # ── Buttons ───────────────────────────────────────────────────────────
        btn_row = QHBoxLayout()
        self.btn_run = QPushButton("▶  Run")
        self.btn_run.setStyleSheet(
            "background:#2ecc71;color:white;font-weight:bold;"
            "padding:6px 20px;border-radius:4px;")
        self.btn_run.clicked.connect(self._run)
        btn_row.addWidget(self.btn_run)
        btn_row.addStretch()
        btn_close = QPushButton("Close")
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        layout.addLayout(btn_row)

        self._worker = None

    def _log(self, text: str):
        self.log_area.append(text)
        sb = self.log_area.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _run(self):
        output_path = str(self.output_dir / "Fund_Metrics_Output.csv")
        error_path  = str(self.output_dir / "Fund_Metrics_Errors.csv")

        # Build command: run get_funds_data as a module under the same interpreter
        cmd = module_command(
            "swp_planner.funddata.get_funds_data",
            "--input",   "db",
            "--output",  output_path,
            "--workers", str(self.workers_spin.value()),
        )
        self._log(f"\n$ {' '.join(cmd)}\n")
        self.btn_run.setEnabled(False)

        signals = _WorkerSignals()
        signals.log_line.connect(self._log)
        signals.finished.connect(self._on_finished)
        self._worker = _SubprocessWorker(cmd, signals)
        self._worker.setParent(self)  # Tie thread lifecycle to the dialog
        self._worker.start()

    def _on_finished(self, returncode: int, err: str):
        self.btn_run.setEnabled(True)
        if returncode == 0:
            out = self.output_dir / "Fund_Metrics_Output.csv"
            self._log(f"\n✓ Done. Output saved to:\n  {out}")
            QMessageBox.information(
                self, "Complete",
                f"Fund metrics saved to:\n{out}"
            )
            if self._on_done:
                self._on_done(out, self)
        else:
            msg = err or f"Process exited with code {returncode}"
            self._log(f"\n✗ Error: {msg}")
            QMessageBox.critical(self, "Error", msg)

    def _stop_worker(self):
        if self._worker and self._worker.isRunning():
            # tell the worker to kill its subprocess, then wait gracefully
            if hasattr(self._worker, "_proc") and self._worker._proc:
                try:
                    self._worker._proc.kill()
                except Exception:
                    pass
            self._worker.wait(3000)
            if self._worker.isRunning():
                self._worker.terminate()  # last resort
                self._worker.wait(1000)
            self._worker = None

    def closeEvent(self, event):
        self._stop_worker()
        super().closeEvent(event)

    def reject(self):
        self._stop_worker()
        super().reject()

    # Add this missing method
    def accept(self):
        self._stop_worker()
        super().accept()


# ═══════════════════════════════════════════════════════════════════════════════
# DIALOG 2: Allocate Capital
# ═══════════════════════════════════════════════════════════════════════════════

class AllocateCapitalDialog(QDialog):
    """
    Dialog for  Allocation → Allocate Capital  (multi-chunk version).

    Finds the steadiest mix of funds that earns at least the return asked for
    in each period, within the limits on the portfolio and on each fund, type
    and AMC.
    """

    _DEFAULT_CHUNK = staticmethod(lambda yf, yt: {
        "year_from":       yf,
        "year_to":         yt,
        "min_return":      6.85,
        "max_std_dev":     0.97,
        "max_dd":          0.75,
        "max_per_fund":    8.0,
        "max_per_type":    24.0,
        "min_per_fund":    2.0,
        "min_history":     7,
        "max_fund_std":    MAX_FUND_STD_PCT,
        "max_fund_dd":     MAX_FUND_DD_PCT,
        "max_per_amc":     16.0,
        "min_equity_frac": 0.0,
    })

    _COLUMNS = [
        ("min_return",      "Min Ret%",    "float", 0.1,  30.0,  2),
        ("max_std_dev",     "Vol%≤",       "float", 0.01, 50.0,  2),
        ("max_dd",          "Fall%≤",      "float", 0.01, 90.0,  2),
        ("max_per_fund",    "Max/Fund%",   "float", 1.0, 100.0,  1),
        ("min_per_fund",    "Min/Fund%",   "float", 0.0,  50.0,  1),
        ("max_per_type",    "Max/Type%",   "float", 1.0, 100.0,  1),
        ("max_per_amc",     "Max/AMC%",    "float", 1.0, 100.0,  1),
        ("min_equity_frac", "Min Eq%",     "float", 0.0, 100.0,  0),
        ("min_history",     "Min Hist Y",  "int",   1,    30,    0),
        ("max_fund_std",    "FStd%≤",      "float", 0.0,  10.0,  2),
        ("max_fund_dd",     "FDD%≤",       "float", 0.0,  10.0,  2),
    ]
    #: Worked out with the box ticked
    _RISK = ("max_std_dev", "max_dd", "max_fund_std", "max_fund_dd")

    def __init__(self, metrics_path: Path, output_dir: Path, state,
                 parent=None, all_scenarios=None, active_scenario_idx=0):
        super().__init__(parent)
        self.metrics_path = metrics_path
        self.output_dir   = output_dir
        self.state        = state
        self._all_scenarios = all_scenarios or []
        self._active_idx    = active_scenario_idx
        self.setWindowTitle(f"Allocate Capital (Option {active_scenario_idx+1})")
        self.resize(1100, 740)

        layout = QVBoxLayout(self)

        layout.addWidget(QLabel(
            f"<b>Input:</b> {metrics_path}  ({describe(metrics_path)})<br>"
            f"<b>Outputs:</b> {output_dir}/allocation_chunk_N_yrX-Y.csv"
            f"  +  allocation_summary.csv<br>"
            f"<b>Funds:</b> {_fund_choice()}"
        ))

        # ── Chunk table ───────────────────────────────────────────────────────
        self._chunk_label = QLabel(
            "<b>Time periods:</b>  Each row is one allocation period.  "
            "Year From/To refer to years 1–30 of the SWP plan.  "
            "Use ➕ Add Chunk to split the horizon into periods with different targets."
        )
        self._chunk_label.setToolTip(
            "Each period gets the steadiest mix that earns at least Min Ret%.\n"
            "Funds are shared between periods where possible.\n\n"
            "Vol% and Fall%: the highest volatility and worst fall allowed for\n"
            "the whole portfolio, as the weighted average of its funds. If\n"
            "Min Ret% cannot be earned within them, nothing is chosen and the\n"
            "window says what can be.\n\n"
            "FStd% and FDD%: the highest volatility and worst fall allowed for\n"
            "any one fund, on the figures View Fund Selection shows.\n"
            "0 = no limit.")
        layout.addWidget(self._chunk_label)

        # The chunk table, (re)built by _rebuild_chunk_table
        self._chunk_container = QVBoxLayout()
        layout.addLayout(self._chunk_container)
        self.chunk_table = None   # set by _rebuild_chunk_table

        self.chk_auto = QCheckBox(
            "Find the lowest Vol%, Fall%, FStd% and FDD% for the Min Ret% of "
            "each period")
        self.chk_auto.setToolTip(
            "Ticked: you set the return, and Run Allocation finds the mix that\n"
            "earns it with the least volatility and worst fall. The four\n"
            "limits are its results, and appear in the table. The log shows\n"
            "what a higher or lower return would cost in risk.\n\n"
            "Not ticked: you set the four limits yourself. After the run the\n"
            "table shows the figures of the mix found, and the log shows what\n"
            "your limits were.")
        self.chk_auto.setChecked(
            (state.allocation_params or {}).get("auto_risk", True))
        self.chk_auto.toggled.connect(self._show_auto)
        layout.addWidget(self.chk_auto)

        row = QHBoxLayout()
        self.btn_lowest = QPushButton("Find the Lowest Min Ret%")
        self.btn_lowest.setToolTip(
            "Tries returns on your whole plan and puts the lowest one that\n"
            "works in the table: every year's income requirement is met, and\n"
            "at least this much is left at the end. Several periods move\n"
            "together and keep the differences between them. The log shows what\n"
            "a higher return would leave, and at what risk. Takes a few\n"
            "minutes with several periods.")
        self.btn_lowest.clicked.connect(self._find_lowest)
        row.addWidget(self.btn_lowest)
        row.addWidget(QLabel("that meets the Annual Income Requirement and "
                             "leaves at least"))
        self.w_leave = QDoubleSpinBox()
        self.w_leave.setRange(0, 1e6)
        self.w_leave.setDecimals(0)
        self.w_leave.setSingleStep(50)
        self.w_leave.setSuffix(" L")
        self.w_leave.setValue(
            (state.allocation_params or {}).get("leave_at_end", 0.0))
        row.addWidget(self.w_leave)
        row.addWidget(QLabel("at the end of the plan"))
        row.addStretch()
        layout.addLayout(row)

        # ── History status label ──────────────────────────────────────────────
        # Shows "{n} funds with minimum history of {h} years selected out of {total}"
        # Updated live whenever the chunk table changes (any min_history value edit).
        self._lbl_history_status = QLabel("")
        self._lbl_history_status.setStyleSheet(
            "color: #2c3e50; font-size: 11px; padding: 2px 0px;")
        layout.addWidget(self._lbl_history_status)

        self._rebuild_chunk_table()

        # ── Copy allocation params from another scenario ──────────────────────
        self._cmb_copy = None
        if len(self._all_scenarios) > 1:
            from PySide6.QtWidgets import QComboBox
            copy_row = QHBoxLayout()
            copy_row.addWidget(QLabel("Copy allocation parameters from:"))
            self._cmb_copy = QComboBox()
            self._cmb_copy.addItem("—")
            for j in range(len(self._all_scenarios)):
                if j != self._active_idx:
                    has_params = bool(
                        self._all_scenarios[j].allocation_params
                        and self._all_scenarios[j].allocation_params.get("chunks"))
                    label = f"Option {j+1}"
                    if has_params:
                        n = len(self._all_scenarios[j].allocation_params["chunks"])
                        label += f" ({n} chunks)"
                    else:
                        label += " (no params)"
                    self._cmb_copy.addItem(label)
            self._cmb_copy.setFixedWidth(200)
            self._cmb_copy.setToolTip(
                "Copy the allocation parameters (corpus, chunk table)\n"
                "from another option into this dialog.\n"
                "You can then modify them before running.")
            self._cmb_copy.currentIndexChanged.connect(self._on_copy_from)
            copy_row.addWidget(self._cmb_copy)
            copy_row.addStretch()
            layout.addLayout(copy_row)

        # ── Load saved params from state if available ─────────────────────────
        self._load_saved_params()

        # ── Log area ──────────────────────────────────────────────────────────
        layout.addWidget(QLabel("Log:"))
        self.log_area = QTextEdit()
        self.log_area.setReadOnly(True)
        self.log_area.setFont(QFont("Courier", 9))
        self.log_area.setStyleSheet("background:#1e1e1e;color:#dcdcdc;")
        self.log_area.setMinimumHeight(180)
        layout.addWidget(self.log_area)

        # ── Buttons ───────────────────────────────────────────────────────────
        btn_row = QHBoxLayout()
        self.btn_run = QPushButton("▶  Run Allocation")
        self.btn_run.setStyleSheet(
            "QPushButton{background:#2ecc71;color:white;font-weight:bold;"
            "padding:6px 20px;border-radius:4px;}"
            "QPushButton:disabled{background:#cfd8d3;color:#8a9490;}")
        self.btn_run.clicked.connect(self._run)
        btn_row.addWidget(self.btn_run)

        self.lbl_years = QLabel("")
        self.lbl_years.setWordWrap(True)
        self._flash = QTimer(self)
        self._flash.setInterval(500)
        self._flash.timeout.connect(self._blink)
        btn_row.addWidget(self.lbl_years, 1)

        self.btn_apply_subs = QPushButton("⟳  Apply Substitutions")
        self.btn_apply_subs.setEnabled(False)
        self.btn_apply_subs.setToolTip(
            "Replaces a fund with one that returns more at the same or lower\n"
            "volatility, is taxed the same way and keeps to your limits.")
        self.btn_apply_subs.setStyleSheet(
            "QPushButton{background:#e8f5e9;border:1px solid #66bb6a;"
            "padding:6px 14px;border-radius:4px;}"
            "QPushButton:hover{background:#c8e6c9;}"
            "QPushButton:disabled{background:#f5f5f5;color:#999;}")
        self.btn_apply_subs.clicked.connect(self._apply_substitutions)
        btn_row.addWidget(self.btn_apply_subs)

        btn_row.addStretch()
        self.btn_ok = QPushButton("Accept & Close")
        self.btn_ok.setEnabled(False)
        self.btn_ok.clicked.connect(self.accept)
        btn_row.addWidget(self.btn_ok)
        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_cancel)
        layout.addLayout(btn_row)

        self._worker       = None
        self._result_paths = []
        self._set_running(False)

    def _set_running(self, on: bool):
        """While it runs, the periods stay as they were given to it."""
        self._running = on
        for w in (self.chunk_table, self.chk_auto, self._cmb_copy,
                  self.w_leave):
            if w is not None:
                w.setEnabled(not on)
        self._check_years()

    def _show_auto(self, on: bool):
        self.chunk_table.set_locked(self._RISK if on else ())
        self._check_years()

    def _check_years(self):
        """Run only when the periods cover the plan; flash what is wrong."""
        if not hasattr(self, "_running"):
            return                          # still being built
        said = self.chunk_table.problem()
        if not said and len(self.chunk_table.get_data()) > 5:
            said = "At most 5 periods"
        self.btn_run.setEnabled(not said and not self._running)
        self.btn_lowest.setEnabled(self.btn_run.isEnabled()
                                   and self.chk_auto.isChecked())
        self.lbl_years.setText(f"\u26a0 {said}" if said else "")
        self.lbl_years.setStyleSheet("color:#e00000;font-weight:bold;")
        if said:
            self._flash.start()
        else:
            self._flash.stop()

    def _blink(self):
        """Between red and a pale red, so that it can always be read."""
        pale = "#e00000" in self.lbl_years.styleSheet()
        self.lbl_years.setStyleSheet(
            f"color:{'#f5b0b0' if pale else '#e00000'};font-weight:bold;")

    def _rebuild_chunk_table(self, preserve_data: list = None):
        """Tear down and rebuild the chunk table, with these periods in it."""
        from swp_planner.gui.chunk_editor import ChunkTableWidget

        # Remove old widget if present
        if self.chunk_table is not None:
            self._chunk_container.removeWidget(self.chunk_table)
            self.chunk_table.setParent(None)
            self.chunk_table.deleteLater()

        default_fn = self._DEFAULT_CHUNK

        self.chunk_table = ChunkTableWidget(
            columns            = self._COLUMNS,
            make_default_chunk = default_fn,
            parent             = self,
            horizon            = self.state.horizon,
        )
        if self.chk_auto.isChecked():
            self.chunk_table.set_locked(self._RISK)
        self.chunk_table.setMinimumHeight(180)
        self._chunk_container.addWidget(self.chunk_table)

        # Connect live history-status update
        self.chunk_table.chunks_changed.connect(self._update_history_status)
        self.chunk_table.chunks_changed.connect(self._check_years)

        if preserve_data:
            # Merge old chunk data with new defaults so missing keys get defaults
            merged = []
            for old_chunk in preserve_data:
                new_c = default_fn(old_chunk.get("year_from", 1),
                                   old_chunk.get("year_to", self.state.horizon))
                new_c.update({k: v for k, v in old_chunk.items()
                              if k in new_c})
                merged.append(new_c)
            self.chunk_table.set_data(merged)
        else:
            self.chunk_table.set_data([default_fn(1, self.state.horizon)])

        # Trigger an initial status update
        self._update_history_status()
        self._check_years()

    def _update_history_status(self):
        """
        Recount eligible funds given the tightest min_history across all chunks
        and update the status label.  Reads the CSV lazily (cached after first load).
        """
        # Get the tightest (largest) min_history value across all chunks
        chunks_data = self.chunk_table.get_data() if self.chunk_table else []
        min_hist_years = max(
            (int(c.get("min_history", 7)) for c in chunks_data),
            default=7,
        )
        min_hist_months = min_hist_years * 12

        # Load the CSV and count — use a simple cache to avoid re-reading on every keystroke
        if not hasattr(self, "_hist_status_cache"):
            self._hist_status_cache = {}   # (path_str, months) -> (n_selected, n_total)

        cache_key = (str(self.metrics_path), min_hist_months)
        if cache_key not in self._hist_status_cache:
            try:
                import pandas as pd
                df = pd.read_csv(str(self.metrics_path))
                n_total = len(df)
                df["History_Months"] = pd.to_numeric(
                    df.get("History_Months", pd.Series(dtype=float)),
                    errors="coerce"
                ).fillna(0)
                n_selected = int((df["History_Months"] >= min_hist_months).sum())
                self._hist_status_cache[cache_key] = (n_selected, n_total)
            except Exception:
                self._hist_status_cache[cache_key] = (0, 0)

        n_sel, n_tot = self._hist_status_cache[cache_key]
        if n_tot > 0:
            self._lbl_history_status.setText(
                f"  📊  {n_sel} funds with minimum history of "
                f"{min_hist_years} year{'s' if min_hist_years != 1 else ''} "
                f"selected out of {n_tot} funds"
            )
        else:
            self._lbl_history_status.setText(
                "  ⚠  Could not read fund count from metrics CSV"
            )

    @staticmethod
    def _chunks_from(params: dict) -> list:
        """A saved plan's periods. Coarse plans saved before the limits on a
        single fund worked carry 1.5 for both, which nobody could see or
        change; those take the defaults instead."""
        chunks = [dict(c) for c in params["chunks"]]
        if not params.get("fund_limits_set") and params.get("mode") != "fine":
            for c in chunks:
                c.pop("max_fund_std", None)
                c.pop("max_fund_dd", None)
        return chunks

    def _total_money(self) -> float:
        """What the shares are shown as amounts of; it does not change them."""
        return (self.state.money_in() if self.state.schedule_only
                else self.state.total_allocation())

    def _load_saved_params(self):
        """Load allocation params from state.allocation_params if available."""
        params = getattr(self.state, 'allocation_params', None)
        if not params:
            return
        if "chunks" in params and params["chunks"]:
            self._rebuild_chunk_table(self._chunks_from(params))

    def _on_copy_from(self, combo_idx):
        """Copy allocation params from another scenario into this dialog."""
        if combo_idx == 0:
            return  # "—" selected
        other_indices = [j for j in range(len(self._all_scenarios))
                         if j != self._active_idx]
        source_idx = other_indices[combo_idx - 1]
        source = self._all_scenarios[source_idx]
        params = getattr(source, 'allocation_params', None)
        if not params or not params.get("chunks"):
            QMessageBox.information(
                self, "No Parameters",
                f"Option {source_idx+1} has no saved allocation parameters.\n"
                "Run Allocate Capital on that option first.")
            self._cmb_copy.setCurrentIndex(0)
            return
        # Apply the copied params
        self.chk_auto.setChecked(params.get("auto_risk", True))
        if "chunks" in params:
            self._rebuild_chunk_table(self._chunks_from(params))
        self._cmb_copy.setCurrentIndex(0)
        self._log(f"Copied allocation parameters from Option {source_idx+1}")

    def _log(self, text: str):
        self.log_area.append(text)
        sb = self.log_area.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _metrics_too_old(self) -> bool:
        """Whether the metrics lack what the weightage needs; says so."""
        weight = self.state.trough_weight
        if (self.state.conservative_36m and abs(weight - TROUGH_WEIGHT) > 1e-9
                and lacks_low_and_high(self.metrics_path)):
            QMessageBox.warning(
                self, "Fetch Fund Metrics First",
                f"The weightage of {weight:.2f} for minima needs newer fund "
                f"metrics than these:\n{self.metrics_path}\n"
                f"({describe(self.metrics_path)})\n\n"
                "Close this window, run Fund Data → Fetch Fund Metrics and "
                "wait for its Complete message. Then come back here.")
            return True
        return False

    def _find_lowest(self):
        """Look for the lowest Min Ret% with which the plan works."""
        if self._running or self._metrics_too_old():
            return
        chunks = self.output_dir / "_chunks_tmp.json"
        plan = self.output_dir / "_plan_tmp.json"
        try:
            chunks.write_text(json.dumps(self.chunk_table.get_data()),
                              encoding="utf-8")
            plan.write_text(json.dumps(self.state.to_dict()), encoding="utf-8")
        except OSError as exc:
            QMessageBox.critical(self, "Save Error", str(exc))
            return
        self._log_start = len(self.log_area.toPlainText())
        self._log("Looking for the lowest Min Ret%. This can take a few "
                  "minutes.")
        self._set_running(True)
        signals = _WorkerSignals()
        signals.log_line.connect(self._log)
        signals.finished.connect(self._on_lowest)
        self._worker = _SubprocessWorker(module_command(
            "swp_planner.optimiser.lowest_return",
            "--input", str(self.metrics_path), "--plan", str(plan),
            "--chunks-file", str(chunks),
            "--leave", str(self.w_leave.value())), signals)
        self._worker.setParent(self)
        self._worker.start()

    def _on_lowest(self, returncode: int, err: str):
        self._set_running(False)
        (self.output_dir / "_plan_tmp.json").unlink(missing_ok=True)
        said = self.log_area.toPlainText()[self._log_start:].splitlines()
        if returncode == 0:
            with open(self.output_dir / "_chunks_tmp.json",
                      encoding="utf-8") as f:
                self.chunk_table.set_data(json.load(f))
            self.chunk_table.chunks_changed.emit()
            self._log("\n✓ The returns are in the table. Change them if you "
                      "like, then press Run Allocation to choose the funds.")
            return
        failed = [x.split("✗", 1)[1].strip() for x in said if "✗" in x]
        QMessageBox.critical(self, "Lowest Min Ret%", err or "\n".join(failed)
                             or "The search failed. The log says why.")

    def _run(self):
        # Guard: don't start a second run while one is already in progress
        if self._worker and self._worker.isRunning():
            QMessageBox.warning(self, "Already Running",
                                "An allocation is still in progress.\n"
                                "Wait for it to finish or close and reopen the dialog.")
            return

        chunks = self.chunk_table.get_data()
        if not chunks:
            QMessageBox.warning(self, "No Chunks",
                                "Add at least one time-period chunk.")
            return
        for i, c in enumerate(chunks):
            if c.get("year_from", 0) > c.get("year_to", 0):
                QMessageBox.warning(self, "Invalid Chunk",
                    f"Chunk {i+1}: Year From > Year To.")
                return

        if self._metrics_too_old():
            return

        params = {
            "total_money":       self._total_money(),
            "chunks":            chunks,
            "mode":              "coarse",   # Optimize Sticky Portfolio reads it
            "pulp_commonality":  True,
            "fund_limits_set":   True,   # see _chunks_from
            "auto_risk":         self.chk_auto.isChecked(),
            "leave_at_end":      self.w_leave.value(),
        }

        # Persist to state so it survives project save/load
        import copy as _copy
        self.state.allocation_params = _copy.deepcopy(params)

        params_path = self.output_dir / "allocation_params.json"
        try:
            with open(params_path, "w", encoding="utf-8") as f:
                json.dump(params, f, indent=2)
            self._log(f"Params saved → {params_path}")
        except Exception as exc:
            QMessageBox.critical(self, "Save Error", str(exc))
            return

        # Write chunks to a temp JSON file (avoids Windows cmd-line length limits)
        chunks_file = str(self.output_dir / "_chunks_tmp.json")
        try:
            with open(chunks_file, "w", encoding="utf-8") as f:
                json.dump(chunks, f, indent=2)
        except Exception as exc:
            QMessageBox.critical(self, "Save Error", str(exc))
            return

        cmd = module_command(
            "swp_planner.optimiser.allocate_funds",
            "--input",             str(self.metrics_path),
            "--output-dir",        str(self.output_dir),
            "--total",             str(self._total_money()),
            "--chunks-file",       chunks_file,
            "--mode",              "coarse",
            "--pulp-commonality",
            *(["--auto-risk"] if self.chk_auto.isChecked() else []),
            *(["--conservative-36m", "--trough-weight",
               f"{self.state.trough_weight:.2f}"]
              if self.state.conservative_36m else []),
        )
        self._log_start = len(self.log_area.toPlainText())
        self._log(f"\n$ {' '.join(cmd)}\n")
        self._set_running(True)
        self.btn_ok.setEnabled(False)

        signals = _WorkerSignals()
        signals.log_line.connect(self._log)
        signals.finished.connect(self._on_finished)
        self._worker = _SubprocessWorker(cmd, signals)
        self._worker.setParent(self)  # Tie thread lifecycle to the dialog
        self._worker.start()

    def _show_mix(self):
        """Put the figures of the mix just saved in the table and the plan:
        Vol%, Fall%, FStd% and FDD%, as in the report. They are rounded up, so
        that as limits they allow this same mix."""
        import pandas as pd

        from swp_planner.optimiser.best_mix import LIMITS, _up
        chunks = self.chunk_table.get_data()
        for i, (period, path) in enumerate(self._result_paths):
            row = next((c for c in chunks
                        if c["year_from"] == period["year_from"]
                        and c["year_to"] == period["year_to"]), None)
            if row is None:
                continue
            df = pd.read_csv(path, encoding="utf-8-sig")
            df = df[df["Fund Name"].notna()
                    & (df["Fund Type"].fillna("") != "PORTFOLIO TOTAL")]
            money, std, fall = (
                pd.to_numeric(df[c], errors="coerce").abs()
                for c in ("Allocation_L", "Std_Dev_used", "Max_DD_used"))
            if not money.sum() > 0 or std.isna().any() or fall.isna().any():
                self._log(f"  \u26a0 {path.name} lacks figures; the table keeps "
                          f"the old ones for Years {row['year_from']}-"
                          f"{row['year_to']}.")
                continue
            found = dict(zip(LIMITS, map(_up, (
                (money * std).sum() / money.sum(),
                (money * fall).sum() / money.sum(), std.max(), fall.max())),
                strict=True))
            if not self.chk_auto.isChecked():
                self._log(
                    f"  Years {row['year_from']}-{row['year_to']}: "
                    + ", ".join(f"{name} {row[k]:g} \u2192 {found[k]:g}"
                                for name, k in zip(
                                    ("Vol%", "Fall%", "FStd%", "FDD%"), LIMITS,
                                    strict=True)))
            row.update(found)
            self._result_paths[i] = (dict(row), path)
        self.chunk_table.set_data(chunks)
        self.state.allocation_params["chunks"] = chunks
        self._log("  The table shows the figures of this mix.")

    def _on_finished(self, returncode: int, err: str):
        self._set_running(False)
        summary_path = self.output_dir / "allocation_summary.csv"

        if returncode == 0 and summary_path.exists():
            self._log(f"\n✓ All chunks complete.  Summary → {summary_path}")

            chunks = self.chunk_table.get_data()
            self._result_paths = []
            for i, c in enumerate(chunks):
                p = (self.output_dir /
                     f"allocation_chunk_{i+1}"
                     f"_yr{c['year_from']}-{c['year_to']}.csv")
                if p.exists():
                    self._result_paths.append((c, p))

            if self._result_paths:
                self._show_mix()
                # Build allocation_chunks in state from all chunk CSVs
                self._build_allocation_chunks()
                # Also load last chunk into flat state.funds for backward compat
                self._load_chunk_into_state(self._result_paths[-1][1])

                # Re-import fund metrics so FundEntry objects carry the full
                # score set (Sharpe, Sortino, Calmar, etc.) that the allocation
                # CSVs do not include.  Also normalises max_dd to fraction form.
                if self.metrics_path and self.metrics_path.exists():
                    try:
                        n = self.state.import_fund_metrics(str(self.metrics_path))
                        self._log(f"  Re-imported fund metrics for {n} funds.")
                    except Exception as exc:
                        self._log(f"  ⚠ Could not re-import fund metrics: {exc}")

            self.btn_ok.setEnabled(True)

            # Enable Apply Substitutions if viz HTML exists (contains sub_advice)
            viz_path = self.output_dir / "portfolio_viz.html"
            self.btn_apply_subs.setEnabled(viz_path.exists())

            # Launch portfolio visualization in browser
            if viz_path.exists():
                import webbrowser
                webbrowser.open(viz_path.as_uri())

            QMessageBox.information(
                self, "Complete",
                f"Allocation complete.\n\n"
                f"{len(self._result_paths)} chunk CSV(s) + summary saved to:\n"
                f"{self.output_dir}\n\n"
                f"state.allocation_chunks updated ({len(self._result_paths)} chunks).\n"
                f"state.funds loaded from chunk {len(self._result_paths)} "
                f"(most recent period).\n"
                f"Use File → Save to persist the full project."
            )
        else:
            said = self.log_area.toPlainText()[self._log_start:].splitlines()
            failed = [x.split("✗", 1)[1].strip() for x in said
                      if x.strip().startswith("✗  Years")]
            msg = (err or "\n\n".join(failed)
                   or f"Process exited with code {returncode}")
            self._log(f"\n✗ Error: {msg}")
            QMessageBox.critical(self, "Allocation Error", msg)

    def _apply_substitutions(self):
        """
        Read sub_advice from the viz HTML, apply swaps to chunk CSVs,
        rebuild allocation_chunks, and regenerate the viz.
        """
        import json
        import re

        viz_path = self.output_dir / "portfolio_viz.html"
        if not viz_path.exists():
            QMessageBox.warning(self, "No Data",
                                "portfolio_viz.html not found.\n"
                                "Run allocation first.")
            return

        # Parse SUB array from the HTML
        html_text = viz_path.read_text(encoding="utf-8")
        m = re.search(r"var\s+SUB\s*=\s*(\[.*?\])\s*;", html_text, re.DOTALL)
        if not m:
            # Try const SUB = ...
            m = re.search(r"const\s+SUB\s*=\s*(\[.*?\])\s*;", html_text, re.DOTALL)
        if not m:
            QMessageBox.warning(self, "No Substitutions",
                                "No substitution data found in portfolio_viz.html.\n"
                                "Run the allocation again.")
            return

        try:
            sub_data = json.loads(m.group(1))
        except json.JSONDecodeError as e:
            QMessageBox.warning(self, "Parse Error",
                                f"Failed to parse substitution data:\n{e}")
            return

        # Filter to chunks with active substitutions (not dropped)
        active = [s for s in sub_data
                  if any(sub.get("candidate") for sub in s.get("substitutions") or [])]
        if not active:
            text = ("No fund returns more than one you hold with the same or "
                    "lower volatility, within your limits.")
            blocked = [f"{s['chunk_label']}: {b['held']} → {b['better']} "
                       f"({b['held_ret']:.2f}% → {b['better_ret']:.2f}%), "
                       f"{b['reason']}"
                       for s in sub_data for b in s.get("blocked", [])]
            if blocked:
                text += ("\n\nThese return more but would go over a limit:\n\n"
                         + "\n".join(blocked[:12]))
                if len(blocked) > 12:
                    text += f"\n… and {len(blocked) - 12} more, in the log"
            QMessageBox.information(self, "No Substitutions", text)
            return

        # Build summary for confirmation dialog
        summary_lines = []
        for sa in active:
            subs = [s for s in sa["substitutions"] if s.get("candidate")]
            summary_lines.append(sa.get("chunk_label",
                                        f"Chunk {sa.get('chunk_num', '?')}"))
            for s in subs:
                c = s["candidate"]
                summary_lines.append(
                    f"  − {s['outlier_name'][:45]}\n"
                    f"  + {c['name'][:45]}\n"
                    f"      Return {s['outlier_ret']:.2f}% → {c['ret']:.2f}%, "
                    f"volatility {s['outlier_std']:.2f}% → {c['std']:.2f}%, "
                    f"worst fall {s['outlier_dd']:.2f}% → {c['dd']:.2f}%")
            if sa.get("after_swap"):
                a, cur = sa["after_swap"], sa["current"]
                summary_lines.append(
                    f"  Portfolio: return {cur['ret']:.2f}% → {a['ret']:.2f}%, "
                    f"volatility {cur['std']:.2f}% → {a['std']:.2f}%")
            summary_lines.append("")

        reply = QMessageBox.question(
            self, "Apply Substitutions?",
            "The following fund swaps will be applied:\n\n" +
            "\n".join(summary_lines) +
            "\nThis will modify the chunk CSVs and summary.\n"
            "Continue?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        self._log("\n" + "═" * 70)
        self._log("  APPLYING SUBSTITUTIONS (GUI)")
        self._log("═" * 70)

        import numpy as np
        import pandas as pd

        applied = 0
        for sa in active:
            chunk_num = sa.get("chunk_num")
            subs = [s for s in sa["substitutions"] if s.get("candidate")]
            if not subs:
                continue

            # Find the CSV path for this chunk
            csv_path = None
            if chunk_num and 1 <= chunk_num <= len(self._result_paths):
                _, csv_path = self._result_paths[chunk_num - 1]

            if not csv_path or not csv_path.exists():
                self._log(f"  ⚠ CSV not found for chunk {chunk_num}")
                continue

            df = pd.read_csv(csv_path, encoding="utf-8-sig")
            df = df[df["Fund Name"].notna()].copy()
            # Separate portfolio total row if present
            total_mask = df["Fund Type"].fillna("") == "PORTFOLIO TOTAL"
            df = df[~total_mask].copy()

            for s in subs:
                oname = s["outlier_name"]
                cand  = s["candidate"]

                # Remove outlier
                o_mask = df["Fund Name"].str.strip() == oname.strip()
                if not o_mask.any():
                    self._log(f"  ⚠ {oname} not found in CSV — skipping")
                    continue

                o_row = df[o_mask].iloc[0]
                o_alloc = float(o_row.get("Allocation_L", 0))
                o_wt    = float(o_row.get("Weight_Pct", 0))
                df = df[~o_mask]

                # Add candidate with same allocation
                new_row = {
                    "Fund Name":    cand["name"],
                    "Fund Type":    cand.get("type", ""),
                    "Allocation_L": o_alloc,
                    "Weight_Pct":   o_wt,
                    "Ret_Pct":      cand.get("ret", 0),
                    "Std_Pct":      cand.get("std", 0),
                    "DD_Pct":       cand.get("dd", 0),
                }
                # Carry forward per-fund metrics from substitution advisor
                # (enriched by allocate_funds._substitution_advisor)
                #
                # CSV convention (set by allocator's save_allocation):
                #   Worst_Exp_Ret_%, Std_Dev_used, Max_DD_used, *_CAGR → percentage
                #   Sharpe_*, Sortino_*, Calmar_*, Combined_Ratio_* → raw ratios
                #
                # Candidate dict values:
                #   ret/std/dd → already percentage (advisor did ×100)
                #   cagr_*     → fractions from df_full (need ×100)
                #   sharpe/sortino/calmar/combined_ratio → raw ratios (no scaling)
                _metric_map = {
                    "Worst_Exp_Ret_%": ("ret", 1.0),
                    "Std_Dev_used":    ("std", 1.0),
                    "Max_DD_used":     ("dd", -1.0),  # dd stored as negative
                    "Sharpe_5Y":       ("sharpe_5y", None),
                    "Sharpe_10Y":      ("sharpe_10y", None),
                    "Sortino_5Y":      ("sortino_5y", None),
                    "Sortino_10Y":     ("sortino_10y", None),
                    "Calmar_5Y":       ("calmar_5y", None),
                    "Calmar_10Y":      ("calmar_10y", None),
                    "Combined_Ratio_10Y": ("combined_ratio_10y", None),
                    "1Y_CAGR":         ("cagr_1y", 100.0),   # fraction → %
                    "3Y_CAGR":         ("cagr_3y", 100.0),   # fraction → %
                    "5Y_CAGR":         ("cagr_5y", 100.0),   # fraction → %
                    "10Y_CAGR":        ("cagr_10y", 100.0),  # fraction → %
                }
                for csv_col, (cand_key, scale) in _metric_map.items():
                    v = cand.get(cand_key)
                    if v is not None and scale is not None:
                        new_row[csv_col] = v * scale
                    elif v is not None:
                        new_row[csv_col] = v
                df = pd.concat([df, pd.DataFrame([new_row])],
                               ignore_index=True)
                self._log(f"  C{chunk_num}: − {oname[:45]}")
                self._log(f"           + {cand['name'][:45]} "
                          f"(₹{o_alloc:.1f}L)")

            # Rewrite CSV

            # ── Recompute PORTFOLIO TOTAL summary row ────────────────────────
            # The original summary row was stripped; rebuild it from fund data.
            total_alloc_final = df["Allocation_L"].astype(float).sum()
            if total_alloc_final > 0:
                w = df["Allocation_L"].astype(float).values / total_alloc_final

                def _wtd_col(col):
                    if col not in df.columns:
                        return None
                    vals = pd.to_numeric(df[col], errors="coerce").fillna(0).values
                    return float(np.dot(w, vals))

                wtd_ret = _wtd_col("Worst_Exp_Ret_%")
                wtd_std = _wtd_col("Std_Dev_used")
                wtd_dd  = _wtd_col("Max_DD_used")

                # Sharpe/Sortino: weighted average, prefer 5Y, then 10Y, then 3Y
                def _wtd_ratio(*cols):
                    if not any(c in df.columns for c in cols):
                        return None
                    first = pd.Series(np.nan, index=df.index)
                    for c in cols:
                        if c in df.columns:
                            first = first.fillna(
                                pd.to_numeric(df[c], errors="coerce"))
                    vals = first.fillna(0).values
                    valid_mask = first.notna()
                    w_valid = w[valid_mask.values].sum()
                    return float(np.dot(w, vals) / w_valid) if w_valid > 1e-9 else None

                port_sharpe  = _wtd_ratio("Sharpe_5Y", "Sharpe_10Y", "Sharpe_3Y")
                port_sortino = _wtd_ratio("Sortino_5Y", "Sortino_10Y", "Sortino_3Y")
                port_calmar  = (wtd_ret / abs(wtd_dd)) if (wtd_dd and abs(wtd_dd) > 1e-9) else None

                summary_row = {c: "" for c in df.columns}
                summary_row.update({
                    "Fund Type":       "PORTFOLIO TOTAL",
                    "Allocation_L":    round(total_alloc_final, 2),
                })
                if wtd_ret is not None:
                    summary_row["Worst_Exp_Ret_%"] = round(wtd_ret, 4)
                if wtd_std is not None:
                    summary_row["Std_Dev_used"]    = round(wtd_std, 4)
                if wtd_dd is not None:
                    summary_row["Max_DD_used"]     = round(wtd_dd, 4)
                if port_sharpe is not None:
                    summary_row["Port_Sharpe"]     = round(port_sharpe, 4)
                if port_sortino is not None:
                    summary_row["Port_Sortino"]    = round(port_sortino, 4)
                if port_calmar is not None:
                    summary_row["Port_Calmar"]     = round(port_calmar, 4)
                df = pd.concat([df, pd.DataFrame([summary_row])],
                               ignore_index=True)

            df.to_csv(csv_path, index=False, encoding="utf-8-sig")
            self._log(f"  CSV updated: {csv_path.name}")
            applied += 1

        if applied:
            self._show_mix()
            # Rebuild allocation_chunks from updated CSVs
            self._build_allocation_chunks()
            self._load_chunk_into_state(self._result_paths[-1][1])

            # Re-import fund metrics so the rebuilt FundEntry objects get the
            # full score set (Sharpe, Sortino, Calmar, Alpha, Beta, etc.).
            # The allocation CSVs only carry Worst_Exp_Ret_%, Std_Dev_used,
            # Max_DD_used and CAGRs; _build_allocation_chunks therefore leaves
            # many FundEntry fields at 0.  Re-importing from the metrics CSV
            # restores them and — critically — resets max_dd to the fraction
            # convention (e.g. −0.004) that _update_chunk_yield_label expects.
            if self.metrics_path and self.metrics_path.exists():
                try:
                    n = self.state.import_fund_metrics(str(self.metrics_path))
                    self._log(f"  Re-imported fund metrics for {n} funds.")
                except Exception as exc:
                    self._log(f"  ⚠ Could not re-import fund metrics: {exc}")

            self.btn_apply_subs.setEnabled(False)

            # Refresh the portfolio viz HTML so browser shows updated stats
            self._refresh_viz_html()

            self._log(f"\n  ✓ {applied} chunk(s) updated with substitutions.")
            self._log("    state.allocation_chunks refreshed.")

            QMessageBox.information(
                self, "Substitutions Applied",
                f"{applied} chunk(s) updated.\n\n"
                f"state.allocation_chunks refreshed.\n"
                f"You can re-run allocation or Accept & Close.")
        else:
            QMessageBox.information(self, "No Changes",
                                   "No substitutions were applied.")

    def _refresh_viz_html(self):
        """
        Recompute per-chunk portfolio stats from the current chunk CSVs
        and patch the ``const C = [...]`` block in portfolio_viz.html so the
        browser view reflects substitutions / optimization changes.
        """
        import json as _json
        import re

        import numpy as np
        import pandas as pd

        viz_path = self.output_dir / "portfolio_viz.html"
        if not viz_path.exists() or not self._result_paths:
            return

        chunks_data = []
        for idx, (chunk_def, csv_path) in enumerate(self._result_paths, 1):
            if not csv_path.exists():
                continue
            df = pd.read_csv(csv_path, encoding="utf-8-sig")
            df = df[df["Fund Name"].notna()].copy()

            # Separate and read PORTFOLIO TOTAL row for Sharpe/Sortino/Calmar
            total_mask = df["Fund Type"].fillna("") == "PORTFOLIO TOTAL"
            port_sharpe = port_sortino = port_calmar = 0.0
            if total_mask.any():
                srow = total_mask.idxmax()
                def _rv(col):
                    try:
                        return float(df.at[srow, col])
                    except (KeyError, ValueError, TypeError):
                        return 0.0
                port_sharpe  = _rv("Port_Sharpe")
                port_sortino = _rv("Port_Sortino")
                port_calmar  = _rv("Port_Calmar")

            df = df[~total_mask].copy()
            df = df[df["Allocation_L"].fillna(0).astype(float) > 0].copy()
            if df.empty:
                continue

            alloc = df["Allocation_L"].astype(float).values
            total_alloc = alloc.sum()
            if total_alloc <= 0:
                continue
            w = alloc / total_alloc

            def _col(col):
                if col not in df.columns:
                    return np.zeros(len(df))
                return pd.to_numeric(df[col], errors="coerce").fillna(0).values

            # Worst_Exp_Ret_%, Std_Dev_used, Max_DD_used are in percentage
            ret_vals = _col("Worst_Exp_Ret_%")
            std_vals = _col("Std_Dev_used")
            dd_vals  = np.abs(_col("Max_DD_used"))

            wtd_ret = float(np.dot(w, ret_vals))
            wtd_std = float(np.dot(w, std_vals))
            wtd_dd  = float(np.dot(w, dd_vals))

            funds_list = []
            for i, (_, row) in enumerate(df.iterrows()):
                funds_list.append({
                    "name": str(row["Fund Name"]).strip(),
                    "wt":   round(float(w[i]) * 100, 2),
                    "ret":  round(float(ret_vals[i]), 2),
                    "std":  round(float(std_vals[i]), 2),
                    "dd":   round(float(dd_vals[i]), 2),
                    "type": str(row.get("Fund Type", "")),
                })

            chunks_data.append({
                "label":        f"C{idx} (Yr {chunk_def['year_from']}\u2013{chunk_def['year_to']})",
                "target_ret":   chunk_def.get("min_return", 6.85),
                "achieved_ret": round(wtd_ret, 3),
                "wtd_std":      round(wtd_std, 3),
                "wtd_dd":       round(wtd_dd, 3),
                "calmar":       round(port_calmar, 2),
                "sharpe":       round(port_sharpe, 3),
                "sortino":      round(port_sortino, 3),
                "n_funds":      len(df),
                "funds":        funds_list,
            })

        if not chunks_data:
            return

        # Patch const C = [...]; in the HTML
        html_text = viz_path.read_text(encoding="utf-8")
        new_json = _json.dumps(chunks_data, indent=2)
        replacement = f"const C = {new_json};"
        # Use a lambda replacement to prevent re from interpreting
        # backslash sequences inside the JSON (e.g. \u2013 en-dash)
        # as regex escape codes, which raises re.error.
        patched = re.sub(
            r"const\s+C\s*=\s*\[.*?\]\s*;",
            lambda _m: replacement,
            html_text,
            count=1,
            flags=re.DOTALL,
        )
        if patched != html_text:
            viz_path.write_text(patched, encoding="utf-8")
            self._log("  Viz HTML updated with new chunk stats.")

    def _stop_worker(self):
        if self._worker and self._worker.isRunning():
            # tell the worker to kill its subprocess, then wait gracefully
            if hasattr(self._worker, "_proc") and self._worker._proc:
                try:
                    self._worker._proc.kill()
                except Exception:
                    pass
            self._worker.wait(3000)
            if self._worker.isRunning():
                self._worker.terminate()  # last resort
                self._worker.wait(1000)
            self._worker = None

    def closeEvent(self, event):
        self._stop_worker()
        super().closeEvent(event)

    def reject(self):
        self._stop_worker()
        super().reject()

    # Add this missing method to AllocateCapitalDialog
    def accept(self):
        self._stop_worker()
        super().accept()

    def _build_allocation_chunks(self):
        """
        Read every chunk CSV and populate state.allocation_chunks.
        Also auto-populates state.return_chunks from each chunk's portfolio yield.
        """
        import logging
        import os
        log_path = os.environ.get("SWP_DEBUG_LOG")
        _log = logging.getLogger("main.debug")
        if log_path and not _log.handlers:
            _fh = logging.FileHandler(log_path, mode="a", encoding="utf-8")
            _fh.setFormatter(logging.Formatter("%(message)s"))
            _log.addHandler(_fh)
            _log.setLevel(logging.DEBUG)

        _log.debug("\n" + "=" * 70)
        _log.debug("_build_allocation_chunks CALLED")

        try:
            import pandas as pd

            from swp_planner.core.models import AllocationChunk, FundEntry, ReturnChunk

            new_alloc_chunks = []
            new_return_chunks = []

            for chunk_def, csv_path in self._result_paths:
                df = pd.read_csv(csv_path, encoding="utf-8-sig")
                if "Allocation_L" not in df.columns or "Fund Name" not in df.columns:
                    self._log(f"⚠  {csv_path.name}: missing columns, skipped.")
                    continue

                # Filter to real fund rows
                df = df[df["Fund Name"].notna()].copy()
                df = df[df["Fund Type"].fillna("") != "PORTFOLIO TOTAL"].copy()
                df = df[df["Allocation_L"].fillna(0) > 0].copy()

                col_type = "Fund Type" if "Fund Type" in df.columns else None

                def _fn(row, col):
                    return float(row[col]) if col in df.columns and pd.notna(row.get(col)) else None
                def _fb(row, *cols):
                    for c in cols:
                        v = _fn(row, c)
                        if v is not None:
                            return v
                    return 0.0
                # Columns ending in "_used" are written by allocate_funds.report()
                # as percentages (adj_std * 100, adj_dd * 100).  The raw fallback
                # columns (Std_Dev_10Y, Max_DD_10Y, etc.) are stored as fractions.
                # This helper reads the %_used column first; if absent it reads
                # the fraction column and multiplies by 100 for consistency.
                _FRAC_COLS = {
                    "Std_Dev_10Y", "Std_Dev_5Y", "Std_Dev_3Y",
                    "Max_Std_Dev_10Y", "Max_Std_Dev_5Y", "Max_Std_Dev_3Y",
                    "Max_DD_10Y", "Max_DD_5Y", "Max_DD_3Y",
                    "Worst_Max_DD_10Y", "Worst_Max_DD_5Y", "Worst_Max_DD_3Y",
                }
                def _fb_pct(row, *cols):
                    """Like _fb but scales raw fraction columns to % form."""
                    for c in cols:
                        v = _fn(row, c)
                        if v is not None:
                            return v * 100.0 if c in _FRAC_COLS else v
                    return 0.0

                funds = []
                for _, row in df.iterrows():
                    name  = str(row["Fund Name"]).strip()
                    alloc = float(row.get("Allocation_L", 0) or 0)
                    ftype = "debt"
                    amfi_ft = ""
                    if col_type:
                        t = str(row.get(col_type, ""))
                        amfi_ft = t.strip()
                        ftype = tax_category(t)
                        _log.debug(f"    {name[:40]:<40s} AMFI='{t[:35]}' → {ftype}  alloc={alloc:.2f}")
                    std_used = _fb_pct(row, "Std_Dev_used", "Std_Dev_10Y", "Std_Dev_5Y", "Std_Dev_3Y")
                    dd_used  = _fb_pct(row, "Max_DD_used",  "Max_DD_10Y",  "Max_DD_5Y",  "Max_DD_3Y")
                    funds.append(FundEntry(
                        name=name, fund_type=ftype, allocation=alloc,
                        std_dev=std_used,
                        sharpe  = _fb(row, "Sharpe_10Y",  "Sharpe_5Y",  "Sharpe_3Y"),
                        sortino = _fb(row, "Sortino_10Y", "Sortino_5Y", "Sortino_3Y"),
                        calmar  = _fb(row, "Calmar_10Y",  "Calmar_5Y",  "Calmar_3Y"),
                        alpha   = _fb(row, "Alpha_10Y"),
                        treynor = _fb(row, "Treynor_10Y"),
                        max_dd  = dd_used / 100.0,   # FundEntry: a fraction
                        beta    = _fb(row, "Beta_10Y"),
                        combined_ratio = _fb(row, "Combined_Ratio_10Y", "Combined_Ratio_5Y", "Combined_Ratio_3Y"),
                        cagr_1=_fn(row, "1Y_CAGR"), cagr_3=_fn(row, "3Y_CAGR"),
                        cagr_5=_fn(row, "5Y_CAGR"), cagr_10=_fn(row, "10Y_CAGR"),
                        amfi_fund_type=amfi_ft or None,
                    ))

                ac = AllocationChunk(
                    year_from=int(chunk_def["year_from"]),
                    year_to=int(chunk_def["year_to"]),
                    funds=funds,
                )
                # Write optimiser constraints (fixes 10-fund cap bug)
                ac.min_return      = float(chunk_def.get("min_return",      6.85)) / 100.0
                ac.max_std_dev     = float(chunk_def.get("max_std_dev",     0.97)) / 100.0
                ac.max_dd          = float(chunk_def.get("max_dd",          0.75)) / 100.0
                ac.max_per_fund    = float(chunk_def.get("max_per_fund",    8.0))  / 100.0
                ac.min_per_fund    = float(chunk_def.get("min_per_fund",    2.0))  / 100.0
                ac.max_per_type    = float(chunk_def.get("max_per_type",    24.0)) / 100.0
                ac.max_per_amc     = float(chunk_def.get("max_per_amc",     16.0)) / 100.0
                ac.min_equity_frac = float(chunk_def.get("min_equity_frac", 0.0))  / 100.0

                # ── Seed target_weights from THIS chunk's CSV fund allocations ─
                # Ground-truth weights come from the CSV, not from whatever was
                # previously in state (which may be stale from an old optimizer run).
                # The optimizer will overwrite these with its own results when it runs.
                total_alloc = sum(f.allocation for f in funds if f.allocation > 0)
                if total_alloc > 1e-9:
                    ac.target_weights = {
                        f.name: f.allocation / total_alloc
                        for f in funds if f.allocation > 0
                    }
                    _log.debug(
                        f"  Chunk Yr{ac.year_from}-{ac.year_to}: seeded "
                        f"{len(ac.target_weights)} target_weights from CSV"
                    )

                new_alloc_chunks.append(ac)

            self.state.allocation_chunks = new_alloc_chunks

            # ── Invalidate stale glide_path ───────────────────────────────
            self.state.glide_path = None

            # ── Import fund metrics BEFORE computing yield ────────────────
            # avg_cagr_* fields on FundEntry are only populated after
            # import_fund_metrics runs. Doing this before portfolio_yield()
            # ensures the return rate uses rolling averages, not point-in-time.
            _metrics_csv_early = self.output_dir / "Fund_Metrics_Output.csv"
            if _metrics_csv_early.exists():
                try:
                    self.state.import_fund_metrics(str(_metrics_csv_early))
                except Exception:
                    pass

            # ── Auto-derive return rate from portfolio yield ──────────────
            # Now that avg_cagr_* are populated, portfolio_yield() returns
            # the rolling-average-based yield (~7.4%) not point-in-time (~6.5%).
            for ac in self.state.allocation_chunks:
                rate = ac.portfolio_yield()
                new_return_chunks.append(ReturnChunk(
                    year_from=ac.year_from, year_to=ac.year_to,
                    annual_return=round(rate, 5)))

            # Auto-populate return_chunks (user can override via Return Rate dialog)
            if new_return_chunks:
                # Fill any gap to year 30
                if new_return_chunks[-1].year_to < 30:
                    last_rate = new_return_chunks[-1].annual_return
                    new_return_chunks.append(ReturnChunk(
                        new_return_chunks[-1].year_to + 1, 30, last_rate))
                self.state.return_chunks = new_return_chunks
                self._log(
                    "\n  Return rates auto-set from portfolio yields:\n" +
                    "\n".join(
                        f"    Yrs {c.year_from}–{c.year_to}: "
                        f"{c.annual_return*100:.3f}%"
                        for c in new_return_chunks
                    )
                )

            self._log(
                f"\n  state.allocation_chunks: "
                f"{len(new_alloc_chunks)} chunk(s) stored in config."
            )
        except Exception as exc:
            self._log(f"⚠  Could not build allocation_chunks: {exc}")

    def _load_chunk_into_state(self, csv_path: Path):
        """Read one chunk CSV, replace state.funds, log portfolio ratios."""
        import logging
        import os
        log_path = os.environ.get("SWP_DEBUG_LOG")
        _log = logging.getLogger("main.debug")
        if log_path and not _log.handlers:
            _fh = logging.FileHandler(log_path, mode="a", encoding="utf-8")
            _fh.setFormatter(logging.Formatter("%(message)s"))
            _log.addHandler(_fh)
            _log.setLevel(logging.DEBUG)

        _log.debug(f"\n  _load_chunk_into_state: {csv_path}")

        try:
            import pandas as pd

            from swp_planner.core.models import FundEntry

            df = pd.read_csv(csv_path, encoding="utf-8-sig")
            if "Allocation_L" not in df.columns or "Fund Name" not in df.columns:
                self._log(f"⚠  {csv_path.name}: missing expected columns.")
                return

            # Extract portfolio ratios from PORTFOLIO TOTAL summary row
            summary_mask = df["Fund Type"].fillna("") == "PORTFOLIO TOTAL"
            port_sharpe = port_sortino = port_calmar = None
            if summary_mask.any():
                srow = df[summary_mask].iloc[0]
                def _ratio(col):
                    v = srow.get(col, "")
                    try:
                        return float(v) if str(v) not in ("", "nan") else None
                    except (ValueError, TypeError):
                        return None
                port_sharpe  = _ratio("Port_Sharpe")
                port_sortino = _ratio("Port_Sortino")
                port_calmar  = _ratio("Port_Calmar")

            # Drop summary row and zero-allocation rows
            df = df[df["Fund Name"].notna()].copy()
            df = df[df["Fund Type"].fillna("") != "PORTFOLIO TOTAL"].copy()
            df = df[df["Allocation_L"].fillna(0) > 0].copy()

            col_type = "Fund Type" if "Fund Type" in df.columns else None

            def _f(row, col):
                return float(row[col]) if col in df.columns and pd.notna(row.get(col)) else 0.0
            def _fn(row, col):
                return float(row[col]) if col in df.columns and pd.notna(row.get(col)) else None
            def _fb(row, *cols):
                """Return first non-None value across fallback columns (10Y->5Y->3Y)."""
                for c in cols:
                    v = _fn(row, c)
                    if v is not None:
                        return v
                return 0.0
            # Columns ending in "_used" are written by allocate_funds.report()
            # as percentages (adj_std * 100, adj_dd * 100).  The raw fallback
            # columns (Std_Dev_10Y, Max_DD_10Y, etc.) are stored as fractions.
            _FRAC_COLS_2 = {
                "Std_Dev_10Y", "Std_Dev_5Y", "Std_Dev_3Y",
                "Max_Std_Dev_10Y", "Max_Std_Dev_5Y", "Max_Std_Dev_3Y",
                "Max_DD_10Y", "Max_DD_5Y", "Max_DD_3Y",
                "Worst_Max_DD_10Y", "Worst_Max_DD_5Y", "Worst_Max_DD_3Y",
            }
            def _fb_pct(row, *cols):
                """Like _fb but scales raw fraction columns to % form."""
                for c in cols:
                    v = _fn(row, c)
                    if v is not None:
                        return v * 100.0 if c in _FRAC_COLS_2 else v
                return 0.0

            new_funds = []
            for _, row in df.iterrows():
                name  = str(row["Fund Name"]).strip()
                alloc = float(row.get("Allocation_L", 0) or 0)
                ftype = "debt"
                amfi_ft = ""
                if col_type:
                    t = str(row.get(col_type, ""))
                    amfi_ft = t.strip()
                    ftype = tax_category(t)
                std_used = _fb_pct(row, "Std_Dev_used", "Std_Dev_10Y", "Std_Dev_5Y", "Std_Dev_3Y")
                dd_used  = _fb_pct(row, "Max_DD_used",  "Max_DD_10Y",  "Max_DD_5Y",  "Max_DD_3Y")
                new_funds.append(FundEntry(
                    name=name, fund_type=ftype, allocation=alloc,
                    std_dev=std_used,
                    sharpe  = _fb(row, "Sharpe_10Y",        "Sharpe_5Y",        "Sharpe_3Y"),
                    sortino = _fb(row, "Sortino_10Y",       "Sortino_5Y",       "Sortino_3Y"),
                    calmar  = _fb(row, "Calmar_10Y",        "Calmar_5Y",        "Calmar_3Y"),
                    alpha   = _fb(row, "Alpha_10Y"),
                    treynor = _fb(row, "Treynor_10Y"),
                    max_dd  = dd_used / 100.0,   # FundEntry: a fraction
                    beta    = _fb(row, "Beta_10Y"),
                    combined_ratio = _fb(row, "Combined_Ratio_10Y", "Combined_Ratio_5Y", "Combined_Ratio_3Y"),
                    cagr_1=_fn(row, "1Y_CAGR"), cagr_3=_fn(row, "3Y_CAGR"),
                    cagr_5=_fn(row, "5Y_CAGR"), cagr_10=_fn(row, "10Y_CAGR"),
                    amfi_fund_type=amfi_ft or None,
                ))

            self.state.funds    = new_funds
            self.state.fd_rate  = self.state.portfolio_yield()

            # ── Compute portfolio ratios from loaded funds if not in CSV ──
            if (port_sharpe is None or port_sortino is None or port_calmar is None) and new_funds:
                from swp_planner.core.models import _first_available
                total_alloc = sum(f.allocation for f in new_funds if f.allocation > 0)
                if total_alloc > 0:
                    w_sharpe = w_sortino = 0.0
                    w_ret = w_dd = 0.0
                    for f in new_funds:
                        if f.allocation <= 0:
                            continue
                        w = f.allocation / total_alloc
                        w_sharpe  += w * (f.sharpe or 0.0)
                        w_sortino += w * (f.sortino or 0.0)
                        cagr = _first_available(f.cagr_5, f.cagr_3, f.cagr_1, default=7.0)
                        w_ret += w * cagr
                        w_dd  += w * abs(f.max_dd or 0.0) * 100.0
                    if port_sharpe is None:
                        port_sharpe = w_sharpe
                    if port_sortino is None:
                        port_sortino = w_sortino
                    if port_calmar is None and w_dd > 1e-9:
                        port_calmar = w_ret / w_dd

            _log.debug(f"  _load_chunk_into_state: loaded {len(new_funds)} funds")
            fd = sum(f.allocation for f in new_funds if f.fund_type == 'debt')
            fe = sum(f.allocation for f in new_funds if f.fund_type == 'equity')
            fo = sum(f.allocation for f in new_funds if f.fund_type == 'other')
            _log.debug(f"    flat state.funds: D={fd:.2f} E={fe:.2f} O={fo:.2f}")
            for f in new_funds:
                if f.allocation > 0:
                    _log.debug(f"      {f.name[:45]:<45s} type={f.fund_type:<6s} alloc={f.allocation:.2f}")

            def _rs(v): return f"{v:.3f}" if v is not None else "n/a"
            self._log(
                f"\n  Loaded from {csv_path.name}: "
                f"{len(new_funds)} funds, "
                f"\u20b9{self.state.total_allocation():.1f} L  |  "
                f"Sharpe {_rs(port_sharpe)}  "
                f"Sortino {_rs(port_sortino)}  "
                f"Calmar {_rs(port_calmar)}"
            )
        except Exception as exc:
            self._log(f"⚠  Could not update state.funds from {csv_path.name}: {exc}")



# ═══════════════════════════════════════════════════════════════════════════════
# ENTRY POINT (when run directly — normally launched via run.py)
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()