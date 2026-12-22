-- Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
-- See LICENSE in the project root for license information.
--
-- india_nav_schema.sql -- daily NAVs of every scheme AMFI reports.
--
-- TWO COPIES, ON PURPOSE. nav_raw is what AMFI published and nothing else.
-- nav_adjusted is the same series with splits and consolidations taken out,
-- and can always be rebuilt from nav_raw, so a wrong correction costs a
-- rebuild and never the data.
--
-- IDCW PAYOUTS ARE NOT ADJUSTED FOR. An IDCW plan's NAV drops when it pays
-- out, so its NAVs alone understate its return.
--
-- Every statement is idempotent; the loader applies this file on each run.

CREATE SCHEMA IF NOT EXISTS india;

CREATE TABLE IF NOT EXISTS india.nav_scheme (
    scheme_code     INTEGER PRIMARY KEY,
    name            TEXT    NOT NULL,      -- as AMFI writes it
    plan            TEXT,                  -- AMFI leaves both blank for most
    option          TEXT,                  -- schemes that closed long ago
    alt_name        TEXT,                  -- mfapi's name, for those
    isin            TEXT,
    isin_reinvest   TEXT,
    amc             TEXT,
    category        TEXT,
    kind            TEXT CHECK (kind IN ('direct', 'regular', 'idcw')),
                                           -- NULL: nothing says which
    first_date      DATE    NOT NULL,
    last_date       DATE    NOT NULL
);

CREATE TABLE IF NOT EXISTS india.nav_raw (
    scheme_code     INTEGER NOT NULL,
    nav_date        DATE    NOT NULL,
    nav             NUMERIC NOT NULL,
    PRIMARY KEY (scheme_code, nav_date)
);

-- One logical table in three physical ones: india.nav_adjusted_direct,
-- _regular and _idcw. Read a scheme from the parent when its kind is unknown.
CREATE TABLE IF NOT EXISTS india.nav_adjusted (
    scheme_code     INTEGER NOT NULL,
    nav_date        DATE    NOT NULL,
    nav             NUMERIC NOT NULL,
    kind            TEXT    NOT NULL,
    PRIMARY KEY (scheme_code, nav_date, kind)
) PARTITION BY LIST (kind);

CREATE TABLE IF NOT EXISTS india.nav_adjusted_direct
    PARTITION OF india.nav_adjusted FOR VALUES IN ('direct');
CREATE TABLE IF NOT EXISTS india.nav_adjusted_regular
    PARTITION OF india.nav_adjusted FOR VALUES IN ('regular');
CREATE TABLE IF NOT EXISTS india.nav_adjusted_idcw
    PARTITION OF india.nav_adjusted FOR VALUES IN ('idcw');

-- Every correction made: NAVs before the cutoff were multiplied by this.
CREATE TABLE IF NOT EXISTS india.nav_adjustment (
    scheme_code     INTEGER NOT NULL,
    cutoff          DATE    NOT NULL,
    multiplier      DOUBLE PRECISION NOT NULL,
    seq             SMALLINT NOT NULL,
    PRIMARY KEY (scheme_code, seq)
);

-- What has been loaded. The next run starts from the newest to_date.
CREATE TABLE IF NOT EXISTS india.nav_load (
    load_id         BIGSERIAL PRIMARY KEY,
    from_date       DATE        NOT NULL,
    to_date         DATE        NOT NULL,
    rows_received   INTEGER     NOT NULL,
    rows_changed    INTEGER     NOT NULL,
    rows_unreadable INTEGER     NOT NULL,
    loaded_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Schemes whose raw NAVs changed and whose adjusted ones do not yet reflect
-- it. Written with the raw rows, so an interrupted run loses nothing.
CREATE TABLE IF NOT EXISTS india.nav_pending (
    scheme_code     INTEGER PRIMARY KEY,
    from_date       DATE    NOT NULL
);
