"""Return windows built from filing dates.

The arithmetic here is trivial; the boundaries are not. A window that opens on
the wrong day credits the reader with moves they could not have made, and a
window that stays open after a filer goes quiet invents a holding period nobody
disclosed. Those two cases are what these tests are for.

Every price the code needs is seeded into `date_prices` up front, so
`PriceStore.ensure_dates` finds nothing missing and never reaches the network.
"""

import pandas as pd
import pytest

from thirteenf.analytics.performance import (
    MAX_WINDOW_DAYS,
    _filing_dates,
    _fresh,
    _window_return,
    long_book_returns,
    performance_summary,
)


def add_filing(conn, cik, period, filed_date, accession=None):
    conn.execute(
        "INSERT OR IGNORE INTO filers (cik,name) VALUES (?,?)", (cik, f"Fund {cik}")
    )
    conn.execute(
        "INSERT INTO filings (cik,accession,form,period,filed_date,value_units) "
        "VALUES (?,?,?,?,?,?)",
        (cik, accession or f"{cik}-{period}-{filed_date}", "13F-HR", period,
         filed_date, "dollars"),
    )


def add_holding(conn, cik, period, ticker, value, shares=100.0, put_call=""):
    conn.execute(
        "INSERT INTO holding_history "
        "(cik,cusip,put_call,period,issuer,ticker,shares,value_usd) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (cik, ticker.ljust(9, "0"), put_call, period, f"{ticker} INC", ticker,
         shares, value),
    )


def add_price(conn, ticker, date, price, close_date=None):
    conn.execute(
        "INSERT OR REPLACE INTO date_prices "
        "(ticker,date,close,adj_close,close_date) VALUES (?,?,?,?,?)",
        (ticker, date, price, price, close_date or date),
    )


class TestFilingDates:
    """The return clock keys off when positions first reached the public, so an
    amendment filed months later must not move the window."""

    def test_earliest_filing_wins(self, conn):
        add_filing(conn, "C1", "2023-03-31", "2023-05-15", "a")
        add_filing(conn, "C1", "2023-03-31", "2023-09-01", "b")
        frame = _filing_dates(conn, "C1")
        assert list(frame["filed_date"]) == ["2023-05-15"]

    def test_one_row_per_period_in_order(self, conn):
        add_filing(conn, "C1", "2023-06-30", "2023-08-14", "b")
        add_filing(conn, "C1", "2023-03-31", "2023-05-15", "a")
        frame = _filing_dates(conn, "C1")
        assert list(frame["period"]) == ["2023-03-31", "2023-06-30"]


class TestFresh:
    """A dated close is the last trading day at or before the date asked for. A
    small backward gap is a weekend; a large one means the series ended."""

    def test_friday_close_serves_a_monday(self):
        assert _fresh("2023-05-12", "2023-05-15") is True

    def test_same_day(self):
        assert _fresh("2023-05-15", "2023-05-15") is True

    def test_gap_beyond_the_limit_is_stale(self):
        assert _fresh("2023-04-01", "2023-05-15") is False

    def test_close_after_the_date_asked_for_is_rejected(self):
        assert _fresh("2023-05-16", "2023-05-15") is False

    def test_missing_close_date(self):
        assert _fresh(None, "2023-05-15") is False


START, END = "2023-05-15", "2023-08-14"


