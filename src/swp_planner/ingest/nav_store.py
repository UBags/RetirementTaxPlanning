# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""nav_store.py -- every scheme's daily NAVs, from AMFI into PostgreSQL.

ONE REQUEST COVERS EVERY SCHEME for a range of dates, direct, regular and IDCW
alike, so the whole history is a few hundred requests and a daily top-up is
one. See db/india_nav_schema.sql for the tables.

update() fills forward from the newest date loaded. It goes back OVERLAP_DAYS
each time, because fund houses publish late and revise; unchanged rows are not
rewritten.
"""
from __future__ import annotations

import datetime as dt
import io
import logging
import os
import re
import threading
import time

import pandas as pd
import requests

from swp_planner.funddata import nav_adjust
from swp_planner.funddata.amfi_format import canonical_category
from swp_planner.paths import DB_DIR

log = logging.getLogger(__name__)

HISTORY_URL = "https://portal.amfiindia.com/DownloadNAVHistoryReport_Po.aspx"
NAMES_URL = "https://api.mfapi.in/mf"
SCHEMA_FILE = DB_DIR / "india_nav_schema.sql"
FIRST_DATE = dt.date(2006, 4, 1)        # AMFI's history starts here
CHUNK_DAYS = 30                         # AMFI allows at most 90
OVERLAP_DAYS = 7
BATCH = 1000                            # schemes adjusted per transaction
RETRIES = 4


class NavError(RuntimeError):
    """The feed cannot be trusted; nothing from this request is stored."""


def default_dsn():
    return os.environ.get("RTP_DSN") or "dbname=RetirementPlanning"


# ── AMFI's report ───────────────────────────────────────────────────────────

_NUMBER = re.compile(r"\d+(\.\d+)?")
_SECTION = re.compile(r"\((.+)\)\s*$")
_FIELDS = {"code": "scheme code", "name": "scheme name", "plan": "plan",
           "option": "option", "nav": "net asset value", "date": "date"}


def parse_report(text):
    """(schemes, navs, unreadable) from one NAV history report.

    schemes: code -> dict, from the newest row of each.
    navs: (code, date) -> the NAV as AMFI printed it.

    COLUMNS ARE FOUND BY THEIR HEADINGS, because AMFI has already inserted two
    in the middle once. NAVs that are not numbers ("N.A.", "#DIV/0!", "B.C.",
    "1000(Div0.18)") are counted and left out.
    """
    lines = iter(text.splitlines())
    at = {}
    for line in lines:
        heads = [h.strip().lower() for h in line.split(";")]
        if heads[0] == "scheme code":
            at = {k: heads.index(h) for k, h in _FIELDS.items() if h in heads}
            isins = [i for i, h in enumerate(heads) if h.startswith("isin")]
            break
    if not {"code", "name", "nav", "date"} <= set(at):
        raise NavError("AMFI's answer is not a NAV history report: "
                       + " ".join(text[:200].split()))

    schemes, navs, unreadable, dates = {}, {}, 0, {}
    category = amc = ""
    width = max(at.values()) + 1
    for line in lines:
        p = [x.strip() for x in line.split(";")]
        if len(p) == 1:
            section = _SECTION.search(p[0])
            if section:
                category = canonical_category(section.group(1))
            elif p[0]:
                amc = p[0]
            continue
        if len(p) < width or not p[at["code"]].isdigit():
            unreadable += 1
            continue
        nav = p[at["nav"]].replace(",", "")
        day = dates.get(p[at["date"]])
        if day is None:
            try:
                day = dt.datetime.strptime(p[at["date"]], "%d-%b-%Y").date()
            except ValueError:
                unreadable += 1
                continue
            dates[p[at["date"]]] = day
        if not _NUMBER.fullmatch(nav):
            unreadable += 1
            continue
        code = int(p[at["code"]])
        navs[code, day] = nav
        seen = schemes.get(code)
        first = day if seen is None else min(day, seen["first_date"])
        if seen is None or day >= seen["last_date"]:
            def cell(i):
                return p[i] if i is not None and p[i] not in ("", "-") else None
            seen = schemes[code] = dict(
                name=p[at["name"]], plan=cell(at.get("plan")),
                option=cell(at.get("option")),
                isin=cell(isins[0]) if isins else None,
                isin_reinvest=cell(isins[1]) if len(isins) > 1 else None,
                amc=amc or None, category=category or None, last_date=day)
        seen["first_date"] = first
    return schemes, navs, unreadable


def fetch_report(start, end, session=None):
    params = {"frmdt": f"{start:%d-%b-%Y}", "todt": f"{end:%d-%b-%Y}"}
    for attempt in range(1, RETRIES + 1):
        try:
            r = (session or requests).get(
                HISTORY_URL, params=params, timeout=(15, 600),
                headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            return r.content.decode("utf-8", "replace")
        except requests.RequestException as exc:
            if attempt == RETRIES:
                raise
            wait = 10 * 2 ** (attempt - 1)
            log.warning("AMFI request failed (%s); again in %ds", exc, wait)
            time.sleep(wait)


def check_complete(navs, start, end, today):
    """Refuse a report that stops short of the dates it was asked for.

    Recording it as loaded would leave a hole no later run goes back to fill.
    """
    days = {d for _, d in navs}
    if not days:
        raise NavError(f"AMFI returned no NAVs for {start} to {end}")
    edge = dt.timedelta(days=OVERLAP_DAYS)
    if min(days) > start + edge or max(days) < min(end, today) - edge:
        raise NavError(f"AMFI returned only {min(days)} to {max(days)} when "
                       f"asked for {start} to {end}")


# ── direct, regular or IDCW ─────────────────────────────────────────────────

_IDCW = re.compile(r"idcw|dividend|pay-?\s?out|re-?\s?invest|\bdiv\b"
                   r"|income distribution", re.I)
_DIRECT = re.compile(r"\bdirect\b", re.I)
_REGULAR = re.compile(r"\b(regular|growth|retail|institutional|cumulative"
                      r"|bonus|appreciation|etf|bees)\b|exchange traded", re.I)


def classify(name, plan=None, option=None, alt_name=None, category=None):
    """'idcw', 'direct', 'regular', or None when nothing says.

    IDCW comes first: a direct IDCW plan is 'idcw'. ETFs and the plans that
    existed before Direct ones did are 'regular'.
    """
    # "Dividend Yield Fund" is a strategy, not an option.
    names = re.sub(r"dividend yield", "", f"{name or ''} {alt_name or ''}",
                   flags=re.I)
    if _IDCW.search(option or names):
        return "idcw"
    everything = f"{names} {plan or ''} {option or ''}"
    if _DIRECT.search(f"{plan or names} {option or ''}"):
        return "direct"
    if _REGULAR.search(f"{everything} {category or ''}"):
        return "regular"
    return None


# ── storing ─────────────────────────────────────────────────────────────────

_COLS = ("name", "plan", "option", "alt_name", "isin", "isin_reinvest", "amc",
         "category", "kind", "first_date", "last_date")


def apply_schema(conn):
    with conn.cursor() as cur:
        cur.execute(SCHEMA_FILE.read_text(encoding="utf-8"))
    conn.commit()


def _copy(cur, table, columns, rows):
    buf = io.StringIO()
    for row in rows:
        buf.write("\t".join(map(str, row)) + "\n")
    buf.seek(0)
    cur.copy_expert(f"COPY {table} ({columns}) FROM STDIN", buf)


def known_schemes(conn):
    with conn.cursor() as cur:
        cur.execute(f"SELECT scheme_code, {', '.join(_COLS)} "
                    "FROM india.nav_scheme")
        return {r[0]: dict(zip(_COLS, r[1:])) for r in cur.fetchall()}


def _merge(old, new):
    """Newer facts win; a blank never replaces something known."""
    if old is None:
        out = dict(new, alt_name=None)
    else:
        ahead, behind = ((new, old) if new["last_date"] >= old["last_date"]
                         else (old, new))
        out = {k: ahead.get(k) or behind.get(k) for k in _COLS}
        out["alt_name"] = old["alt_name"]
        out["first_date"] = min(old["first_date"], new["first_date"])
        out["last_date"] = max(old["last_date"], new["last_date"])
    out["kind"] = classify(out["name"], out["plan"], out["option"],
                           out["alt_name"], out["category"])
    return out


def _save_schemes(cur, known, changed):
    """Write scheme rows; a scheme that changed kind is adjusted afresh."""
    from psycopg2.extras import execute_values
    rows, moved = [], []
    for code, new in changed.items():
        old = known.get(code)
        if old == new:
            continue
        if old is not None and old["kind"] != new["kind"]:
            moved.append((code, new["first_date"]))
        rows.append((code, *(new[c] for c in _COLS)))
        known[code] = new
    if rows:
        execute_values(cur, f"""
            INSERT INTO india.nav_scheme (scheme_code, {', '.join(_COLS)})
            VALUES %s ON CONFLICT (scheme_code) DO UPDATE SET
            {', '.join(f'{c} = EXCLUDED.{c}' for c in _COLS)}""", rows,
                       page_size=1000)
    if moved:
        execute_values(cur, """
            INSERT INTO india.nav_pending VALUES %s
            ON CONFLICT (scheme_code) DO UPDATE SET from_date =
            LEAST(nav_pending.from_date, EXCLUDED.from_date)""", moved)


def store_report(conn, known, parsed, start, end):
    """One report, in one transaction. Returns the number of rows changed."""
    schemes, navs, unreadable = parsed
    # A rollback must also undo what this did to `known`.
    fresh = dict(known)
    with conn, conn.cursor() as cur:
        _save_schemes(cur, fresh, {c: _merge(known.get(c), s)
                                   for c, s in schemes.items()})
        cur.execute("CREATE TEMP TABLE nav_in (scheme_code int, nav_date date,"
                    " nav numeric) ON COMMIT DROP")
        _copy(cur, "nav_in", "scheme_code, nav_date, nav",
              ((c, d, n) for (c, d), n in navs.items()))
        cur.execute("""
            WITH changed AS (
                INSERT INTO india.nav_raw AS r
                SELECT scheme_code, nav_date, nav FROM nav_in
                ON CONFLICT (scheme_code, nav_date) DO UPDATE
                    SET nav = EXCLUDED.nav WHERE r.nav <> EXCLUDED.nav
                RETURNING scheme_code, nav_date),
            pending AS (
                INSERT INTO india.nav_pending AS p
                SELECT scheme_code, min(nav_date) FROM changed GROUP BY 1
                ON CONFLICT (scheme_code) DO UPDATE
                    SET from_date = LEAST(p.from_date, EXCLUDED.from_date))
            SELECT count(*) FROM changed""")
        n = cur.fetchone()[0]
        cur.execute("""INSERT INTO india.nav_load (from_date, to_date,
                       rows_received, rows_changed, rows_unreadable)
                       VALUES (%s, %s, %s, %s, %s)""",
                    (start, end, len(navs), n, unreadable))
    known.clear()
    known.update(fresh)
    return n


def loaded_to(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT max(to_date) FROM india.nav_load")
        return cur.fetchone()[0]


def windows(start, end):
    """Date ranges of CHUNK_DAYS; a short last one joins its neighbour."""
    out = []
    while start <= end:
        stop = start + dt.timedelta(days=CHUNK_DAYS - 1)
        if (end - stop).days <= OVERLAP_DAYS + 3:
            stop = end
        out.append((start, stop))
        start = stop + dt.timedelta(days=1)
    return out


def fill_names(conn, known, session=None):
    """Sort schemes AMFI gives no plan or option for, by mfapi's fuller name."""
    blank = [c for c, s in known.items()
             if s["kind"] is None and s["alt_name"] is None]
    if not blank:
        return 0
    try:
        r = (session or requests).get(NAMES_URL, timeout=(15, 300))
        r.raise_for_status()
        names = {int(x["schemeCode"]): x["schemeName"] for x in r.json()}
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        log.warning("mfapi's scheme list is unavailable (%s); %d schemes stay "
                    "unsorted until the next run", exc, len(blank))
        return 0
    changed = {}
    for c in blank:
        s = dict(known[c], alt_name=names.get(c, ""))
        s["kind"] = classify(s["name"], s["plan"], s["option"], s["alt_name"],
                             s["category"])
        changed[c] = s
    with conn, conn.cursor() as cur:
        _save_schemes(cur, known, changed)
    return sum(s["kind"] is not None for s in changed.values())


