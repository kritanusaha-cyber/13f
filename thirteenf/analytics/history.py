"""Derive per-position history: streaks, position changes, estimated cost basis.

Everything in this module is a computed estimate layered on top of the filed
data. The filings themselves contain only shares and a dollar value per line.
"""

from __future__ import annotations

import logging
import sqlite3

import pandas as pd

from ..prices import PriceStore, cumulative_split_factor, split_between
from ..tickers import resolve_cusips
from .derivatives import classify_value_convention

log = logging.getLogger(__name__)

# 13F share counts are exact integers; only split maths introduces residue.
SHARE_TOLERANCE = 1e-4

NEW, ADDED, TRIMMED, EXITED, UNCHANGED = (
    "NEW",
    "ADDED",
    "TRIMMED",
    "EXITED",
    "UNCHANGED",
)

HIGH, MEDIUM, NONE = "HIGH", "MEDIUM", "NONE"
# The position predates the earliest filing on hand, so no cost is observable.
PRE_HISTORY = "PRE_HISTORY"

CONFIDENCE_NOTES = {
    HIGH: "Position build observed in full; every quarter priced at VWAP.",
    MEDIUM: "Position build observed, but some quarters fell back to average close.",
    PRE_HISTORY: (
        "Position already existed in the earliest filing available, so the "
        "actual cost is unobservable. The figure reflects only trades made "
        "inside the observed window."
    ),
    NONE: "No cost basis estimated (option, principal amount, or no prices).",
}


def _aggregate_positions(conn: sqlite3.Connection, cik: str) -> pd.DataFrame:
    """One row per (period, cusip, put/call).

    Filers routinely split a single position across many rows, one per
    sub-manager - Berkshire reports the same CUSIP three times. Summing first is
    required or every delta is computed against a fragment of the position.
    Superseded filings are excluded so restatements don't double-count.
    """
    rows = conn.execute(
        """
        SELECT f.period, h.cusip, COALESCE(h.put_call,'') AS put_call,
               h.issuer, h.share_type,
               SUM(h.shares) AS shares, SUM(h.value_usd) AS value_usd
        FROM holdings h
        JOIN filings f ON f.id = h.filing_id
        WHERE f.cik = ? AND f.superseded = 0
        GROUP BY f.period, h.cusip, COALESCE(h.put_call,''), h.share_type
        ORDER BY f.period
        """,
        (cik,),
    ).fetchall()
    return pd.DataFrame([dict(r) for r in rows])


def build_history(
    conn: sqlite3.Connection,
    cik: str,
    refresh_prices: bool = False,
    with_prices: bool = True,
) -> pd.DataFrame:
    """Recompute holding_history for a filer from stored filings."""
    positions = _aggregate_positions(conn, cik)
    if positions.empty:
        log.warning("no holdings stored for %s", cik)
        return pd.DataFrame()

    periods = sorted(positions["period"].unique())
    tickers = resolve_cusips(conn, positions["cusip"].unique().tolist())
    # Unresolved CUSIPs must stay None, not NaN: NaN is truthy, so it sails
    # through every `if ticker` guard and reaches the price fetcher. object
    # dtype is required because pandas' str dtype coerces None back to NaN.
    positions["ticker"] = pd.Series(
        [
            t if isinstance(t, str) and t.strip() else None
            for t in positions["cusip"].map(tickers)
        ],
        index=positions.index,
        dtype=object,
    )

    store = PriceStore(conn)
    if with_prices:
        wanted: dict[str, set[str]] = {}
        for ticker, period in zip(positions["ticker"], positions["period"]):
            if ticker:
                wanted.setdefault(ticker, set()).add(period)
        store.ensure(wanted, refresh=refresh_prices)

    splits = store.load_splits({t for t in positions["ticker"] if t})
    price_cache: dict[tuple[str, str], dict | None] = {}

    def stats_for(ticker: str | None, period: str):
        if not ticker or not with_prices:
            return None
        key = (ticker, period)
        if key not in price_cache:
            price_cache[key] = store.quarter_stats(ticker, period)
        return price_cache[key]

    totals = positions.groupby("period")["value_usd"].sum().to_dict()

    keyed: dict[tuple[str, str], dict[str, dict]] = {}
    for row in positions.to_dict("records"):
        keyed.setdefault((row["cusip"], row["put_call"]), {})[row["period"]] = row

    records = []
    for (cusip, put_call), by_period in keyed.items():
        records.extend(
            _walk_position(
                cik, cusip, put_call, by_period, periods, splits, stats_for, totals
            )
        )

    history = pd.DataFrame(records)
    if not history.empty:
        _persist(conn, cik, history)
    return history


