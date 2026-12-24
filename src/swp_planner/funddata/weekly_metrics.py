# Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
# See LICENSE in the project root for license information.
"""weekly_metrics.py -- keep data/funds/Fund_Metrics_Output.csv fresh, unasked.

    python -m swp_planner.funddata.weekly_metrics            # if it is due
    python -m swp_planner.funddata.weekly_metrics --now      # in any case

DUE means: older than this week's Monday, missing, or made before the
weightage and NAV columns existed. The app looks every minute while it is open, so a
Monday that was missed is made up for at the next start.

One run brings the NAVs in the database up to date, works out every fund, and
puts the new files in place only when all of it has succeeded. A failed run
changes nothing and is tried again after RETRY_AFTER. The risk-free rates in
the configuration file are left alone: they move every plan's minimum returns
and the file is under version control.

It runs on after the app is closed. A lock keeps a second app from starting
another one.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import datetime as dt
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import fcntl
except ImportError:                      # Windows: no lock, see running()
    fcntl = None

from swp_planner.config.chunk_defaults import TROUGH_WEIGHTS, low_high_column
from swp_planner.ingest import nav_store
from swp_planner.paths import FUNDS_DIR, LOGS_DIR, child_env, module_command

log = logging.getLogger(__name__)

METRICS, ERRORS = "Fund_Metrics_Output.csv", "Fund_Metrics_Errors.csv"
ROLLING = "rolling_data.json"
FAILED = "weekly_metrics_failed.json"
LOCK = ".weekly_metrics.lock"
RETRY_AFTER = dt.timedelta(hours=1)
# A result with fewer funds than this share of the last one is not a result.
LEAST_SHARE = 0.8


def _columns(path: Path) -> set:
    with open(path, newline="", encoding="utf-8-sig") as f:
        return {c.strip() for c in next(csv.reader(f), [])}


def has_weightages(path: Path) -> bool:
    """Does this metrics file hold the figure for every weightage?"""
    return {low_high_column(w) for w in TROUGH_WEIGHTS} <= _columns(path)


def complete(path: Path) -> bool:
    """Every weightage, and the NAVs that turn amounts into units."""
    return has_weightages(path) and "Latest_NAV" in _columns(path)


def _rows(path: Path) -> int:
    with open(path, newline="", encoding="utf-8-sig") as f:
        return max(0, sum(1 for _ in csv.reader(f)) - 1)


def due(now: dt.datetime | None = None, folder: Path | None = None) -> bool:
    now = now or dt.datetime.now()
    path = (folder or FUNDS_DIR) / METRICS
    if not path.exists() or not complete(path):
        return True
    monday = now.date() - dt.timedelta(days=now.weekday())
    return dt.date.fromtimestamp(path.stat().st_mtime) < monday


def last_failure(folder: Path | None = None) -> tuple | None:
    """(when, why) of a failure since the last success."""
    try:
        d = json.loads(((folder or FUNDS_DIR) / FAILED).read_text("utf-8"))
        return dt.datetime.fromisoformat(d["when"]), str(d["why"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def should_start(now: dt.datetime | None = None,
                 folder: Path | None = None) -> bool:
    now = now or dt.datetime.now()
    failure = last_failure(folder)
    waiting = failure and dt.timedelta(0) <= now - failure[0] < RETRY_AFTER
    return due(now, folder) and not waiting and not running(folder)


@contextlib.contextmanager
def _lock(folder: Path):
    """True inside if this process now holds the lock."""
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / LOCK, "w") as f:
        if fcntl is None:
            yield True
            return
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def running(folder: Path | None = None) -> bool:
    folder = folder or FUNDS_DIR
    if fcntl is None or not (folder / LOCK).exists():
        return False
    with _lock(folder) as free:
        return not free


def start() -> subprocess.Popen:
    """Start a run in the background; it outlives this process."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOGS_DIR / "weekly_metrics.log", "w", encoding="utf-8") as out:
        return subprocess.Popen(
            module_command("swp_planner.funddata.weekly_metrics"),
            env=child_env(), stdin=subprocess.DEVNULL, stdout=out,
            stderr=subprocess.STDOUT, start_new_session=True)


def _update_navs(dsn: str) -> None:
    """Fill the NAV tables forward. Without a loaded database there is nothing
    to do: get_funds_data then downloads fund by fund."""
    try:
        upto = nav_store.NavReader(dsn).loaded_to()
    except Exception as exc:
        log.info("no NAV database (%s)", str(exc).strip())
        return
    if upto is None:
        log.info("the NAV database is not loaded; run scripts/nav_update.py")
        return
    import psycopg2
    conn = psycopg2.connect(dsn)
    try:
        nav_store.update(conn, say=log.info)
    finally:
        conn.close()


def _work_out(output: Path) -> None:
    done = subprocess.run(
        module_command("swp_planner.funddata.get_funds_data", "--input", "db",
                       "--output", str(output), "--keep-risk-free"),
        env=child_env())
    if done.returncode:
        raise RuntimeError(f"get_funds_data stopped with code {done.returncode}")


def refresh(folder: Path | None = None, dsn: str | None = None) -> None:
    """One complete run. Raises if it fails, with the old files in place."""
    folder = folder or FUNDS_DIR
    for left_over in folder.glob(".new_*"):       # from a run cut short
        shutil.rmtree(left_over, ignore_errors=True)
    _update_navs(dsn or nav_store.default_dsn())
    new = Path(tempfile.mkdtemp(prefix=".new_", dir=folder))
    try:
        _work_out(new / METRICS)
        funds, before = _rows(new / METRICS), 0
        if (folder / METRICS).exists():
            before = _rows(folder / METRICS)
        if not complete(new / METRICS) or funds < LEAST_SHARE * before:
            raise RuntimeError(f"only {funds:,} funds came out complete, "
                               f"against {before:,} last time")
        (folder / ERRORS).unlink(missing_ok=True)
        for name in (ERRORS, ROLLING, METRICS):       # the metrics last
            if (new / name).exists():
                os.replace(new / name, folder / name)
        log.info("%s: %d funds", folder / METRICS, funds)
    finally:
        shutil.rmtree(new, ignore_errors=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--now", action="store_true", help="even if it is not due")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    with _lock(FUNDS_DIR) as mine:
        if not mine:
            log.info("already running")
            return 0
        if not (a.now or due()):
            log.info("not due")
            return 0
        with contextlib.suppress(AttributeError, OSError):
            os.nice(10)
        try:
            refresh()
        except Exception as exc:
            log.exception("failed; the last metrics stay in use")
            (FUNDS_DIR / FAILED).write_text(json.dumps(
                {"when": dt.datetime.now().isoformat(timespec="seconds"),
                 "why": " ".join(str(exc).split()) or type(exc).__name__}),
                encoding="utf-8")
            return 1
        (FUNDS_DIR / FAILED).unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
