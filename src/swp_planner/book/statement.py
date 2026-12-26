# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""statement.py -- compare the record with a statement, and complete it.

What can be read:

* the detailed consolidated account statement (CAS) of CAMS and KFintech, a
  PDF: every transaction of units held in folios
* the CAS of NSDL or CDSL, a PDF: what is held in demat accounts, but not the
  transactions of mutual funds in a form that can be used
* a tradebook of a broker as CSV, with columns for ISIN, date, buy or sell,
  quantity and price: the transactions of units in demat form

Reading only proposes. A statement's figures replace what was entered by hand
where both are the same purchase or sale, as a reversal and a new entry.
"""
from __future__ import annotations

import csv
import datetime as dt
import re
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from swp_planner.book import ledger
from swp_planner.book.ledger import BUY, CHANGE, SELL, Entry, LedgerError
from swp_planner.book.store import Book

#: Days between the date somebody entered and that of the NAV
APART = 7
#: Units on a statement and by hand differ by rounding, or by a wrong NAV
NEAR = Decimal("0.02")

NEW, SAME, DIFFERENT, MISSING, BY_HAND = (
    "new", "same", "different", "missing", "by hand")


@dataclass
class Row:
    """One line of a statement that changed the units held."""
    on: dt.date
    kind: str
    account: str                        # as the statement has it
    name: str                           # of the fund, as it has it
    units: Decimal
    nav: Decimal
    isin: str = ""
    code: Optional[int] = None          # AMFI code
    stamp: Decimal = Decimal(0)
    stt: Decimal = Decimal(0)
    reinvested: bool = False
    note: str = ""
    to: Optional["Row"] = None          # CHANGE: what it became


@dataclass
class Held:
    account: str
    name: str
    isin: str
    units: Decimal
    code: Optional[int] = None


@dataclass
class Statement:
    source: str
    rows: List[Row] = field(default_factory=list)
    held: List[Held] = field(default_factory=list)
    #: account -> its holder, where the statement says
    holders: Dict[str, str] = field(default_factory=dict)
    first: Optional[dt.date] = None
    last: Optional[dt.date] = None
    #: For the user: what could not be used
    notes: List[str] = field(default_factory=list)

    @property
    def accounts(self) -> List[str]:
        return sorted({r.account for r in self.rows}
                      | {h.account for h in self.held})


@dataclass
class Finding:
    """One line of the comparison."""
    kind: str
    row: Optional[Row] = None
    entry: Optional[Entry] = None       # what the record has
    new: Optional[Entry] = None         # what would be entered
    text: str = ""


# ── reading ──────────────────────────────────────────────────────────────────

def read(path: Path, password: str = "") -> Statement:
    path = Path(path)
    if path.suffix.lower() == ".csv":
        return read_tradebook(path)
    try:
        import casparser
        from casparser.exceptions import CASParseError, IncorrectPasswordError
    except ImportError:
        raise LedgerError(
            "Reading statements in PDF needs the package casparser. Install it "
            "with\n\npip install casparser\n\nand try again.") from None
    try:
        data = casparser.read_cas_pdf(str(path), password)
    except IncorrectPasswordError:
        raise LedgerError("The password does not open this file. It is the one "
                          "you chose when you asked for the statement, or your "
                          "PAN in capitals.") from None
    except CASParseError as exc:
        raise LedgerError(f"This file could not be read as a consolidated "
                          f"account statement:\n\n{exc}") from None
    return from_cas(data if isinstance(data, dict)
                    else data.model_dump(by_alias=True, mode="python"))


def _date(x) -> dt.date:
    if isinstance(x, dt.datetime):
        return x.date()
    if isinstance(x, dt.date):
        return x
    for form in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%y",
                 "%d %b %Y"):
        try:
            return dt.datetime.strptime(str(x).strip()[:11].strip(), form).date()
        except ValueError:
            pass
    raise LedgerError(f"“{x}” is not a date that can be read.")


def _text(x) -> str:
    return str(getattr(x, "value", x) or "")


def from_cas(data: dict) -> Statement:
    """What casparser makes of a PDF, as a Statement."""
    period = data.get("statement_period") or {}
    out = Statement(_text(data.get("file_type")) or "CAS",
                    notes=list(data.get("parse_warnings") or []))
    if period.get("from"):
        out.first, out.last = _date(period["from"]), _date(period["to"])
    for a in data.get("accounts") or []:
        label = " ".join(x for x in (a.get("name"), a.get("client_id")) if x)
        out.holders[label] = ", ".join(
            o["name"] for o in a.get("owners") or [])
        for f in a.get("mutual_funds") or []:
            out.held.append(Held(label, f.get("name") or f["isin"], f["isin"],
                                 Decimal(f["balance"]),
                                 int(f["amfi"]) if f.get("amfi") else None))
    if data.get("accounts"):
        out.notes.append(
            "A depository's statement shows what is held, and so can only be "
            "compared. For the transactions, use your broker's tradebook.")
    elif _text(data.get("cas_type")) == "SUMMARY":
        out.notes.append("This is a summary, without transactions. Ask CAMS or "
                         "KFintech for the detailed statement.")
    for folio in data.get("folios") or []:
        account = _text(folio["folio"]).replace(" ", "")
        if folio.get("name"):
            out.holders[account] = folio["name"]
        for s in folio["schemes"]:
            _scheme(out, account, s)
    out.rows.sort(key=lambda r: r.on)
    _pair_mergers(out)
    return out


_IN = {"PURCHASE", "PURCHASE_SIP", "SWITCH_IN", "DIVIDEND_REINVEST",
       "SWITCH_IN_MERGER"}
_OUT = {"REDEMPTION", "SWITCH_OUT", "SWITCH_OUT_MERGER"}


def _scheme(out: Statement, account: str, s: dict) -> None:
    name = re.sub(r"\s+", " ", s["scheme"]).strip()
    same = dict(account=account, name=name, isin=s.get("isin") or "",
                code=int(s["amfi"]) if s.get("amfi") else None)
    if Decimal(s.get("open") or 0) > 0:
        out.notes.append(
            f"{name}: {s['open']} units were held before the statement begins, "
            "and their purchases are not in it. Ask for one from the first "
            "purchase on.")
    rows: List[Row] = []
    for t in s["transactions"]:
        kind, units = _text(t["type"]), Decimal(t.get("units") or 0)
        on = _date(t["date"])
        cost = abs(Decimal(t.get("amount") or 0))
        if kind in ("STAMP_DUTY_TAX", "STT_TAX"):
            # Printed below the purchase or the sale it belongs to
            wanted = BUY if kind == "STAMP_DUTY_TAX" else SELL
            for r in reversed(rows):
                if r.on == on and r.kind == wanted:
                    if wanted == BUY:
                        r.stamp += cost
                    else:
                        r.stt += cost
                    break
            continue
        if not units:
            continue                    # a payout, or a remark
        nav = Decimal(t.get("nav") or 0)
        if nav <= 0 and cost:
            nav = (cost / abs(units)).quantize(Decimal("0.0001"))
        row = Row(on, BUY if units > 0 else SELL, units=abs(units), nav=nav,
                  reinvested=kind == "SWITCH_IN",
                  note=re.sub(r"\s+", " ", t.get("description") or ""), **same)
        if kind in _IN | _OUT and nav > 0:
            if kind.endswith("MERGER"):
                row.kind = kind
            rows.append(row)
        else:
            out.notes.append(
                f"{on:%d %b %Y}, {name}: “{row.note}”, {units} units. Enter this "
                "by hand if it applies.")
    out.rows += rows
    out.held.append(Held(account, name, same["isin"], Decimal(s["close"]),
                         same["code"]))


def _pair_mergers(out: Statement) -> None:
    ins = [r for r in out.rows if r.kind == "SWITCH_IN_MERGER"]
    for r in [r for r in out.rows if r.kind == "SWITCH_OUT_MERGER"]:
        to = [i for i in ins if i.account == r.account
              and abs((i.on - r.on).days) <= APART]
        if len(to) == 1:
            r.kind, r.to = CHANGE, to[0]
            ins.remove(to[0])
            out.rows.remove(to[0])
        else:
            out.rows.remove(r)
            out.notes.append(f"{r.on:%d %b %Y}, {r.name}: merged into another "
                             "fund that could not be made out. Enter it under "
                             "Split or Merger.")
    for r in ins:
        out.rows.remove(r)
        out.notes.append(f"{r.on:%d %b %Y}, {r.name}: units came from a merger "
                         "that could not be made out. Enter it under Split or "
                         "Merger.")


#: What brokers call the columns
_COLUMNS = {
    "isin": ("isin",),
    "date": ("trade_date", "trade date", "date", "order_date", "nav date"),
    "type": ("trade_type", "trade type", "type", "transaction_type",
             "transaction type", "buy/sell", "side"),
    "units": ("quantity", "units", "qty", "quantity allotted"),
    "nav": ("price", "nav", "average_price", "avg. price", "rate"),
    "name": ("symbol", "scheme", "scheme name", "scheme_name", "fund",
             "tradingsymbol", "name"),
    "account": ("client id", "client_id", "account", "demat"),
}


def read_tradebook(path: Path) -> Statement:
    out = Statement("Tradebook")
    with open(path, encoding="utf-8-sig", newline="") as f:
        lines = [r for r in csv.reader(f) if any(c.strip() for c in r)]
    where: Dict[str, int] = {}
    for n, line in enumerate(lines):
        cells = [c.strip().lower() for c in line]
        where = {k: next((cells.index(x) for x in names if x in cells), -1)
                 for k, names in _COLUMNS.items()}
        if min(where[k] for k in ("isin", "date", "type", "units", "nav")) >= 0:
            break
    else:
        raise LedgerError("This CSV has no line with the columns ISIN, date, "
                          "trade type, quantity and price.")
    for line in lines[n + 1:]:
        def cell(k, line=line):
            i = where[k]
            return line[i].strip() if 0 <= i < len(line) else ""
        isin = cell("isin").upper()
        if not isin.startswith("INF"):
            continue                    # a share, not a fund; or a total
        try:
            units = abs(Decimal(cell("units").replace(",", "")))
            nav = Decimal(cell("nav").replace(",", ""))
        except InvalidOperation:
            raise LedgerError(f"This line cannot be read:\n\n{', '.join(line)}"
                              ) from None
        kind = BUY if cell("type").lower()[:1] in "bp" else SELL
        if units <= 0 or nav <= 0:
            continue
        out.rows.append(Row(
            _date(cell("date")), kind, cell("account") or Path(path).stem,
            cell("name") or isin, units, nav, isin,
            stamp=ledger.paisa(units * nav * ledger.STAMP_DUTY)
            if kind == BUY else Decimal(0)))
    out.rows = _joined(sorted(out.rows, key=lambda r: r.on))
    if out.rows:
        out.first, out.last = out.rows[0].on, out.rows[-1].on
        out.notes.append("Stamp duty is worked out; a tradebook does not have "
                         "it. Switches show as a sale and a purchase.")
    return out


def _joined(rows: List[Row]) -> List[Row]:
    """Parts of one order: the same fund, day, side and price."""
    out: Dict[tuple, Row] = {}
    for r in rows:
        k = r.on, r.kind, r.account, r.isin, r.nav
        if k in out:
            out[k].units += r.units
            out[k].stamp += r.stamp
        else:
            out[k] = r
    return list(out.values())


# ── which fund ───────────────────────────────────────────────────────────────

def code_finder(conn) -> Callable[[object], Optional[int]]:
    """Row or Held -> AMFI code. The ISIN decides, as it is the unit's own."""
    known: Dict[str, int] = {}
    with conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass('india.nav_scheme')")
        if cur.fetchone()[0]:
            cur.execute("SELECT isin, isin_reinvest, scheme_code FROM "
                        "india.nav_scheme")
            for a, b, code in cur.fetchall():
                for isin in (a, b):
                    if isin:
                        known[isin.strip().upper()] = code
    return lambda x: known.get(x.isin.upper()) or x.code


