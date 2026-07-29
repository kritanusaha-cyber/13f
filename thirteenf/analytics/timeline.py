"""Per-filer views across quarters rather than within one.

Everything here reads `holding_history`, which already stores one row per
filer/security/quarter. These are aggregations over that grain, not new
derivations, so nothing in this module can disagree with the holdings tab.
"""

from __future__ import annotations

import sqlite3

import pandas as pd


def portfolio_timeline(conn: sqlite3.Connection, cik: str) -> pd.DataFrame:
    """One row per quarter: size, position count, churn and concentration."""
    frame = pd.read_sql_query(
        "SELECT period, ticker, issuer, shares, value_usd, action "
        "FROM holding_history WHERE cik=? AND put_call=''",
        conn,
        params=[cik],
    )
    if frame.empty:
        return pd.DataFrame()

    rows = []
    for period, group in frame.groupby("period"):
        live = group[group["shares"] > 0]
        value = float(live["value_usd"].sum())
        top10 = float(
            live.nlargest(10, "value_usd")["value_usd"].sum()
        )
        rows.append(
            {
                "period": period,
                "reported_value": value,
                "positions": int(len(live)),
                "new_positions": int((group["action"] == "NEW").sum()),
                "exited_positions": int((group["action"] == "EXITED").sum()),
                "added": int((group["action"] == "ADDED").sum()),
                "trimmed": int((group["action"] == "TRIMMED").sum()),
                "top10_pct": (top10 / value * 100.0) if value > 0 else None,
            }
        )

    return pd.DataFrame(rows).sort_values("period").reset_index(drop=True)


def position_timeline(
    conn: sqlite3.Connection, cik: str, ticker: str
) -> pd.DataFrame:
    """One security's full life in a filer's book, quarter by quarter."""
    frame = pd.read_sql_query(
        "SELECT period, issuer, ticker, shares, value_usd, portfolio_pct, "
        "action, pct_change, quarters_held, est_avg_cost, "
        "cost_basis_confidence, est_unrealized_pct "
        "FROM holding_history WHERE cik=? AND ticker=? AND put_call='' "
        "ORDER BY period",
        conn,
        params=[cik, ticker],
    )
    return frame


def traded_tickers(conn: sqlite3.Connection, cik: str) -> pd.DataFrame:
    """Every security the filer has ever reported, with how long it was held."""
    return pd.read_sql_query(
        "SELECT ticker, MAX(issuer) AS issuer, COUNT(*) AS quarters, "
        "MAX(value_usd) AS peak_value, MAX(period) AS last_period "
        "FROM holding_history WHERE cik=? AND put_call='' "
        "AND ticker IS NOT NULL AND ticker<>'' "
        "GROUP BY ticker ORDER BY peak_value DESC",
        conn,
        params=[cik],
    )
