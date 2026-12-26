-- Copyright (c) 2025 Uddipan Bagchi. All rights reserved.
-- See LICENSE in the project root for license information.
--
-- book_schema.sql -- what was planned, and what was done.
--
-- book.txn IS THE ONLY RECORD OF WHAT HAPPENED. Holdings, purchase lots and
-- gains are worked out from it each time (src/swp_planner/book/ledger.py) and
-- stored nowhere, so they cannot disagree with it. Rows are never changed: a
-- mistake is taken back with a 'reversal' and entered again.
--
-- A TEST BOOK has a date of its own, which can be moved, and may be deleted.
-- A real one always has today's date.
--
-- Amounts are rupees, as on a statement. Every statement is idempotent.

CREATE SCHEMA IF NOT EXISTS book;

CREATE TABLE IF NOT EXISTS book.portfolio (
    portfolio_id    BIGSERIAL PRIMARY KEY,
    owner           TEXT    NOT NULL,      -- the user name in the app
    name            TEXT    NOT NULL,      -- '' for the real one
    is_test         BOOLEAN NOT NULL,
    as_of           DATE,                  -- the date in a test book
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (owner, name),
    CHECK (is_test = (as_of IS NOT NULL)),
    CHECK (is_test = (name <> ''))
);

-- What the market of a test book does, other than as planned: market.Event
ALTER TABLE book.portfolio ADD COLUMN IF NOT EXISTS
    market          JSONB  NOT NULL DEFAULT '[]';

