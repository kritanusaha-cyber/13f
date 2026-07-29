"""Price and corporate-action layer.

yfinance returns prices that are already back-adjusted for splits, i.e. quoted
in *current* share terms. 13F share counts are quoted in the share terms that
existed at the filing date. Mixing the two makes a 10-for-1 split look like a
900% position increase, so every share count is normalised forward into current
terms before any delta is computed.
"""

from __future__ import annotations

import datetime as dt
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import yfinance as yf

log = logging.getLogger(__name__)


def quarter_bounds(period: str) -> tuple[str, str]:
    """Calendar-quarter start and end containing the period-of-report date."""
    end = dt.date.fromisoformat(period)
    q_start_month = 3 * ((end.month - 1) // 3) + 1
    return dt.date(end.year, q_start_month, 1).isoformat(), end.isoformat()


class PriceStore:
    def __init__(self, conn: sqlite3.Connection, max_workers: int = 4):
        self.conn = conn
        self.max_workers = max_workers

    # ------------------------------------------------------------- loading

    def ensure(
        self, ticker_periods: dict[str, set[str]], refresh: bool = False
    ) -> None:
        """Populate price stats and split history for the given ticker/quarters."""
        pending: dict[str, set[str]] = {}
        for ticker, periods in ticker_periods.items():
            if not ticker:
                continue
            missing = periods if refresh else self._missing(ticker, periods)
            if missing:
                pending[ticker] = missing

        if not pending:
            return

        failed = {
            r["ticker"]
            for r in self.conn.execute("SELECT ticker FROM price_fetch_failures")
        }
        if not refresh:
            pending = {t: p for t, p in pending.items() if t not in failed}
        if not pending:
            return

        log.info("fetching price history for %d tickers", len(pending))
        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            results = list(
                pool.map(lambda kv: self._fetch(*kv), sorted(pending.items()))
            )

        now = dt.datetime.now(dt.timezone.utc).isoformat()
        for ticker, stats, splits, error in results:
            if error:
                self.conn.execute(
                    "INSERT OR REPLACE INTO price_fetch_failures VALUES (?,?,?)",
                    (ticker, error, now),
                )
                continue
            if stats:
                self.conn.executemany(
                    "INSERT OR REPLACE INTO quarter_prices "
                    "(ticker,period,vwap,avg_close,low,high,period_end_close,"
                    "split_factor,bars,fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    stats,
                )
            self.conn.executemany(
                "INSERT OR REPLACE INTO splits VALUES (?,?,?)", splits
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO splits_checked VALUES (?,?)", (ticker, now)
            )
            self.conn.execute(
                "DELETE FROM price_fetch_failures WHERE ticker=?", (ticker,)
            )
        self.conn.commit()

    def ensure_dates(
        self, ticker_dates: dict[str, set[str]], refresh: bool = False
    ) -> None:
        """Populate closes on specific calendar dates for the given tickers."""
        pending: dict[str, set[str]] = {}
        for ticker, dates in ticker_dates.items():
            if not ticker or not dates:
                continue
            missing = dates if refresh else self._missing_dates(ticker, dates)
            if missing:
                pending[ticker] = missing

        if not pending:
            return

        failed = {
            r["ticker"]
            for r in self.conn.execute("SELECT ticker FROM price_fetch_failures")
        }
        if not refresh:
            pending = {t: d for t, d in pending.items() if t not in failed}
        if not pending:
            return

        log.info("fetching dated closes for %d tickers", len(pending))
        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            results = list(
                pool.map(lambda kv: self._fetch_dates(*kv), sorted(pending.items()))
            )

        now = dt.datetime.now(dt.timezone.utc).isoformat()
        for ticker, rows, error in results:
            if error:
                self.conn.execute(
                    "INSERT OR REPLACE INTO price_fetch_failures VALUES (?,?,?)",
                    (ticker, error, now),
                )
                continue
            if rows:
                self.conn.executemany(
                    "INSERT OR REPLACE INTO date_prices "
                    "(ticker,date,close,adj_close,close_date,fetched_at) "
                    "VALUES (?,?,?,?,?,?)",
                    rows,
                )
        self.conn.commit()

    def _missing_dates(self, ticker: str, dates: set[str]) -> set[str]:
        have = {
            r["date"]
            for r in self.conn.execute(
                "SELECT date FROM date_prices WHERE ticker=?", (ticker,)
            )
        }
        return set(dates) - have

    def _fetch_dates(self, ticker: str, dates: set[str]):
        try:
            hist = yf.Ticker(ticker).history(
                period="max", auto_adjust=False, actions=False, raise_errors=False
            )
        except Exception as exc:
            return ticker, [], f"{type(exc).__name__}: {exc}"[:200]

        if hist is None or hist.empty:
            return ticker, [], "no price history"

        hist = hist.copy()
        hist.index = pd.to_datetime(hist.index, utc=True).tz_convert(None).normalize()
        now = dt.datetime.now(dt.timezone.utc).isoformat()

        rows = []
        for date in sorted(dates):
            prior = hist.loc[hist.index <= pd.Timestamp(date)]
            if prior.empty:
                continue
            close = float(prior["Close"].iloc[-1])
            adj = (
                float(prior["Adj Close"].iloc[-1])
                if "Adj Close" in prior
                else close
            )
            rows.append(
                (ticker, date, close, adj, prior.index[-1].date().isoformat(), now)
            )
        return ticker, rows, None

    def _missing(self, ticker: str, periods: set[str]) -> set[str]:
        have = {
            r["period"]
            for r in self.conn.execute(
                "SELECT period FROM quarter_prices WHERE ticker=?", (ticker,)
            )
        }
        return set(periods) - have

    def _fetch(self, ticker: str, periods: set[str]):
        """Download full history once and derive every requested quarter from it."""
        try:
            hist = yf.Ticker(ticker).history(
                period="max", auto_adjust=False, actions=True, raise_errors=False
            )
        except Exception as exc:
            return ticker, [], [], f"{type(exc).__name__}: {exc}"[:200]

        if hist is None or hist.empty:
            return ticker, [], [], "no price history"

        hist = hist.copy()
        hist.index = pd.to_datetime(hist.index, utc=True).tz_convert(None).normalize()

        splits = []
        if "Stock Splits" in hist:
            events = hist["Stock Splits"]
            for date, ratio in events[events != 0].items():
                splits.append((ticker, date.date().isoformat(), float(ratio)))

        now = dt.datetime.now(dt.timezone.utc).isoformat()
        stats = []
        for period in sorted(periods):
            row = self._quarter_stats(hist, period)
            if row:
                stats.append((ticker, period, *row, now))
        return ticker, stats, splits, None

    @staticmethod
    def _quarter_stats(hist: pd.DataFrame, period: str):
        start, end = quarter_bounds(period)
        window = hist.loc[
            (hist.index >= pd.Timestamp(start)) & (hist.index <= pd.Timestamp(end))
        ]
        if window.empty:
            return None

        high_low_close = (window["High"] + window["Low"] + window["Close"]) / 3.0
        volume = window["Volume"].fillna(0)
        total_volume = float(volume.sum())
        vwap = (
            float((high_low_close * volume).sum() / total_volume)
            if total_volume > 0
            else None
        )

        # Last close at or before period end; the quarter can end on a weekend.
        prior = hist.loc[hist.index <= pd.Timestamp(end)]
        period_end_close = float(prior["Close"].iloc[-1]) if not prior.empty else None

        split_factor = 1.0
        if "Stock Splits" in window:
            for ratio in window["Stock Splits"]:
                if ratio and ratio != 0:
                    split_factor *= float(ratio)

        return (
            vwap,
            float(window["Close"].mean()),
            float(window["Low"].min()),
            float(window["High"].max()),
            period_end_close,
            split_factor,
            int(len(window)),
        )

    # ------------------------------------------------------------ querying

    def quarter_stats(self, ticker: str | None, period: str) -> dict | None:
        if not ticker:
            return None
        row = self.conn.execute(
            "SELECT * FROM quarter_prices WHERE ticker=? AND period=?",
            (ticker, period),
        ).fetchone()
        return dict(row) if row else None

    def load_date_prices(
        self, tickers: set[str]
    ) -> dict[tuple[str, str], tuple[float, str]]:
        """Map (ticker, requested date) -> (adjusted close, actual trading day)."""
        out: dict[tuple[str, str], tuple[float, str]] = {}
        for row in self.conn.execute(
            "SELECT ticker, date, adj_close, close_date FROM date_prices"
        ):
            if row["ticker"] in tickers and row["adj_close"] is not None:
                out[(row["ticker"], row["date"])] = (
                    row["adj_close"],
                    row["close_date"],
                )
        return out

    def load_splits(self, tickers: set[str]) -> dict[str, list[tuple[str, float]]]:
        out: dict[str, list[tuple[str, float]]] = {}
        for row in self.conn.execute(
            "SELECT ticker, split_date, ratio FROM splits ORDER BY split_date"
        ):
            if row["ticker"] in tickers:
                out.setdefault(row["ticker"], []).append(
                    (row["split_date"], row["ratio"])
                )
        return out


def cumulative_split_factor(
    splits: list[tuple[str, float]] | None, after_date: str
) -> float:
    """Product of split ratios occurring strictly after `after_date`.

    Multiplying a historical share count by this converts it into today's share
    terms, matching the split-adjusted prices yfinance returns.
    """
    if not splits:
        return 1.0
    factor = 1.0
    for date, ratio in splits:
        if date > after_date and ratio:
            factor *= ratio
    return factor


def split_between(
    splits: list[tuple[str, float]] | None, start: str, end: str
) -> float:
    """Product of split ratios in (start, end]."""
    if not splits:
        return 1.0
    factor = 1.0
    for date, ratio in splits:
        if start < date <= end and ratio:
            factor *= ratio
    return factor