class TestWindowReturn:
    def test_value_weighted(self):
        weights = pd.Series({"AAA": 750.0, "BBB": 250.0})
        prices = {
            ("AAA", START): (100.0, START), ("AAA", END): (110.0, END),
            ("BBB", START): (100.0, START), ("BBB", END): (90.0, END),
        }
        ret, coverage, priced = _window_return(weights, prices, START, END)
        assert ret == pytest.approx(0.75 * 0.10 + 0.25 * -0.10)
        assert coverage == 1.0
        assert priced == 2

    def test_unpriced_names_are_renormalised_away(self):
        """The alternative is treating a missing price as a zero return, which
        silently drags the whole book toward flat. Coverage reports the damage
        instead of hiding it."""
        weights = pd.Series({"AAA": 500.0, "GONE": 500.0})
        prices = {("AAA", START): (100.0, START), ("AAA", END): (120.0, END)}
        ret, coverage, priced = _window_return(weights, prices, START, END)
        assert ret == pytest.approx(0.20)
        assert coverage == pytest.approx(0.5)
        assert priced == 1

    def test_nothing_priced(self):
        weights = pd.Series({"AAA": 100.0})
        assert _window_return(weights, {}, START, END) == (None, 0.0, 0)

    def test_stale_boundary_drops_the_position(self):
        weights = pd.Series({"AAA": 100.0})
        prices = {
            ("AAA", "2023-05-15"): (100.0, "2023-01-02"),
            ("AAA", "2023-08-14"): (110.0, "2023-08-14"),
        }
        assert _window_return(weights, prices, "2023-05-15", "2023-08-14")[2] == 0

    def test_non_positive_start_price_is_dropped_not_divided_by(self):
        weights = pd.Series({"AAA": 100.0, "BBB": 100.0})
        prices = {
            ("AAA", START): (0.0, START), ("AAA", END): (5.0, END),
            ("BBB", START): (10.0, START), ("BBB", END): (11.0, END),
        }
        ret, coverage, priced = _window_return(weights, prices, START, END)
        assert priced == 1
        assert ret == pytest.approx(0.10)


class TestLongBookReturns:
    def test_window_opens_on_the_filing_date_not_the_period_end(self, conn):
        add_filing(conn, "C1", "2023-03-31", "2023-05-15")
        add_filing(conn, "C1", "2023-06-30", "2023-08-14")
        add_holding(conn, "C1", "2023-03-31", "AAA", 1000.0)
        for date in ("2023-05-15", "2023-08-14"):
            add_price(conn, "AAA", date, 100.0)
            add_price(conn, "SPY", date, 400.0)

        frame = long_book_returns(conn, "C1", as_of="2023-08-14")
        assert list(frame["window_start"]) == ["2023-05-15"]
        assert list(frame["window_end"]) == ["2023-08-14"]
        # The period end 2023-03-31 appears nowhere as a boundary.
        assert "2023-03-31" not in set(frame["window_end"])

    def test_gap_in_filings_is_capped_and_flagged(self, conn):
        """Scion stopped filing for two years after 2016. Carrying the last
        known book across that gap booked a return on positions nobody
        disclosed as still held."""
        add_filing(conn, "C1", "2016-06-30", "2016-08-15")
        add_filing(conn, "C1", "2016-09-30", "2016-11-14")
        add_filing(conn, "C1", "2018-12-31", "2019-02-14")
        for period in ("2016-06-30", "2016-09-30", "2018-12-31"):
            add_holding(conn, "C1", period, "AAA", 1000.0)
        for date in ("2016-08-15", "2016-11-14", "2017-03-29", "2019-02-14",
                     "2019-05-15"):
            add_price(conn, "AAA", date, 100.0)
            add_price(conn, "SPY", date, 400.0)

        frame = long_book_returns(conn, "C1", as_of="2019-05-15")
        capped = frame[frame["period"] == "2016-09-30"].iloc[0]
        assert capped["lapsed"]
        assert capped["days"] == MAX_WINDOW_DAYS
        assert capped["window_end"] == "2017-03-29"
        # The window that ends at the next filing is untouched.
        assert not frame[frame["period"] == "2016-06-30"].iloc[0]["lapsed"]

    def test_final_window_runs_to_as_of_and_is_partial(self, conn):
        add_filing(conn, "C1", "2023-03-31", "2023-05-15")
        add_holding(conn, "C1", "2023-03-31", "AAA", 1000.0)
        for date in ("2023-05-15", "2023-06-30"):
            add_price(conn, "AAA", date, 100.0)
            add_price(conn, "SPY", date, 400.0)

        frame = long_book_returns(conn, "C1", as_of="2023-06-30")
        row = frame.iloc[-1]
        assert row["partial"]
        assert not row["lapsed"]
        assert row["window_end"] == "2023-06-30"

    def test_a_stale_final_window_is_lapsed_rather_than_partial(self, conn):
        """`as_of` far past the last filing is a closed book, not an open one."""
        add_filing(conn, "C1", "2023-03-31", "2023-05-15")
        add_holding(conn, "C1", "2023-03-31", "AAA", 1000.0)
        for date in ("2023-05-15", "2023-09-27"):
            add_price(conn, "AAA", date, 100.0)
            add_price(conn, "SPY", date, 400.0)

        row = long_book_returns(conn, "C1", as_of="2025-01-01").iloc[-1]
        assert row["lapsed"]
        assert not row["partial"]
        assert row["window_end"] == "2023-09-27"

    def test_excess_return_and_compounding(self, conn):
        add_filing(conn, "C1", "2023-03-31", "2023-05-15")
        add_filing(conn, "C1", "2023-06-30", "2023-08-14")
        add_holding(conn, "C1", "2023-03-31", "AAA", 1000.0)
        add_holding(conn, "C1", "2023-06-30", "AAA", 1000.0)
        for date, px, spy in (
            ("2023-05-15", 100.0, 400.0),
            ("2023-08-14", 110.0, 420.0),
            ("2023-11-14", 121.0, 441.0),
        ):
            add_price(conn, "AAA", date, px)
            add_price(conn, "SPY", date, spy)

        frame = long_book_returns(conn, "C1", as_of="2023-11-14")
        assert list(frame["fund_return"].round(6)) == [10.0, 10.0]
        assert list(frame["benchmark_return"].round(6)) == [5.0, 5.0]
        assert frame["excess_return"].round(6).tolist() == [5.0, 5.0]
        assert frame["cum_fund"].iloc[-1] == pytest.approx(21.0)
        assert frame["cum_benchmark"].iloc[-1] == pytest.approx(10.25)

    def test_options_and_exited_positions_are_excluded(self, conn):
        add_filing(conn, "C1", "2023-03-31", "2023-05-15")
        add_filing(conn, "C1", "2023-06-30", "2023-08-14")
        add_holding(conn, "C1", "2023-03-31", "AAA", 1000.0)
        add_holding(conn, "C1", "2023-03-31", "BBB", 1000.0, shares=0.0)
        add_holding(conn, "C1", "2023-03-31", "CCC", 1000.0, put_call="PUT")
        for ticker in ("AAA", "BBB", "CCC", "SPY"):
            for date in ("2023-05-15", "2023-08-14"):
                add_price(conn, ticker, date, 100.0)

        frame = long_book_returns(conn, "C1", as_of="2023-08-14")
        assert frame["positions"].iloc[0] == 1

    def test_no_filings(self, conn):
        assert long_book_returns(conn, "NOBODY").empty

    def test_filings_but_no_holdings(self, conn):
        add_filing(conn, "C1", "2023-03-31", "2023-05-15")
        assert long_book_returns(conn, "C1", as_of="2023-08-14").empty