def _walk_position(
    cik, cusip, put_call, by_period, periods, splits, stats_for, totals
) -> list[dict]:
    """Walk one CUSIP through every quarter the filer reported."""
    ticker = next(
        (r.get("ticker") for r in by_period.values() if r.get("ticker")), None
    )
    ticker_splits = splits.get(ticker) if ticker else None
    is_option = bool(put_call)
    # A principal amount is a dollar figure, not a share count, so share-based
    # cost basis is meaningless for it.
    is_principal = any(r.get("share_type") == "PRN" for r in by_period.values())

    out: list[dict] = []
    streak = 0
    first_period = None
    prev_shares_adj = 0.0
    prev_period = None
    run_shares = 0.0
    run_cost = run_low = run_high = None
    price_quality: list[str] = []
    started_mid_history = False

    for period in periods:
        row = by_period.get(period)
        if row is None:
            if prev_shares_adj > 0:
                out.append(
                    _exit_record(cik, cusip, put_call, period, ticker, prev_shares_adj)
                )
            streak = 0
            prev_shares_adj = 0.0
            prev_period = period
            run_shares = 0.0
            run_cost = run_low = run_high = None
            first_period = None
            continue

        shares_reported = float(row["shares"])
        # yfinance quotes split-adjusted prices, so shares are converted into
        # today's terms before anything is compared or priced.
        factor = cumulative_split_factor(ticker_splits, period)
        shares_adj = shares_reported * factor
        split_in_quarter = (
            split_between(ticker_splits, prev_period, period) if prev_period else 1.0
        )

        delta = shares_adj - prev_shares_adj
        tol = max(SHARE_TOLERANCE, abs(prev_shares_adj) * 1e-6)
        if prev_shares_adj <= 0:
            action = NEW
            if period != periods[0]:
                started_mid_history = True
        elif delta > tol:
            action = ADDED
        elif delta < -tol:
            action = TRIMMED
        else:
            action = UNCHANGED

        if action == NEW:
            streak = 1
            first_period = period
            # Only a position we watched being opened has an observable cost.
            # Re-entry after a full exit counts: we saw that episode start.
            started_mid_history = period != periods[0]
            price_quality = []
        else:
            streak += 1

        stats = stats_for(ticker, period)
        trade_price, price_source = _trade_price(stats)
        if trade_price:
            price_quality.append(price_source)

        # Cost basis is only meaningful for outright share positions. An option
        # row's value may be notional or fair value, and a principal amount is
        # dollars rather than shares, so a per-share cost would be nonsense.
        priceable = not is_principal and not is_option
        if priceable and trade_price:
            run_shares, run_cost, run_low, run_high = _blend_cost(
                run_shares,
                run_cost,
                run_low,
                run_high,
                delta if action != NEW else shares_adj,
                trade_price,
                stats,
            )
        elif priceable:
            run_shares = shares_adj

        confidence = _confidence(
            run_cost, price_quality, started_mid_history, not priceable
        )
        end_close = stats.get("period_end_close") if stats else None

        deriv = None
        if is_option:
            deriv = classify_value_convention(
                shares_adj, float(row["value_usd"]), end_close
            )

        unrealized = (
            (end_close / run_cost - 1.0)
            if (end_close and run_cost and run_cost > 0 and not is_option)
            else None
        )

        out.append(
            {
                "cik": cik,
                "cusip": cusip,
                "put_call": put_call,
                "period": period,
                "issuer": row.get("issuer"),
                "ticker": ticker,
                "shares": shares_reported,
                "prev_shares": prev_shares_adj or None,
                "value_usd": float(row["value_usd"]),
                "portfolio_pct": (
                    float(row["value_usd"]) / totals[period] * 100.0
                    if totals.get(period)
                    else None
                ),
                "action": action,
                "share_delta": delta if action != NEW else shares_adj,
                "pct_change": (
                    delta / prev_shares_adj * 100.0 if prev_shares_adj > 0 else None
                ),
                "quarters_held": streak,
                "first_period": first_period,
                "split_factor": factor,
                "split_adjusted": int(abs(split_in_quarter - 1.0) > 1e-9),
                "est_avg_cost": run_cost if priceable else None,
                "est_cost_low": run_low if priceable else None,
                "est_cost_high": run_high if priceable else None,
                "cost_basis_confidence": confidence,
                "trade_price": trade_price,
                "price_source": price_source,
                "est_unrealized_pct": unrealized * 100.0 if unrealized else None,
                "implied_notional": deriv.implied_notional if deriv else None,
                "notional_ratio": deriv.ratio if deriv else None,
                "value_convention": deriv.convention if deriv else None,
            }
        )

        prev_shares_adj = shares_adj
        prev_period = period

    return out