# ── adjusted NAVs ───────────────────────────────────────────────────────────

def _series(cur, code):
    cur.execute("SELECT nav_date, nav FROM india.nav_raw WHERE scheme_code = %s"
                " ORDER BY nav_date", (code,))
    df = pd.DataFrame(cur.fetchall(), columns=["date", "nav"])
    df["date"] = pd.to_datetime(df["date"])
    df["nav"] = df["nav"].astype(float)
    return df


def _rebuild(cur, code, kind, category):
    """Adjust a whole series in Python, through the one shared rule."""
    df, changes = nav_adjust.adjust(
        _series(cur, code), code,
        strict=kind == "idcw" or nav_adjust.is_debt(category))
    cur.execute("DELETE FROM india.nav_adjusted WHERE scheme_code = %s", (code,))
    cur.execute("DELETE FROM india.nav_adjustment WHERE scheme_code = %s",
                (code,))
    _copy(cur, "india.nav_adjusted", "scheme_code, nav_date, nav, kind",
          ((code, d.date(), f"{n:.8f}", kind)
           for d, n in zip(df["date"], df["nav"])))
    for i, (cutoff, multiplier) in enumerate(changes):
        cur.execute("INSERT INTO india.nav_adjustment VALUES (%s, %s, %s, %s)",
                    (code, cutoff.date(), float(multiplier), i))


