"""SQLite storage layer and schema."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .config import DB_PATH

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS filers (
    cik           TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    first_seen    TEXT,
    last_refreshed TEXT
);

CREATE TABLE IF NOT EXISTS filer_aliases (
    cik   TEXT NOT NULL REFERENCES filers(cik) ON DELETE CASCADE,
    alias TEXT NOT NULL,
    PRIMARY KEY (cik, alias)
);

CREATE TABLE IF NOT EXISTS filings (
    id            INTEGER PRIMARY KEY,
    cik           TEXT NOT NULL REFERENCES filers(cik) ON DELETE CASCADE,
    accession     TEXT NOT NULL UNIQUE,
    form          TEXT NOT NULL,
    period        TEXT NOT NULL,          -- period of report, YYYY-MM-DD
    filed_date    TEXT NOT NULL,
    is_amendment  INTEGER NOT NULL DEFAULT 0,
    amendment_type TEXT,                  -- RESTATEMENT | NEW HOLDINGS | NULL
    value_units   TEXT NOT NULL,          -- 'dollars' | 'thousands'
    superseded    INTEGER NOT NULL DEFAULT 0,
    info_table_url TEXT
);
CREATE INDEX IF NOT EXISTS idx_filings_cik_period ON filings(cik, period);

CREATE TABLE IF NOT EXISTS holdings (
    id           INTEGER PRIMARY KEY,
    filing_id    INTEGER NOT NULL REFERENCES filings(id) ON DELETE CASCADE,
    cusip        TEXT NOT NULL,
    issuer       TEXT,
    title_class  TEXT,
    value_usd    REAL NOT NULL,           -- normalised to whole dollars
    shares       REAL NOT NULL,
    share_type   TEXT,                    -- SH | PRN
    put_call     TEXT,                    -- PUT | CALL | NULL
    discretion   TEXT,
    other_mgr    TEXT,
    vote_sole    REAL,
    vote_shared  REAL,
    vote_none    REAL
);
CREATE INDEX IF NOT EXISTS idx_holdings_filing ON holdings(filing_id);
CREATE INDEX IF NOT EXISTS idx_holdings_cusip ON holdings(cusip);

-- CUSIP -> ticker resolution cache (OpenFIGI). resolved=0 means "looked up and
-- found nothing", which we still cache so we don't re-query every run.
CREATE TABLE IF NOT EXISTS cusip_map (
    cusip      TEXT PRIMARY KEY,
    ticker     TEXT,
    figi       TEXT,
    name       TEXT,
    sec_type   TEXT,
    exch_code  TEXT,
    resolved   INTEGER NOT NULL DEFAULT 0,
    checked_at TEXT
);

-- Per-ticker, per-quarter price statistics used for cost-basis estimation.
CREATE TABLE IF NOT EXISTS quarter_prices (
    ticker      TEXT NOT NULL,
    period      TEXT NOT NULL,
    vwap        REAL,
    avg_close   REAL,
    low         REAL,
    high        REAL,
    period_end_close REAL,
    split_factor REAL NOT NULL DEFAULT 1.0,   -- cumulative splits inside quarter
    bars        INTEGER,
    fetched_at  TEXT,
    PRIMARY KEY (ticker, period)
);

-- Closes on specific calendar dates (13F filing dates), used to build return
-- series. `date` is the date asked for; `close_date` is the trading day the
-- price actually came from, so callers can detect a stale or out-of-range hit.
CREATE TABLE IF NOT EXISTS date_prices (
    ticker     TEXT NOT NULL,
    date       TEXT NOT NULL,
    close      REAL,
    adj_close  REAL,
    close_date TEXT,
    fetched_at TEXT,
    PRIMARY KEY (ticker, date)
);

-- Split events, stored separately from price stats because they retroactively
-- change the meaning of every earlier share count.
CREATE TABLE IF NOT EXISTS splits (
    ticker     TEXT NOT NULL,
    split_date TEXT NOT NULL,
    ratio      REAL NOT NULL,
    PRIMARY KEY (ticker, split_date)
);

CREATE TABLE IF NOT EXISTS splits_checked (
    ticker     TEXT PRIMARY KEY,
    checked_at TEXT
);

CREATE TABLE IF NOT EXISTS price_fetch_failures (
    ticker     TEXT PRIMARY KEY,
    reason     TEXT,
    checked_at TEXT
);

-- Derived, fully recomputable. Never treat as source of truth.
CREATE TABLE IF NOT EXISTS holding_history (
    cik            TEXT NOT NULL,
    cusip          TEXT NOT NULL,
    put_call       TEXT NOT NULL DEFAULT '',   -- '' for common stock
    period         TEXT NOT NULL,
    issuer         TEXT,
    ticker         TEXT,
    shares         REAL NOT NULL,
    prev_shares    REAL,
    value_usd      REAL NOT NULL,
    portfolio_pct  REAL,
    action         TEXT,        -- NEW|ADDED|TRIMMED|EXITED|UNCHANGED
    share_delta    REAL,
    pct_change     REAL,
    quarters_held  INTEGER,
    first_period   TEXT,
    split_factor   REAL DEFAULT 1.0,
    split_adjusted INTEGER NOT NULL DEFAULT 0,
    est_avg_cost   REAL,
    est_cost_low   REAL,
    est_cost_high  REAL,
    cost_basis_confidence TEXT,   -- HIGH|MEDIUM|PRE_HISTORY|NONE
    trade_price    REAL,
    price_source   TEXT,          -- VWAP|AVG_CLOSE|NONE
    est_unrealized_pct REAL,
    implied_notional REAL,        -- derivatives only
    notional_ratio REAL,          -- reported value / implied notional
    value_convention TEXT,        -- LIKELY_NOTIONAL|LIKELY_FAIR_VALUE|AMBIGUOUS|UNKNOWN
    PRIMARY KEY (cik, cusip, put_call, period)
);
CREATE INDEX IF NOT EXISTS idx_hh_cik_period ON holding_history(cik, period);
CREATE INDEX IF NOT EXISTS idx_hh_ticker ON holding_history(ticker);
"""


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(path) if path else DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn
