#!/usr/bin/env python3
# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""Load every scheme's daily NAVs from AMFI into PostgreSQL.

    python3 scripts/nav_update.py              # from where the last run stopped
    python3 scripts/nav_update.py --status     # what is stored, no download
    python3 scripts/nav_update.py --from 2026-11-01     # fetch a range again

The first run loads the history since April 2006. It can be stopped at any
time and carries on from there when run again.
"""
from __future__ import annotations

import argparse
import datetime as dt
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from swp_planner.ingest import nav_store as N  # noqa: E402


def status(conn):
    N.apply_schema(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT max(to_date), max(loaded_at) FROM india.nav_load")
        upto, at = cur.fetchone()
        print(f"loaded up to {upto or 'nothing yet'}"
              + (f", last run {at:%Y-%m-%d %H:%M}" if at else ""))
        cur.execute("""SELECT COALESCE(kind, 'unsorted (raw only)'), count(*),
                       count(*) FILTER (WHERE last_date >= %s::date - 30)
                       FROM india.nav_scheme GROUP BY 1 ORDER BY 1""", (upto,))
        for kind, n, live in cur.fetchall():
            print(f"  {kind:<20} {n:>7,} schemes, {live:>6,} still reporting")
        cur.execute("SELECT count(DISTINCT scheme_code) FROM "
                    "india.nav_adjustment")
        print(f"  {cur.fetchone()[0]:,} had a split or consolidation taken out")
        cur.execute("SELECT count(*) FROM india.nav_pending")
        waiting = cur.fetchone()[0]
        if waiting:
            print(f"  {waiting:,} schemes wait to be adjusted; run without "
                  "--status")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dsn", default=N.default_dsn())
    ap.add_argument("--from", dest="start", type=dt.date.fromisoformat,
                    help="fetch again from this date (YYYY-MM-DD)")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args(argv)

    import psycopg2
    conn = psycopg2.connect(a.dsn)
    try:
        if a.status:
            status(conn)
        else:
            N.update(conn, start=a.start)
            status(conn)
    except N.NavError as exc:
        print(f"STOPPED: {exc}\nEverything before this is stored; run again "
              "to carry on.", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
