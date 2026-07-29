"""Cross-quarter aggregations over holding_history.

The one thing worth pinning down here is that an EXITED row is still a row: its
share count is zero, so it must not add to portfolio value or the position
count, but it must still be counted as a thing that happened this quarter.
"""

import pytest

from thirteenf.analytics.timeline import (
    portfolio_timeline,
    position_timeline,
    traded_tickers,
)

CUSIPS: dict[str | None, str] = {}


def add(conn, period, ticker, shares, value, action="UNCHANGED", put_call="",
        cik="C1", quarters_held=1):
    cusip = CUSIPS.setdefault(ticker, f"{len(CUSIPS):09d}")
    conn.execute(
        "INSERT INTO holding_history "
        "(cik,cusip,put_call,period,issuer,ticker,shares,value_usd,action,"
        "quarters_held) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (cik, cusip, put_call, period, f"{ticker} INC", ticker, shares, value,
         action, quarters_held),
    )


class TestPortfolioTimeline:
    def test_one_row_per_quarter_in_order(self, conn):
        add(conn, "2023-06-30", "AAA", 100, 500.0)
        add(conn, "2023-03-31", "AAA", 100, 400.0)
        frame = portfolio_timeline(conn, "C1")
        assert list(frame["period"]) == ["2023-03-31", "2023-06-30"]

    def test_exited_rows_are_counted_but_not_valued(self, conn):
        add(conn, "2023-03-31", "AAA", 100, 1000.0, action="ADDED")
        add(conn, "2023-03-31", "BBB", 0, 0.0, action="EXITED")
        row = portfolio_timeline(conn, "C1").iloc[0]
        assert row["positions"] == 1
        assert row["reported_value"] == 1000.0
        assert row["exited_positions"] == 1
        assert row["added"] == 1

    def test_action_counts(self, conn):
        add(conn, "2023-03-31", "AAA", 100, 100.0, action="NEW")
        add(conn, "2023-03-31", "BBB", 100, 100.0, action="ADDED")
        add(conn, "2023-03-31", "CCC", 100, 100.0, action="TRIMMED")
        add(conn, "2023-03-31", "DDD", 0, 0.0, action="EXITED")
        row = portfolio_timeline(conn, "C1").iloc[0]
        assert (row["new_positions"], row["added"], row["trimmed"],
                row["exited_positions"]) == (1, 1, 1, 1)

    def test_top10_concentration(self, conn):
        for i in range(12):
            add(conn, "2023-03-31", f"T{i}", 100, 100.0)
        add(conn, "2023-03-31", "BIG", 100, 1000.0)
        row = portfolio_timeline(conn, "C1").iloc[0]
        # 1000 + nine 100s out of 2200.
        assert row["top10_pct"] == pytest.approx(1900 / 2200 * 100)

    def test_top10_pct_is_none_when_nothing_is_held(self, conn):
        add(conn, "2023-03-31", "AAA", 0, 0.0, action="EXITED")
        assert portfolio_timeline(conn, "C1").iloc[0]["top10_pct"] is None

    def test_options_are_excluded(self, conn):
        add(conn, "2023-03-31", "AAA", 100, 100.0)
        add(conn, "2023-03-31", "BBB", 100, 900.0, put_call="PUT")
        row = portfolio_timeline(conn, "C1").iloc[0]
        assert row["positions"] == 1
        assert row["reported_value"] == 100.0

    def test_unknown_filer(self, conn):
        assert portfolio_timeline(conn, "NOBODY").empty


class TestPositionTimeline:
    def test_one_security_in_period_order(self, conn):
        add(conn, "2023-06-30", "AAA", 200, 2000.0, action="ADDED")
        add(conn, "2023-03-31", "AAA", 100, 1000.0, action="NEW")
        add(conn, "2023-03-31", "BBB", 100, 1000.0)
        frame = position_timeline(conn, "C1", "AAA")
        assert list(frame["period"]) == ["2023-03-31", "2023-06-30"]
        assert list(frame["action"]) == ["NEW", "ADDED"]

    def test_never_held(self, conn):
        add(conn, "2023-03-31", "AAA", 100, 1000.0)
        assert position_timeline(conn, "C1", "ZZZ").empty


class TestTradedTickers:
    def test_ranked_by_peak_value(self, conn):
        add(conn, "2023-03-31", "SMALL", 100, 100.0)
        add(conn, "2023-03-31", "BIG", 100, 100.0)
        add(conn, "2023-06-30", "BIG", 100, 5000.0)
        frame = traded_tickers(conn, "C1")
        assert list(frame["ticker"]) == ["BIG", "SMALL"]
        assert frame.iloc[0]["quarters"] == 2
        assert frame.iloc[0]["last_period"] == "2023-06-30"

    def test_unresolved_cusips_are_dropped(self, conn):
        """A CUSIP OpenFIGI could not map has no ticker, so it cannot be
        charted or priced. It stays in the holdings table but not here."""
        add(conn, "2023-03-31", "AAA", 100, 100.0)
        add(conn, "2023-03-31", None, 100, 100.0)
        add(conn, "2023-03-31", "", 100, 100.0)
        assert list(traded_tickers(conn, "C1")["ticker"]) == ["AAA"]