def adjust_pending(conn, progress=None):
    """Bring the adjusted tables up to date with the raw one.

    MOST SCHEMES NEVER HAD A SPLIT, and for those the adjusted rows are the raw
    rows, copied inside the database. Only a scheme whose new rows hold a jump
    past the thresholds, or that changed before an earlier correction, is
    rebuilt from its first NAV.
    """
    manual = [int(c) for c in nav_adjust.NAV_BASE_FIXES]
    done = rebuilt = 0
    while True:
        with conn, conn.cursor() as cur:
            cur.execute("""
                CREATE TEMP TABLE todo ON COMMIT DROP AS
                SELECT p.scheme_code, p.from_date, s.kind, s.category,
                       COALESCE((SELECT max(r.nav_date) FROM india.nav_raw r
                                  WHERE r.scheme_code = p.scheme_code
                                    AND r.nav > 0
                                    AND r.nav_date < p.from_date),
                                p.from_date) AS base_date
                  FROM india.nav_pending p JOIN india.nav_scheme s
                    ON s.scheme_code = p.scheme_code
                 ORDER BY p.scheme_code LIMIT %s""", (BATCH,))
            cur.execute("ANALYZE todo")
            cur.execute("SELECT count(*) FROM todo")
            n = cur.fetchone()[0]
            if not n:
                return done, rebuilt
            cur.execute("""
                SELECT t.scheme_code, t.kind, t.category FROM todo t
                 WHERE t.kind IS NOT NULL AND (
                       EXISTS (SELECT 1 FROM india.nav_adjustment a
                                WHERE a.scheme_code = t.scheme_code
                                  AND t.from_date <= a.cutoff)
                    OR (t.scheme_code = ANY(%s) AND NOT EXISTS (
                        SELECT 1 FROM india.nav_adjustment a
                         WHERE a.scheme_code = t.scheme_code))
                    OR t.scheme_code IN (
                        SELECT scheme_code FROM (
                            SELECT r.scheme_code, r.nav / lag(r.nav) OVER (
                                       PARTITION BY r.scheme_code
                                       ORDER BY r.nav_date) AS ratio
                              FROM india.nav_raw r JOIN todo USING (scheme_code)
                             WHERE r.nav > 0 AND r.nav_date >= base_date) q
                         WHERE ratio < %s OR ratio > %s))""",
                        (manual, nav_adjust.SPLIT_RATIO,
                         nav_adjust.CONSOLIDATION_RATIO))
            whole = cur.fetchall()
            for code, kind, category in whole:
                _rebuild(cur, code, kind, category)
            codes = [w[0] for w in whole]
            # A scheme that moved between tables is pending from its first NAV,
            # so this clears the old one too.
            cur.execute("""
                DELETE FROM india.nav_adjusted a USING todo t
                 WHERE a.scheme_code = t.scheme_code
                   AND a.nav_date >= t.from_date
                   AND NOT t.scheme_code = ANY(%s)""", (codes,))
            cur.execute("""
                INSERT INTO india.nav_adjusted (scheme_code, nav_date, nav, kind)
                SELECT r.scheme_code, r.nav_date, r.nav, t.kind
                  FROM india.nav_raw r JOIN todo t USING (scheme_code)
                 WHERE r.nav > 0 AND r.nav_date >= t.from_date
                   AND t.kind IS NOT NULL
                   AND NOT t.scheme_code = ANY(%s)""", (codes,))
            cur.execute("DELETE FROM india.nav_pending p USING todo t "
                        "WHERE p.scheme_code = t.scheme_code")
        done += n
        rebuilt += len(whole)
        if progress:
            progress(done, rebuilt)


