"""Cross-fund views: side-by-side comparison, consensus screens, master portfolio."""

from __future__ import annotations

import sqlite3

import pandas as pd


def _filer_names(conn: sqlite3.Connection, ciks: list[str]) -> dict[str, str]:
    if not ciks:
        return {}
    placeholders = ",".join("?" * len(ciks))
    return {
        r["cik"]: r["name"]
        for r in conn.execute(
            f"SELECT cik, name FROM filers WHERE cik IN ({placeholders})", ciks
        )
    }


def _snapshot(
    conn: sqlite3.Connection, ciks: list[str], period: str | None, include_options: bool
) -> pd.DataFrame:
    """Each filer's holdings at its latest period on or before `period`.

    Funds file on different days and some skip quarters, so pinning every fund
    to one hard-coded date silently drops whoever hasn't filed yet.
    """
    frames = []
    for cik in ciks:
        sql = "SELECT MAX(period) AS p FROM holding_history WHERE cik=?"
        params: list = [cik]
        if period:
            sql += " AND period<=?"
            params.append(period)
        row = conn.execute(sql, params).fetchone()
        if not row or not row["p"]:
            continue
        frame = pd.read_sql_query(
            "SELECT * FROM holding_history WHERE cik=? AND period=? AND shares>0",
            conn,
            params=[cik, row["p"]],
        )
        if not include_options:
            frame = frame[frame["put_call"] == ""]
        frames.append(frame)

    if not frames:
        return pd.DataFrame()
    combined = pd.concat(frames, ignore_index=True)
    combined["name"] = combined["cik"].map(_filer_names(conn, ciks))
    return combined


def _label(frame: pd.DataFrame) -> pd.Series:
    """Display symbol: ticker when resolved, otherwise the CUSIP."""
    return frame["ticker"].fillna("").replace("", pd.NA).fillna(frame["cusip"])


def compare_funds(
    conn: sqlite3.Connection,
    ciks: list[str],
    period: str | None = None,
    include_options: bool = False,
) -> pd.DataFrame:
    """Positions side by side: one row per security, one column pair per fund."""
    snap = _snapshot(conn, ciks, period, include_options)
    if snap.empty:
        return snap

    snap["symbol"] = _label(snap)
    pivot = snap.pivot_table(
        index=["symbol", "issuer"],
        columns="name",
        values=["value_usd", "portfolio_pct", "quarters_held"],
        aggfunc="sum",
    )
    pivot.columns = [f"{fund} {metric}" for metric, fund in pivot.columns]
    pivot = pivot.reset_index()

    value_cols = [c for c in pivot.columns if c.endswith("value_usd")]
    pivot["funds_holding"] = pivot[value_cols].notna().sum(axis=1)
    pivot["combined_value_usd"] = pivot[value_cols].sum(axis=1)
    return pivot.sort_values("combined_value_usd", ascending=False).reset_index(
        drop=True
    )


def consensus_holdings(
    conn: sqlite3.Connection,
    ciks: list[str],
    period: str | None = None,
    min_funds: int = 2,
    include_options: bool = False,
) -> pd.DataFrame:
    """Securities held by at least `min_funds` of the tracked funds."""
    snap = _snapshot(conn, ciks, period, include_options)
    if snap.empty:
        return snap

    snap["symbol"] = _label(snap)
    grouped = (
        snap.groupby(["symbol", "issuer"])
        .agg(
            funds_holding=("cik", "nunique"),
            combined_value_usd=("value_usd", "sum"),
            avg_portfolio_pct=("portfolio_pct", "mean"),
            max_quarters_held=("quarters_held", "max"),
            holders=("name", lambda s: ", ".join(sorted(set(s)))),
        )
        .reset_index()
    )
    grouped["pct_of_tracked_funds"] = grouped["funds_holding"] / len(ciks) * 100.0
    return (
        grouped[grouped["funds_holding"] >= min_funds]
        .sort_values(["funds_holding", "combined_value_usd"], ascending=False)
        .reset_index(drop=True)
    )


def master_portfolio(
    conn: sqlite3.Connection,
    ciks: list[str],
    period: str | None = None,
    weighting: str = "value",
    include_options: bool = False,
) -> pd.DataFrame:
    """Weighted union of holdings across several funds.

    `value` weighting pools raw dollars, so the largest fund dominates.
    `equal` gives each fund the same total weight, which is usually what you
    want when comparing conviction rather than assets under management.
    """
    snap = _snapshot(conn, ciks, period, include_options)
    if snap.empty:
        return snap

    snap["symbol"] = _label(snap)
    if weighting == "equal":
        fund_totals = snap.groupby("cik")["value_usd"].transform("sum")
        snap["weight"] = snap["value_usd"] / fund_totals / len(ciks) * 100.0
    elif weighting == "value":
        snap["weight"] = snap["value_usd"] / snap["value_usd"].sum() * 100.0
    else:
        raise ValueError("weighting must be 'value' or 'equal'")

    out = (
        snap.groupby(["symbol", "issuer"])
        .agg(
            weight_pct=("weight", "sum"),
            combined_value_usd=("value_usd", "sum"),
            funds_holding=("cik", "nunique"),
            holders=("name", lambda s: ", ".join(sorted(set(s)))),
            avg_quarters_held=("quarters_held", "mean"),
        )
        .reset_index()
        .sort_values("weight_pct", ascending=False)
        .reset_index(drop=True)
    )
    out["cumulative_weight_pct"] = out["weight_pct"].cumsum()
    return out