# ── comparing ────────────────────────────────────────────────────────────────

def compare(book: Book, s: Statement, places: Dict[str, Tuple[str, str]],
            code_of: Callable[[object], Optional[int]],
            name_of: Callable[[int, str], str]) -> List[Finding]:
    """`places`: the statement's account -> (purse, account in the record);
    accounts that are not in it are left out. `name_of(code, name on the
    statement)`: what the app calls a fund."""
    entries = ledger.in_force(book.entries())
    free = [e for e in entries]
    orders = [o for o in book.orders() if not o.done]
    out: List[Finding] = []

    def entry_of(r: Row) -> Optional[Entry]:
        purse, account = places[r.account]
        code = code_of(r)
        if code is None:
            return None
        e = Entry(r.kind, r.on, purse, account, code, name_of(code, r.name),
                  r.units, r.nav if r.kind != CHANGE else Decimal(1), r.stamp,
                  stt=r.stt, reinvested=r.reinvested, note="from a statement")
        if r.kind == CHANGE:
            to = code_of(r.to)
            if to is None:
                return None
            e = replace(e, to_code=to, to_fund=name_of(to, r.to.name),
                        to_units=r.to.units)
        return e

    wanted: List[Finding] = []
    for r in s.rows:
        if r.account not in places:
            continue
        e = entry_of(r)
        if e is None:
            out.append(Finding(BY_HAND, r, text="This fund's code is not known: "
                               "load the NAVs, or enter it by hand"))
        elif r.on > book.today:
            out.append(Finding(BY_HAND, r, text="After the date of this book"))
        else:
            wanted.append(Finding(NEW, r, new=e))
    # The nearest go together, over all: else one takes another's partner
    pairs = sorted(
        (((abs((old.on - f.new.on).days), abs(old.units - f.new.units)), i, j)
         for i, f in enumerate(wanted) for j, old in enumerate(free)
         if (old.kind, old.key) == (f.new.kind, f.new.key)
         and abs((old.on - f.new.on).days) <= APART
         and abs(old.units - f.new.units) <= NEAR * f.new.units))
    used = set()
    for _, i, j in pairs:
        f, old = wanted[i], free[j]
        if f.entry is not None or j in used:
            continue
        used.add(j)
        f.entry = old
        n = f.new = replace(f.new, order_id=old.order_id, load=old.load,
                            emergency=old.emergency,
                            reinvested=old.reinvested or f.new.reinvested,
                            stt=f.new.stt or old.stt,
                            stamp=f.new.stamp if s.source != "Tradebook"
                            else old.stamp)
        off = [text for a, b, text in (
            (old.on, n.on, f"dated {old.on:%d %b %Y}"),
            (old.units, n.units, f"{old.units:,.4f} units"),
            (old.nav, n.nav, f"NAV {old.nav}"),
            (old.stamp, n.stamp, f"stamp duty {old.stamp}")) if a != b]
        # A statement prints units to three decimals
        close = (old.on == n.on and abs(old.units - n.units)
                 <= Decimal("0.001") and abs(old.nav - n.nav)
                 <= Decimal("0.0001") and abs(old.stamp - n.stamp) <= 1)
        f.kind = SAME if close else DIFFERENT
        f.text = "" if close else "The record has " + ", ".join(off)
    for f in wanted:
        if f.kind == NEW:
            for o in orders:
                if (o.purse, o.code, o.kind) == (f.new.purse, f.new.code,
                                                 f.new.kind) \
                        and (o.due.year, o.due.month) == (f.new.on.year,
                                                          f.new.on.month):
                    f.new = replace(f.new, order_id=o.id,
                                    reinvested=o.action == "reinvest",
                                    emergency=o.action == "emergency")
                    f.text = "In the To Do list"
                    break
            else:
                f.text = "Not in the record"
    out += wanted
    mine = set(places.values())
    if s.rows and s.first:
        out += [Finding(MISSING, entry=e, text="In the record, but not on the "
                        "statement") for j, e in enumerate(free)
                if j not in used and (e.purse, e.account) in mine
                and s.first <= e.on <= s.last]
    return out