def _load_report(fetch, start, end, today):
    """Fetch and check one report; a cut-off answer is asked for once more."""
    for attempt in (1, 2):
        try:
            parsed = parse_report(fetch(start, end))
            check_complete(parsed[1], start, end, today)
            return parsed
        except NavError as exc:
            if attempt == 2:
                raise
            log.warning("%s; asking again", exc)


def update(conn, start=None, end=None, fetch=fetch_report, today=None,
           say=print, names_session=None):
    """Load everything from where the last run stopped. Safe to interrupt."""
    today = today or dt.date.today()
    end = end or today
    apply_schema(conn)
    last = loaded_to(conn)
    if start is None:
        start = (FIRST_DATE if last is None
                 else last - dt.timedelta(days=OVERLAP_DAYS))
    say(f"last loaded: {last or 'nothing yet'}; loading {start} to {end}")
    known = known_schemes(conn)
    conn.commit()                       # hold nothing open while downloading
    todo = windows(start, end)
    for i, (a, b) in enumerate(todo, 1):
        t0 = time.monotonic()
        parsed = _load_report(fetch, a, b, today)
        n = store_report(conn, known, parsed, a, b)
        say(f"  {i}/{len(todo)}  {a} to {b}  {len(parsed[1]):,} NAVs, "
            f"{n:,} new or revised, {parsed[2]:,} unreadable "
            f"({time.monotonic() - t0:.0f}s)")
    if fill_names(conn, known, session=names_session):
        say("  sorted older schemes by mfapi's names")
    if len(todo) > 3:
        say("  updating table statistics")
        with conn, conn.cursor() as cur:
            cur.execute("ANALYZE india.nav_raw")
    done, rebuilt = adjust_pending(
        conn, lambda d, r: say(f"  adjusted {d:,} schemes") if d >= BATCH
        else None)
    say(f"adjusted NAVs updated for {done:,} schemes; {rebuilt:,} rebuilt "
        "for a split or consolidation")
    return done