class TestPerformanceSummary:
    def _frame(self, conn):
        add_filing(conn, "C1", "2023-03-31", "2023-05-15")
        add_filing(conn, "C1", "2023-06-30", "2023-08-14")
        add_holding(conn, "C1", "2023-03-31", "AAA", 1000.0)
        add_holding(conn, "C1", "2023-06-30", "AAA", 1000.0)
        for date, px, spy in (
            ("2023-05-15", 100.0, 400.0),
            ("2023-08-14", 110.0, 420.0),
            ("2023-11-14", 99.0, 441.0),
        ):
            add_price(conn, "AAA", date, px)
            add_price(conn, "SPY", date, spy)
        return long_book_returns(conn, "C1", as_of="2023-11-14")

    def test_empty_frame(self):
        assert performance_summary(pd.DataFrame()) == {}

    def test_headline_figures(self, conn):
        summary = self._frame(conn)
        summary = performance_summary(summary)
        assert summary["quarters"] == 2
        assert summary["best"] == pytest.approx(10.0)
        assert summary["worst"] == pytest.approx(-10.0)
        assert summary["hit_rate"] == pytest.approx(50.0)
        assert summary["first_window"] == "2023-05-15"
        assert summary["last_window"] == "2023-11-14"

    def test_annualised_is_none_when_everything_is_lost(self):
        frame = pd.DataFrame(
            [{
                "period": "2023-03-31", "window_start": "2023-05-15",
                "window_end": "2024-05-15", "fund_return": -100.0,
                "excess_return": -100.0, "coverage_pct": 100.0,
                "cum_fund": -100.0, "cum_benchmark": 5.0,
            }]
        )
        assert performance_summary(frame)["annualised"] is None