def enter(book: Book, findings: List[Finding]) -> int:
    """Take over the new ones, and correct those that differ. All or none."""
    new = sorted((f for f in findings if f.kind in (NEW, DIFFERENT)),
                 key=lambda f: (f.new.on, f.new.kind == SELL))
    book.record_statement(
        [f.entry.id for f in new if f.kind == DIFFERENT],
        [f.new for f in new])
    return len(new)


def units_off(book: Book, s: Statement, places: Dict[str, Tuple[str, str]],
              code_of: Callable[[object], Optional[int]]) -> List[str]:
    """Where the units held on the statement's last day are not those of the
    record."""
    pos = ledger.position(book.entries(), s.last)
    told: Dict[tuple, Decimal] = {}
    names: Dict[tuple, str] = {}
    for h in s.held:
        if h.account in places:
            k = (*places[h.account], code_of(h))
            told[k] = told.get(k, Decimal(0)) + h.units
            names[k] = h.name
    out = []
    mine = set(places.values())
    for k in sorted({*told, *(k for k in pos.holdings if k[:2] in mine)},
                    key=str):
        has = pos.holdings[k].units if k in pos.holdings else Decimal(0)
        if abs(has - told.get(k, Decimal(0))) > Decimal("0.01"):
            name = names.get(k) or pos.holdings[k].fund
            out.append(f"{name}, {k[1]}: {told.get(k, Decimal(0)):,.4f} units "
                       f"on the statement, {has:,.4f} in the record")
    return out if s.held else []