# ── reading ─────────────────────────────────────────────────────────────────

class NavReader:
    """Read-only access for worker threads, a connection for each."""

    def __init__(self, dsn):
        self._dsn, self._local = dsn, threading.local()
        self._conn()                           # fail here, not in a worker

    def _conn(self):
        if getattr(self._local, "conn", None) is None:
            import psycopg2
            self._local.conn = psycopg2.connect(self._dsn, connect_timeout=10)
            self._local.conn.set_session(readonly=True, autocommit=True)
        return self._local.conn

    def _all(self, sql, *params):
        with self._conn().cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def loaded_to(self):
        """The newest date loaded, or None. An unfinished first load, or one
        whose adjusted tables are behind, does not count as loaded."""
        if self._all("SELECT to_regclass('india.nav_load')")[0][0] is None:
            return None
        if self._all("SELECT 1 FROM india.nav_pending LIMIT 1"):
            return None
        return self._all("SELECT max(to_date) FROM india.nav_load")[0][0]

    def raw(self, code):
        return self._all("SELECT nav_date, nav FROM india.nav_raw WHERE "
                         "scheme_code = %s ORDER BY nav_date", int(code))

    def adjusted(self, code):
        """([(date, nav)], [(cutoff, multiplier)])"""
        return (
            self._all("SELECT nav_date, nav FROM india.nav_adjusted WHERE "
                      "scheme_code = %s ORDER BY nav_date", int(code)),
            self._all("SELECT cutoff, multiplier FROM india.nav_adjustment "
                      "WHERE scheme_code = %s ORDER BY seq", int(code)))