-- Every plan that was adopted, with all it was worked out from.
CREATE TABLE IF NOT EXISTS book.plan (
    plan_id         BIGSERIAL PRIMARY KEY,
    portfolio_id    BIGINT NOT NULL REFERENCES book.portfolio ON DELETE CASCADE,
    made_on         DATE   NOT NULL,
    option_no       SMALLINT NOT NULL,
    note            TEXT   NOT NULL DEFAULT '',
    state           JSONB  NOT NULL,       -- AppState.to_dict()
    saved_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- What the plan says to do. 'reinvest': a purchase with the proceeds of sales
-- that are orders of their own.
CREATE TABLE IF NOT EXISTS book.plan_order (
    order_id        BIGSERIAL PRIMARY KEY,
    plan_id         BIGINT NOT NULL REFERENCES book.plan ON DELETE CASCADE,
    due_month       DATE   NOT NULL CHECK (extract(day FROM due_month) = 1),
    purse           TEXT   NOT NULL CHECK (purse IN ('personal', 'huf')),
    account         TEXT   NOT NULL,
    action          TEXT   NOT NULL CHECK (action IN ('buy', 'sell', 'reinvest')),
    scheme_code     INTEGER,
    fund_name       TEXT   NOT NULL,
    amount          NUMERIC(16,2) NOT NULL CHECK (amount > 0)
);
CREATE INDEX IF NOT EXISTS plan_order_by_month
    ON book.plan_order (plan_id, due_month);

-- 'emergency': a sale for cash beyond the income that was planned
ALTER TABLE book.plan_order DROP CONSTRAINT IF EXISTS plan_order_action_check;
ALTER TABLE book.plan_order ADD CONSTRAINT plan_order_action_check
    CHECK (action IN ('buy', 'sell', 'reinvest', 'emergency'));
-- The corpus the plan expects at the end of each month, {"2027-01": Rs lakh}
ALTER TABLE book.plan ADD COLUMN IF NOT EXISTS
    expected        JSONB  NOT NULL DEFAULT '{}';

-- What was decided at a yearly check: lower the income by so much, or not.
CREATE TABLE IF NOT EXISTS book.decision (
    decision_id     BIGSERIAL PRIMARY KEY,
    portfolio_id    BIGINT NOT NULL REFERENCES book.portfolio ON DELETE CASCADE,
    decided_on      DATE   NOT NULL,
    suggested       NUMERIC(5,2) NOT NULL,     -- percent
    chosen          NUMERIC(5,2) NOT NULL,     -- percent, 0: left as it was
    saved_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- What was entered for a tax year: other income, tax deducted, advance tax
-- paid. The last row of a year counts. `closed`: these are the final figures,
-- and no transaction of that year is added or reversed any more.
CREATE TABLE IF NOT EXISTS book.tax_year (
    entry_id        BIGSERIAL PRIMARY KEY,
    portfolio_id    BIGINT NOT NULL REFERENCES book.portfolio ON DELETE CASCADE,
    tax_year        SMALLINT NOT NULL,         -- in which it begins
    entered_on      DATE   NOT NULL,
    entered         JSONB  NOT NULL,           -- Rs lakh, by purse
    closed          BOOLEAN NOT NULL DEFAULT FALSE,
    saved_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Income that nobody planned for. Never changed; `reverses` takes one back.
CREATE TABLE IF NOT EXISTS book.receipt (
    receipt_id      BIGSERIAL PRIMARY KEY,
    portfolio_id    BIGINT NOT NULL REFERENCES book.portfolio ON DELETE CASCADE,
    received_on     DATE   NOT NULL,
    purse           TEXT   NOT NULL CHECK (purse IN ('personal', 'huf')),
    kind            TEXT   NOT NULL,
    amount          NUMERIC(16,2) NOT NULL CHECK (amount > 0),   -- rupees
    expenses        NUMERIC(16,2) NOT NULL DEFAULT 0,
    presumed        BOOLEAN NOT NULL DEFAULT FALSE,
    tds             NUMERIC(16,2) NOT NULL DEFAULT 0,
    invest          NUMERIC(16,2) NOT NULL DEFAULT 0,
    months          SMALLINT NOT NULL DEFAULT 1 CHECK (months > 0),
    note            TEXT   NOT NULL DEFAULT '',
    reverses        BIGINT REFERENCES book.receipt ON DELETE CASCADE,
    saved_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS book.txn (
    txn_id          BIGSERIAL PRIMARY KEY,
    portfolio_id    BIGINT NOT NULL REFERENCES book.portfolio ON DELETE CASCADE,
    kind            TEXT   NOT NULL CHECK (kind IN ('buy', 'sell', 'reversal')),
    txn_date        DATE   NOT NULL,       -- the date of the NAV
    purse           TEXT   NOT NULL CHECK (purse IN ('personal', 'huf')),
    account         TEXT   NOT NULL CHECK (account <> ''),
    scheme_code     INTEGER NOT NULL,      -- what identifies a fund: names change
    fund_name       TEXT   NOT NULL,       -- as it was then
    units           NUMERIC(20,4) NOT NULL CHECK (units > 0),
    nav             NUMERIC(16,4) NOT NULL CHECK (nav > 0),
    stamp_duty      NUMERIC(16,2) NOT NULL DEFAULT 0 CHECK (stamp_duty >= 0),
    exit_load       NUMERIC(16,2) NOT NULL DEFAULT 0 CHECK (exit_load >= 0),
    stt             NUMERIC(16,2) NOT NULL DEFAULT 0 CHECK (stt >= 0),
    order_id        BIGINT REFERENCES book.plan_order,
    reverses        BIGINT UNIQUE REFERENCES book.txn,
    note            TEXT   NOT NULL DEFAULT '',
    posted_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((kind = 'reversal') = (reverses IS NOT NULL))
);
-- Bought with the proceeds of a sale, and not with new money
ALTER TABLE book.txn ADD COLUMN IF NOT EXISTS
    reinvested      BOOLEAN NOT NULL DEFAULT FALSE;
-- Sold for an emergency: not part of the income that was planned
ALTER TABLE book.txn ADD COLUMN IF NOT EXISTS
    emergency       BOOLEAN NOT NULL DEFAULT FALSE;
-- 'change': `units`, all that the account had, became to_units of another fund,
-- or of the same one. A split, a consolidation or a merger; no money moved.
ALTER TABLE book.txn DROP CONSTRAINT IF EXISTS txn_kind_check;
ALTER TABLE book.txn ADD CONSTRAINT txn_kind_check
    CHECK (kind IN ('buy', 'sell', 'reversal', 'change'));
ALTER TABLE book.txn ADD COLUMN IF NOT EXISTS to_code INTEGER;
ALTER TABLE book.txn ADD COLUMN IF NOT EXISTS to_fund TEXT NOT NULL DEFAULT '';
ALTER TABLE book.txn ADD COLUMN IF NOT EXISTS to_units NUMERIC(20,4);
ALTER TABLE book.txn DROP CONSTRAINT IF EXISTS txn_change_check;
ALTER TABLE book.txn ADD CONSTRAINT txn_change_check CHECK (
    kind <> 'change' OR (to_code IS NOT NULL AND to_units > 0));
CREATE INDEX IF NOT EXISTS txn_by_date ON book.txn (portfolio_id, txn_date, txn_id);

-- A trigger and not REVOKE: the app connects as the owner of the tables, whom
-- REVOKE does not bind.
CREATE OR REPLACE FUNCTION book.keep() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    pid BIGINT;
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF TG_TABLE_NAME = 'portfolio' THEN
            IF OLD.is_test THEN RETURN OLD; END IF;
        ELSE
            -- Gone already when it is the test book that is being deleted
            IF TG_TABLE_NAME = 'plan_order' THEN
                SELECT portfolio_id INTO pid FROM book.plan
                 WHERE plan_id = OLD.plan_id;
            ELSE
                pid := OLD.portfolio_id;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM book.portfolio
                            WHERE portfolio_id = pid) THEN
                RETURN OLD;
            END IF;
        END IF;
    END IF;
    RAISE EXCEPTION 'book.% keeps every row: reverse a transaction instead',
        TG_TABLE_NAME;
END $$;

DO $$
DECLARE
    t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY['txn', 'plan', 'plan_order', 'decision',
                             'tax_year', 'receipt'] LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS keep_rows ON book.%I', t);
        EXECUTE format('DROP TRIGGER IF EXISTS keep_all ON book.%I', t);
        EXECUTE format('CREATE TRIGGER keep_rows BEFORE UPDATE OR DELETE ON '
                       'book.%I FOR EACH ROW EXECUTE FUNCTION book.keep()', t);
        EXECUTE format('CREATE TRIGGER keep_all BEFORE TRUNCATE ON book.%I '
                       'EXECUTE FUNCTION book.keep()', t);
    END LOOP;
END $$;
DROP TRIGGER IF EXISTS keep_rows ON book.portfolio;
CREATE TRIGGER keep_rows BEFORE DELETE ON book.portfolio
    FOR EACH ROW EXECUTE FUNCTION book.keep();
