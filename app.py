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

from thirteenf.analytics import (
    compare_funds,
    consensus_holdings,
    long_book_returns,
    master_portfolio,
    performance_summary,
    portfolio_timeline,
    position_timeline,
    traded_tickers,
)
from thirteenf.analytics.derivatives import EXPLANATIONS
from thirteenf.analytics.history import CONFIDENCE_NOTES, build_history, load_history
from thirteenf.config import DB_PATH
from thirteenf.db import SCHEMA
from thirteenf.edgar import EdgarClient, FilerMatch
from thirteenf.ingest import ingest_filer

FILED_COLUMNS = "shares, value, put/call, issuer, CUSIP and period"

# Tinted fill plus a bright foreground, which is what reads as a badge against
# the dark background; a saturated fill with white text does not.
CONFIDENCE_COLOURS = {
    "HIGH": ("#17371f", "#7ee08d"),
    "MEDIUM": ("#3a2f0b", "#e3b341"),
    "PRE_HISTORY": ("#12283d", "#6cb6ff"),
    "NONE": ("#26262a", "#9d9d9d"),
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


@st.cache_data(ttl=3600, show_spinner=False)
def search_edgar(query: str) -> list[dict]:
    """EDGAR full-text filer search, as plain dicts so the cache can hold them."""
    return [
        {"cik": m.cik, "name": m.name, "score": m.score, "source": m.source}
        for m in EdgarClient().resolve_cik(query)
    ]


@st.cache_data(ttl=900, show_spinner="Pricing the book at each filing date…")
def returns_for(cik: str) -> pd.DataFrame:
    # First call for a fund downloads price history for every ticker it has
    # ever held, which is slow enough to be worth caching between reruns.
    return long_book_returns(get_conn(), cik)


def add_fund(match: dict, limit: int | None) -> None:
    filer = FilerMatch(**match)
    label = "the last 8 quarters" if limit else "the full history"
    with st.spinner(f"Downloading {label} for {filer.name}…"):
        stats = ingest_filer(get_conn(), filer, limit=limit)
        build_history(get_conn(), filer.cik)
    st.cache_data.clear()
    st.session_state["ingest_note"] = (
        f"{filer.name}: {stats['ingested']} new filings, "
        f"{stats['holdings']} holdings."
    )
    st.rerun()


def badge(value: str) -> str:
    fill, text = CONFIDENCE_COLOURS.get(value, CONFIDENCE_COLOURS["NONE"])
    return f"background-color: {fill}; color: {text}; font-weight: 600"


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

names = dict(zip(funds["name"], funds["cik"]))

if note := st.session_state.pop("ingest_note", None):
    st.success(note)

with st.sidebar:
    st.header("View")

    with st.expander("Add a fund", expanded=funds.empty):
        query = st.text_input(
            "Search SEC EDGAR", placeholder="Scion Asset Management"
        )
        if query:
            matches = search_edgar(query)
            if not matches:
                st.info(f"No 13F filer matches '{query}'.")
            else:
                # The CLI raises AmbiguousFilerError when two filers score
                # alike, because it has nobody to ask. Here the list itself is
                # the answer, so every candidate is offered.
                labelled = {f"{m['name']} — {m['cik']}": m for m in matches}
                chosen = st.radio(
                    "Matches", list(labelled), label_visibility="collapsed"
                )
                recent, full = st.columns(2)
                if recent.button("Last 8 quarters", width="stretch"):
                    add_fund(labelled[chosen], 8)
                if full.button("Full history", width="stretch"):
                    add_fund(labelled[chosen], None)
                st.caption(
                    "Eight quarters takes about half a minute. The full "
                    "history can take several, since every filing is fetched "
                    "from EDGAR one at a time."
                )

    if not funds.empty:
        fund_name = st.selectbox("Fund", list(names))
        cik = names[fund_name]
        quarters = periods_for(conn, cik)
        period = st.selectbox("Quarter", quarters)

        stored = int(funds.loc[funds["cik"] == cik, "quarters"].iloc[0])
        st.caption(f"{stored} quarters stored.")
        if st.button("Load full history", width="stretch"):
            add_fund(
                {"cik": cik, "name": fund_name, "score": 1.0, "source": "cache"},
                None,
            )

        st.divider()
        include_options = st.toggle("Include derivatives", value=False)
        include_exited = st.toggle("Include exited positions", value=False)
        st.divider()
        st.caption(
            f"Filed by the fund: {FILED_COLUMNS}. Every other column on this "
            "page is computed by this tool and can be wrong."
        )

if funds.empty:
    st.info(
        "No analysed filings yet. Search for a fund under **Add a fund** in the "
        "sidebar to pull its 13Fs from SEC EDGAR."
    )
    st.stop()

history = load_history(conn, cik, period)

(
    tab_holdings,
    tab_derivatives,
    tab_performance,
    tab_overtime,
    tab_compare,
    tab_master,
) = st.tabs(
    [
        "Holdings",
        "Derivatives",
        "Performance",
        "Over time",
        "Compare",
        "Master portfolio",
    ]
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
            # Escaped, or Streamlit reads the pair of dollar signs as LaTeX and
            # swallows everything between them.
            r"Calibration point: Berkshire's Apple stake estimates at \$39.85 "
            r"against a disclosed \$33.96, roughly 17% high."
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


# ----------------------------------------------------------- performance

with tab_performance:
    st.subheader(f"{fund_name} — disclosed long book vs SPY")
    st.caption(
        "Every quarter this fund has filed. The Quarter selector in the sidebar "
        "does not apply here."
    )

    returns = returns_for(cik)

    if returns.empty:
        st.info(
            "Not enough filing history to build a return series. At least one "
            "filing with priced, US-listed positions is needed."
        )
    else:
        summary = performance_summary(returns)
        a, b, c, d = st.columns(4)
        a.metric("Long book", f"{summary['total_return']:+,.1f}%")
        b.metric("SPY, same span", f"{summary['benchmark_total']:+,.1f}%")
        c.metric(
            "Annualised",
            "—" if summary["annualised"] is None
            else f"{summary['annualised']:+,.1f}%",
        )
        d.metric(
            "Quarters ahead of SPY",
            "—" if summary["hit_rate"] is None
            else f"{summary['hit_rate']:.0f}%",
        )

        st.line_chart(
            returns.assign(end=pd.to_datetime(returns["window_end"]))
            .set_index("end")[["cum_fund", "cum_benchmark"]]
            .rename(columns={"cum_fund": "long book", "cum_benchmark": "SPY"}),
            y_label="cumulative return %",
            color=["#c8a45c", "#6cb6ff"],
        )

        if returns["lapsed"].any():
            st.warning(
                f"{int(returns['lapsed'].sum())} window(s) end early because the "
                "fund stopped filing. The book is treated as closed one quarter "
                "after its last disclosure and the money as uninvested, rather "
                "than held across a gap nobody disclosed."
            )

        columns = {
            "period": "quarter",
            "window_start": "held from",
            "window_end": "held to",
            "days": "days",
            "positions": "positions",
            "positions_priced": "priced",
            "coverage_pct": "coverage",
            "fund_return": "long book",
            "benchmark_return": "SPY",
            "excess_return": "excess",
            "cum_fund": "cumulative",
            "cum_benchmark": "cumulative SPY",
            "lapsed": "lapsed",
            "partial": "open",
        }
        show(
            returns[list(columns)].rename(columns=columns),
            {
                "coverage": "{:.0f}%",
                "long book": PCT,
                "SPY": PCT,
                "excess": PCT,
                "cumulative": PCT,
                "cumulative SPY": PCT,
            },
        )

        st.caption(
            "**held from** is the date the 13F became public, not the quarter "
            "end. A filing lands about 45 days after the quarter closes, so "
            "pricing from the quarter end would credit a reader with six weeks "
            "of moves nobody could have acted on. This is what someone "
            "replicating the disclosures could have earned."
        )
        st.caption(
            "**coverage** is the share of book value that actually priced. The "
            "return is renormalised over that subset, so a low number means the "
            "row describes only part of the book."
        )
        st.info(
            "This is not the fund's return. A 13F shows only long, US-listed "
            "positions. Shorts, cash, bonds, non-US listings and anything held "
            "through a derivative are invisible to it, and the book is assumed "
            "unchanged between filings."
        )


# ------------------------------------------------------------- over time

with tab_overtime:
    st.subheader(f"{fund_name} — every quarter")
    st.caption(
        "Cross-quarter view; the Quarter selector in the sidebar does not "
        "apply here."
    )

    timeline = portfolio_timeline(conn, cik)
    if timeline.empty:
        st.info("No history for this fund.")
    else:
        indexed = timeline.assign(
            quarter=pd.to_datetime(timeline["period"])
        ).set_index("quarter")

        left, right = st.columns(2)
        with left:
            st.caption("Reported value")
            st.area_chart(
                indexed[["reported_value"]], y_label="USD", color="#c8a45c"
            )
        with right:
            st.caption("Positions and concentration")
            st.line_chart(
                indexed[["positions", "top10_pct"]].rename(
                    columns={"top10_pct": "top 10 as % of book"}
                ),
                color=["#c8a45c", "#6cb6ff"],
            )

        churn = {
            "period": "quarter",
            "reported_value": "reported value",
            "positions": "positions",
            "new_positions": "new",
            "exited_positions": "exited",
            "added": "added to",
            "trimmed": "trimmed",
            "top10_pct": "top 10 %",
        }
        show(
            timeline[list(churn)].rename(columns=churn),
            {
                "reported value": MONEY,
                "top 10 %": "{:.1f}%",
            },
        )

        st.divider()
        st.subheader("One position, start to finish")

        held = traded_tickers(conn, cik)
        if held.empty:
            st.info("No holding in this fund resolved to a ticker.")
        else:
            labels = {
                f"{r.ticker} — {r.issuer}": r.ticker
                for r in held.itertuples()
            }
            picked = st.selectbox("Security", list(labels), key="position_ticker")
            history_rows = position_timeline(conn, cik, labels[picked])

            columns = {
                "period": "quarter",
                "shares": "shares",
                "value_usd": "reported value",
                "portfolio_pct": "portfolio %",
                "action": "action",
                "pct_change": "share change %",
                "quarters_held": "quarters held",
                "est_avg_cost": "est. cost basis (VWAP-based)",
                "est_unrealized_pct": "est. unrealized %",
                "cost_basis_confidence": "confidence",
            }
            show(
                history_rows[list(columns)].rename(columns=columns),
                {
                    "shares": "{:,.0f}",
                    "reported value": MONEY,
                    "portfolio %": "{:.2f}%",
                    "share change %": PCT,
                    "est. cost basis (VWAP-based)": PRICE,
                    "est. unrealized %": PCT,
                },
                badge_column="confidence",
            )
            st.caption(
                "Quarters are only listed where the fund reported the security. "
                "A gap means it was absent from that filing, not that it was "
                "held at an unchanged size."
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
            formats: dict[str, str] = {}
            labels = {
                "combined_value_usd": "combined value",
                "funds_holding": "funds holding",
            }
            for column in comparison.columns:
                if column.endswith("value_usd"):
                    formats[column] = MONEY
                    labels.setdefault(column, column[: -len("value_usd")] + "value")
                elif column.endswith("portfolio_pct"):
                    formats[column] = "{:.2f}%"
                    labels[column] = column[: -len("portfolio_pct")] + "%"
                elif column.endswith("quarters_held"):
                    formats[column] = "{:.0f}"
                    labels[column] = column[: -len("quarters_held")] + "quarters"
            show(
                comparison.rename(columns=labels),
                {labels.get(k, k): v for k, v in formats.items()},
            )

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
                    consensus.rename(
                        columns={
                            "funds_holding": "funds holding",
                            "combined_value_usd": "combined value",
                            "avg_portfolio_pct": "avg portfolio %",
                            "max_quarters_held": "longest held (quarters)",
                            "pct_of_tracked_funds": "% of picked funds",
                        }
                    ),
                    {
                        "combined value": MONEY,
                        "avg portfolio %": "{:.2f}%",
                        "% of picked funds": "{:.0f}%",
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
            r"mega-cap — Scion's \$23.9M Molina stake outranks Berkshire's "
            r"\$57.8B Apple stake. That is the weighting working, not a bug."
        )
        master = master_portfolio(conn, ciks, period, weighting, include_options)
        if master.empty:
            st.info("No data for the selected funds.")
        else:
            show(
                master.rename(
                    columns={
                        "weight_pct": "weight %",
                        "cumulative_weight_pct": "cumulative weight %",
                        "combined_value_usd": "combined value",
                        "funds_holding": "funds holding",
                        "avg_quarters_held": "avg quarters held",
                    }
                ),
                {
                    "weight %": "{:.3f}%",
                    "cumulative weight %": "{:.2f}%",
                    "combined value": MONEY,
                    "avg quarters held": "{:.1f}",
                },
            )
