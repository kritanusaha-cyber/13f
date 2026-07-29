"""Streamlit front end.

A read-only view over `holding_history`. No analytics are computed here; the
job of this layer is to keep the distinction between filed facts and derived
estimates visible on screen, which a plain table does not do on its own.

    streamlit run app.py
"""

from __future__ import annotations

import sqlite3

import pandas as pd
import streamlit as st

from thirteenf.analytics import compare_funds, consensus_holdings, master_portfolio
from thirteenf.analytics.derivatives import EXPLANATIONS
from thirteenf.analytics.history import CONFIDENCE_NOTES, load_history
from thirteenf.config import DB_PATH
from thirteenf.db import SCHEMA

FILED_COLUMNS = "shares, value, put/call, issuer, CUSIP and period"

CONFIDENCE_COLOURS = {
    "HIGH": "#1b5e20",
    "MEDIUM": "#8a6d00",
    "PRE_HISTORY": "#1a4f72",
    "NONE": "#4a4a4a",
}

st.set_page_config(page_title="13F analytics", layout="wide")


@st.cache_resource
def get_conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Streamlit reruns the script on a worker thread, which is not the thread
    # that opened the cached connection.
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def tracked_funds(conn) -> pd.DataFrame:
    return pd.read_sql_query(
        "SELECT f.cik, f.name, COUNT(DISTINCT h.period) AS quarters "
        "FROM filers f JOIN holding_history h ON h.cik = f.cik "
        "GROUP BY f.cik, f.name ORDER BY f.name",
        conn,
    )


def periods_for(conn, cik: str) -> list[str]:
    return [
        r["period"]
        for r in conn.execute(
            "SELECT DISTINCT period FROM holding_history WHERE cik=? "
            "ORDER BY period DESC",
            (cik,),
        )
    ]


def badge(value: str) -> str:
    colour = CONFIDENCE_COLOURS.get(value, "#4a4a4a")
    return f"background-color: {colour}; color: white; font-weight: 600"


def show(frame: pd.DataFrame, formats: dict, badge_column: str | None = None) -> None:
    styler = frame.style.format(
        {k: v for k, v in formats.items() if k in frame.columns}, na_rep="—"
    )
    if badge_column and badge_column in frame.columns:
        styler = styler.map(badge, subset=[badge_column])
    st.dataframe(styler, width="stretch", hide_index=True)


MONEY = "${:,.0f}"
PCT = "{:+.1f}%"
PRICE = "${:,.2f}"


# --------------------------------------------------------------- sidebar

conn = get_conn()
funds = tracked_funds(conn)

st.title("13F holdings analytics")

if funds.empty:
    st.warning("No analysed filings in the database yet.")
    st.markdown("Ingest a fund first, then reload this page:")
    st.code('thirteenf ingest "Scion Asset Management"', language="bash")
    st.stop()

names = dict(zip(funds["name"], funds["cik"]))

with st.sidebar:
    st.header("View")
    fund_name = st.selectbox("Fund", list(names))
    cik = names[fund_name]
    quarters = periods_for(conn, cik)
    period = st.selectbox("Quarter", quarters)
    st.divider()
    include_options = st.toggle("Include derivatives", value=False)
    include_exited = st.toggle("Include exited positions", value=False)
    st.divider()
    st.caption(
        f"Filed by the fund: {FILED_COLUMNS}. Every other column on this page "
        "is computed by this tool and can be wrong."
    )

history = load_history(conn, cik, period)

tab_holdings, tab_derivatives, tab_compare, tab_master = st.tabs(
    ["Holdings", "Derivatives", "Compare", "Master portfolio"]
)


# -------------------------------------------------------------- holdings

with tab_holdings:
    frame = history.copy()
    if not include_exited:
        frame = frame[frame["shares"] > 0]
    if not include_options:
        frame = frame[frame["put_call"] == ""]

    st.subheader(f"{fund_name} — {period}")
    if frame.empty:
        st.info("No positions match the current filters.")
    else:
        left, mid, right = st.columns(3)
        left.metric("Reported value", f"${frame['value_usd'].sum():,.0f}")
        mid.metric("Positions", len(frame))
        right.metric(
            "New this quarter", int((frame["action"] == "NEW").sum())
        )

        flagged = sorted(
            str(t) for t in frame[frame["split_adjusted"] == 1]["ticker"].dropna().unique()
        )
        if flagged:
            st.warning(
                "A stock split landed in this quarter for "
                + ", ".join(flagged)
                + ". The filed share counts either side of a split are not "
                "directly comparable; the change shown is computed in current "
                "share terms."
            )

        columns = {
            "ticker": "ticker",
            "issuer": "issuer",
            "put_call": "put/call",
            "shares": "shares",
            "value_usd": "reported value",
            "portfolio_pct": "portfolio %",
            "action": "action",
            "pct_change": "share change %",
            "quarters_held": "quarters held",
            "est_avg_cost": "est. cost basis (VWAP-based)",
            "est_cost_low": "est. low",
            "est_cost_high": "est. high",
            "est_unrealized_pct": "est. unrealized %",
            "cost_basis_confidence": "confidence",
        }
        if not include_options:
            columns.pop("put_call")

        table = (
            frame.sort_values("value_usd", ascending=False)[list(columns)]
            .rename(columns=columns)
        )
        show(
            table,
            {
                "shares": "{:,.0f}",
                "reported value": MONEY,
                "portfolio %": "{:.2f}%",
                "share change %": PCT,
                "est. cost basis (VWAP-based)": PRICE,
                "est. low": PRICE,
                "est. high": PRICE,
                "est. unrealized %": PCT,
            },
            badge_column="confidence",
        )

        st.caption(
            "**est. cost basis (VWAP-based)** is a running weighted average that "
            "prices each quarter's share change at that quarter's VWAP. It is an "
            "estimate, never a filed figure, and 13F carries no lot-level detail. "
            "Calibration point: Berkshire's Apple stake estimates at $39.85 "
            "against a disclosed $33.96, roughly 17% high."
        )
        for level, note in CONFIDENCE_NOTES.items():
            st.caption(f"**{level}** — {note}")