def _exit_record(cik, cusip, put_call, period, ticker, prev_shares) -> dict:
    return {
        "cik": cik,
        "cusip": cusip,
        "put_call": put_call,
        "period": period,
        "issuer": None,
        "ticker": ticker,
        "shares": 0.0,
        "prev_shares": prev_shares,
        "value_usd": 0.0,
        "portfolio_pct": 0.0,
        "action": EXITED,
        "share_delta": -prev_shares,
        "pct_change": -100.0,
        "quarters_held": 0,
        "first_period": None,
        "split_factor": 1.0,
        "split_adjusted": 0,
        "est_avg_cost": None,
        "est_cost_low": None,
        "est_cost_high": None,
        "cost_basis_confidence": NONE,
        "trade_price": None,
        "price_source": None,
        "est_unrealized_pct": None,
        "implied_notional": None,
        "notional_ratio": None,
        "value_convention": None,
    }


def _trade_price(stats: dict | None) -> tuple[float | None, str | None]:
    if not stats:
        return None, None
    if stats.get("vwap"):
        return float(stats["vwap"]), "VWAP"
    if stats.get("avg_close"):
        return float(stats["avg_close"]), "AVG_CLOSE"
    return None, None


def _blend_cost(shares, cost, low, high, delta, price, stats):
    """Roll the running average cost forward by one quarter's implied trade.

    Sells reduce the share count at the existing average and never change it.
    13F gives no lot-level detail, so attributing a sell to specific lots would
    be invention.
    """
    if cost is None:
        shares, cost = 0.0, 0.0
        low = high = 0.0

    if delta > 0:
        band_low = float(stats.get("low") or price) if stats else price
        band_high = float(stats.get("high") or price) if stats else price
        total = shares + delta
        if total > 0:
            cost = (shares * cost + delta * price) / total
            low = (shares * (low or 0.0) + delta * band_low) / total
            high = (shares * (high or 0.0) + delta * band_high) / total
        shares = total
    elif delta < 0:
        shares = max(0.0, shares + delta)
        if shares <= 0:
            return 0.0, None, None, None

    return shares, cost, low, high


def _confidence(cost, quality, started_mid_history, not_priceable) -> str:
    if not_priceable or cost is None:
        return NONE
    if not started_mid_history:
        # The position was already on the books in the earliest filing held, so
        # what was actually paid to build it is unobservable. Berkshire's Coca-
        # Cola stake dates to 1988; any figure derived from a 2013-onward window
        # describes the window, not the cost. This is a distinct failure from
        # merely imprecise pricing and must not be presented as a weak estimate.
        return PRE_HISTORY
    if quality and all(q == "VWAP" for q in quality):
        return HIGH
    return MEDIUM


def _persist(conn: sqlite3.Connection, cik: str, history: pd.DataFrame) -> None:
    cols = [
        "cik", "cusip", "put_call", "period", "issuer", "ticker", "shares",
        "prev_shares", "value_usd", "portfolio_pct", "action", "share_delta",
        "pct_change", "quarters_held", "first_period", "split_factor",
        "split_adjusted", "est_avg_cost", "est_cost_low", "est_cost_high",
        "cost_basis_confidence", "trade_price", "price_source",
        "est_unrealized_pct", "implied_notional", "notional_ratio",
        "value_convention",
    ]
    conn.execute("DELETE FROM holding_history WHERE cik=?", (cik,))
    conn.executemany(
        f"INSERT OR REPLACE INTO holding_history ({','.join(cols)}) "
        f"VALUES ({','.join('?' * len(cols))})",
        [
            tuple(None if pd.isna(v) else v for v in rec)
            for rec in history[cols].itertuples(index=False, name=None)
        ],
    )
    conn.commit()


def load_history(
    conn: sqlite3.Connection, cik: str, period: str | None = None
) -> pd.DataFrame:
    sql = "SELECT * FROM holding_history WHERE cik=?"
    params: list = [cik]
    if period:
        sql += " AND period=?"
        params.append(period)
    return pd.read_sql_query(sql, conn, params=params)


def latest_period(conn: sqlite3.Connection, cik: str) -> str | None:
    row = conn.execute(
        "SELECT MAX(period) AS p FROM filings WHERE cik=? AND superseded=0", (cik,)
    ).fetchone()
    return row["p"] if row else None
