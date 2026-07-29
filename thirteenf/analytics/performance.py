"""Return series derived from the filed long book.

A 13F shows only long, US-listed positions, once a quarter, and not until ~45
days after the quarter has closed. Pricing the book from its period end would
credit the reader with six weeks of moves nobody could have acted on, so every
window here opens on the date the filing actually became public and closes when
the next one did. The result is what a reader replicating the disclosures could
have earned, which is a lower and more honest number than the manager's own.

What this is not: the fund's return. Shorts, cash, bonds, non-US listings and
anything held through a derivative are invisible to 13F, and the book is assumed
static between filings.
"""

from __future__ import annotations

import datetime as dt
import sqlite3

import pandas as pd

from ..prices import PriceStore

BENCHMARK = "SPY"

# A dated close is looked up as "last trading day at or before the date asked
# for". A gap wider than this means the series ended (delisting, ticker change)
# rather than a weekend, so the price is not usable as a window boundary.
STALE_DAYS = 7

# How long a filed book stays credible: one quarter, plus the 45 days a filer
# has to disclose it. Managers drop in and out of 13F territory all the time
# (Scion stops filing for two years after 2016), and carrying the last known
# positions across that gap invents a holding period nobody disclosed. Past
# this, the book is treated as closed and the money as uninvested.
MAX_WINDOW_DAYS = 135


def _filing_dates(conn: sqlite3.Connection, cik: str) -> pd.DataFrame:
    """Earliest public filing date per period.

    Deliberately spans amendments: if a book was restated later, the original
    filing is still the moment those positions first reached the public, and
    that is what the return clock should key off.
    """
    return pd.read_sql_query(
        "SELECT period, MIN(filed_date) AS filed_date FROM filings "
        "WHERE cik=? GROUP BY period ORDER BY period",
        conn,
        params=[cik],
    )


def _fresh(close_date: str | None, asked: str) -> bool:
    if not close_date:
        return False
    gap = (dt.date.fromisoformat(asked) - dt.date.fromisoformat(close_date)).days
    return 0 <= gap <= STALE_DAYS


def _window_return(
    weights: pd.Series,
    prices: dict[tuple[str, str], tuple[float, str]],
    start: str,
    end: str,
) -> tuple[float | None, float, int]:
    """Value-weighted return over one window, renormalised to what was priced.

    Returns (return, coverage as a fraction of book value, positions priced).
    """
    priced: dict[str, float] = {}
    for ticker, value in weights.items():
        begin = prices.get((ticker, start))
        finish = prices.get((ticker, end))
        if not begin or not finish:
            continue
        if not _fresh(begin[1], start) or not _fresh(finish[1], end):
            continue
        if begin[0] <= 0:
            continue
        priced[ticker] = finish[0] / begin[0] - 1.0

    total = float(weights.sum())
    covered = float(weights[weights.index.isin(priced)].sum())
    if total <= 0 or covered <= 0:
        return None, 0.0, 0

    ret = sum(
        (float(weights[t]) / covered) * r for t, r in priced.items()
    )
    return ret, covered / total, len(priced)