# ----------------------------------------------------------- derivatives

with tab_derivatives:
    st.subheader(f"{fund_name} — {period} — option positions")
    options = history[(history["put_call"] != "") & (history["shares"] > 0)]

    if options.empty:
        st.info("This fund reported no option positions for this quarter.")
    else:
        table = options.sort_values("implied_notional", ascending=False).assign(
            **{
                "reported value (filed)": lambda d: d["value_usd"],
                "computed notional (derived)": lambda d: d["implied_notional"],
            }
        )[
            [
                "ticker",
                "issuer",
                "put_call",
                "shares",
                "reported value (filed)",
                "computed notional (derived)",
                "notional_ratio",
                "value_convention",
            ]
        ].rename(
            columns={
                "put_call": "put/call",
                "shares": "share equivalents",
                "notional_ratio": "reported ÷ notional",
                "value_convention": "convention",
            }
        )
        show(
            table,
            {
                "share equivalents": "{:,.0f}",
                "reported value (filed)": MONEY,
                "computed notional (derived)": MONEY,
                "reported ÷ notional": "{:.3f}",
            },
        )
        st.caption(
            "The two value columns are deliberately kept apart. The filed value "
            "may be either the option's fair value or the notional value of the "
            "underlying, and merging them into one number would hide exactly the "
            "ambiguity this view exists to show."
        )

        st.markdown("**What each classification means**")
        for convention in table["convention"].dropna().unique():
            st.markdown(f"- `{convention}` — {EXPLANATIONS[convention]}")

        st.info(
            "Form 13F discloses no strike and no expiry, so a true option fair "
            "value cannot be recomputed from the filing. Everything above is a "
            "signal, not a determination."
        )


# --------------------------------------------------------------- compare

with tab_compare:
    st.subheader("Funds side by side")
    picked = st.multiselect(
        "Funds", list(names), default=list(names)[:3], key="compare_funds"
    )
    ciks = [names[n] for n in picked]

    if len(ciks) < 2:
        st.info("Pick at least two funds.")
    else:
        st.caption(
            "Each fund is shown at its own latest quarter on or before the "
            "selected one, because funds file on different days and some skip "
            "quarters entirely."
        )
        comparison = compare_funds(conn, ciks, period, include_options)
        if comparison.empty:
            st.info("No overlapping data for these funds.")
        else:
            # compare_funds flattens a pivot, so the per-fund column names are
            # only known at runtime. A blank cell means the fund doesn't hold it.
            formats = {"combined_value_usd": MONEY}
            for column in comparison.columns:
                if column.endswith("value_usd"):
                    formats[column] = MONEY
                elif column.endswith("portfolio_pct"):
                    formats[column] = "{:.2f}%"
                elif column.endswith("quarters_held"):
                    formats[column] = "{:.0f}"
            show(comparison, formats)

            st.subheader("Consensus")
            if len(ciks) == 2:
                min_funds = 2
            else:
                min_funds = st.slider(
                    "Held by at least", 2, len(ciks), 2, key="min_funds"
                )
            consensus = consensus_holdings(
                conn, ciks, period, min_funds, include_options
            )
            if consensus.empty:
                st.info(
                    f"No security is held by {min_funds} or more of these funds. "
                    "Concentrated funds genuinely overlap very little."
                )
            else:
                show(
                    consensus,
                    {
                        "combined_value_usd": MONEY,
                        "avg_portfolio_pct": "{:.2f}%",
                        "pct_of_tracked_funds": "{:.0f}%",
                    },
                )


# ------------------------------------------------------- master portfolio

with tab_master:
    st.subheader("Master portfolio")
    picked = st.multiselect(
        "Funds", list(names), default=list(names)[:3], key="master_funds"
    )
    weighting = st.radio(
        "Weighting", ["value", "equal"], horizontal=True, key="weighting"
    )
    ciks = [names[n] for n in picked]

    if not ciks:
        st.info("Pick at least one fund.")
    else:
        st.caption(
            "**value** pools raw dollars, so the largest fund dominates. "
            "**equal** gives every fund the same total weight, which is what you "
            "want when comparing conviction rather than assets under management. "
            "Under equal weighting a small fund's top position can outrank a "
            "mega-cap — Scion's $23.9M Molina stake outranks Berkshire's $57.8B "
            "Apple stake. That is the weighting working, not a bug."
        )
        master = master_portfolio(conn, ciks, period, weighting, include_options)
        if master.empty:
            st.info("No data for the selected funds.")
        else:
            show(
                master,
                {
                    "weight_pct": "{:.3f}%",
                    "cumulative_weight_pct": "{:.2f}%",
                    "combined_value_usd": MONEY,
                    "avg_quarters_held": "{:.1f}",
                },
            )