def long_book_returns(
    conn: sqlite3.Connection,
    cik: str,
    benchmark: str | None = BENCHMARK,
    as_of: str | None = None,
) -> pd.DataFrame:
    """Quarterly return series for a filer's disclosed long book.

    One row per holding period. The final row is usually still open: it runs
    from the latest filing to `as_of` (today by default) and is flagged partial.
    A row flagged `lapsed` was cut short at MAX_WINDOW_DAYS because the filer
    went quiet, so the series is deliberately discontinuous there.
    """
    today = as_of or dt.date.today().isoformat()

    filings = _filing_dates(conn, cik)
    if filings.empty:
        return pd.DataFrame()

    history = pd.read_sql_query(
        "SELECT period, ticker, value_usd FROM holding_history "
        "WHERE cik=? AND put_call='' AND shares>0 "
        "AND ticker IS NOT NULL AND ticker<>'' AND value_usd>0",
        conn,
        params=[cik],
    )
    if history.empty:
        return pd.DataFrame()

    dates = list(filings["filed_date"])
    periods = list(filings["period"])

    windows: list[tuple[str, str, str, bool, bool]] = []
    for i, period in enumerate(periods):
        start = dates[i]
        natural = dates[i + 1] if i + 1 < len(dates) else today
        cap = (
            dt.date.fromisoformat(start) + dt.timedelta(days=MAX_WINDOW_DAYS)
        ).isoformat()
        end = min(natural, cap, today)
        lapsed = end < natural
        partial = i + 1 >= len(dates) and not lapsed
        if end > start:
            windows.append((period, start, end, partial, lapsed))
    if not windows:
        return pd.DataFrame()

    weights_by_period = {
        period: group.groupby("ticker")["value_usd"].sum()
        for period, group in history.groupby("period")
    }

    wanted: dict[str, set[str]] = {}
    for period, start, end, _, _ in windows:
        for ticker in weights_by_period.get(period, pd.Series(dtype=float)).index:
            wanted.setdefault(ticker, set()).update({start, end})
    if benchmark:
        bounds = {d for _, s, e, _, _ in windows for d in (s, e)}
        wanted.setdefault(benchmark, set()).update(bounds)

    store = PriceStore(conn)
    store.ensure_dates(wanted)
    prices = store.load_date_prices(set(wanted))

    rows = []
    for period, start, end, partial, lapsed in windows:
        weights = weights_by_period.get(period)
        if weights is None or weights.empty:
            continue
        ret, coverage, priced = _window_return(weights, prices, start, end)

        bench = None
        if benchmark:
            bench, _, _ = _window_return(
                pd.Series({benchmark: 1.0}), prices, start, end
            )

        rows.append(
            {
                "period": period,
                "window_start": start,
                "window_end": end,
                "days": (
                    dt.date.fromisoformat(end) - dt.date.fromisoformat(start)
                ).days,
                "positions": int(len(weights)),
                "positions_priced": priced,
                "coverage_pct": coverage * 100.0,
                "fund_return": None if ret is None else ret * 100.0,
                "benchmark_return": None if bench is None else bench * 100.0,
                "excess_return": (
                    None if ret is None or bench is None else (ret - bench) * 100.0
                ),
                "partial": partial,
                "lapsed": lapsed,
            }
        )

    frame = pd.DataFrame(rows)
    if frame.empty:
        return frame

    frame["cum_fund"] = (
        (1 + frame["fund_return"].fillna(0) / 100.0).cumprod() - 1
    ) * 100.0
    frame["cum_benchmark"] = (
        (1 + frame["benchmark_return"].fillna(0) / 100.0).cumprod() - 1
    ) * 100.0
    return frame


def performance_summary(frame: pd.DataFrame) -> dict:
    """Headline figures for a return series produced by long_book_returns."""
    if frame.empty:
        return {}

    scored = frame[frame["fund_return"].notna()]
    days = (
        dt.date.fromisoformat(frame["window_end"].iloc[-1])
        - dt.date.fromisoformat(frame["window_start"].iloc[0])
    ).days

    total = frame["cum_fund"].iloc[-1]
    bench_total = frame["cum_benchmark"].iloc[-1]
    growth = 1 + total / 100.0
    annualised = (
        (growth ** (365.25 / days) - 1) * 100.0 if days > 0 and growth > 0 else None
    )

    beat = scored[scored["excess_return"] > 0]
    return {
        "quarters": int(len(scored)),
        "total_return": total,
        "benchmark_total": bench_total,
        "annualised": annualised,
        "best": scored["fund_return"].max() if not scored.empty else None,
        "worst": scored["fund_return"].min() if not scored.empty else None,
        "hit_rate": (
            len(beat) / len(scored) * 100.0 if len(scored) else None
        ),
        "avg_coverage": frame["coverage_pct"].mean(),
        "first_window": frame["window_start"].iloc[0],
        "last_window": frame["window_end"].iloc[-1],
    }
