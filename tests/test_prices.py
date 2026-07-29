"""Quarter boundaries and split arithmetic.

Split factors decide whether a position reads as a trim or a 285% buy, so the
boundary conditions matter more than the arithmetic.
"""

import pandas as pd
import pytest

from thirteenf import prices as prices_module
from thirteenf.prices import (
    PriceStore,
    cumulative_split_factor,
    quarter_bounds,
    split_between,
)

SPLITS = [("2020-08-31", 4.0), ("2022-06-06", 20.0)]


class TestQuarterBounds:
    def test_all_four_quarters(self):
        assert quarter_bounds("2023-03-31") == ("2023-01-01", "2023-03-31")
        assert quarter_bounds("2023-06-30") == ("2023-04-01", "2023-06-30")
        assert quarter_bounds("2023-09-30") == ("2023-07-01", "2023-09-30")
        assert quarter_bounds("2023-12-31") == ("2023-10-01", "2023-12-31")

    def test_start_is_quarter_start_not_period_month(self):
        # A period date mid-quarter still opens the window at the quarter start.
        assert quarter_bounds("2023-05-15") == ("2023-04-01", "2023-05-15")


class TestCumulativeSplitFactor:
    """Converts a historical share count into today's share terms, matching the
    split-adjusted prices yfinance returns."""

    def test_splits_after_the_date_compound(self):
        assert cumulative_split_factor(SPLITS, "2019-12-31") == 80.0

    def test_only_later_splits_count(self):
        assert cumulative_split_factor(SPLITS, "2021-12-31") == 20.0
        assert cumulative_split_factor(SPLITS, "2023-12-31") == 1.0

    def test_split_on_the_date_itself_is_excluded(self):
        # A count reported on the split date is already in post-split terms.
        assert cumulative_split_factor(SPLITS, "2020-08-31") == 20.0

    def test_no_splits(self):
        assert cumulative_split_factor(None, "2020-01-01") == 1.0
        assert cumulative_split_factor([], "2020-01-01") == 1.0


class TestSplitBetween:
    """Flags the single quarter a split landed in, so the UI can say why a
    share count jumped. The window is exclusive at the start and inclusive at
    the end, matching how consecutive period-of-report dates are compared."""

    def test_split_inside_the_quarter(self):
        assert split_between(SPLITS, "2020-06-30", "2020-09-30") == 4.0

    def test_start_boundary_excluded(self):
        assert split_between(SPLITS, "2020-08-31", "2020-09-30") == 1.0

    def test_end_boundary_included(self):
        assert split_between(SPLITS, "2020-06-30", "2020-08-31") == 4.0

    def test_quarter_without_a_split(self):
        assert split_between(SPLITS, "2020-09-30", "2020-12-31") == 1.0

    def test_no_splits(self):
        assert split_between(None, "2020-01-01", "2020-12-31") == 1.0


# Mon 4 Jan through Fri 8 Jan 2021, i.e. one clean trading week.
BARS = pd.DataFrame(
    {"Close": [10.0, 11.0, 12.0, 13.0, 14.0],
     "Adj Close": [9.0, 9.9, 10.8, 11.7, 12.6]},
    index=pd.to_datetime(
        ["2021-01-04", "2021-01-05", "2021-01-06", "2021-01-07", "2021-01-08"]
    ).tz_localize("UTC"),
)


@pytest.fixture
def store(conn, monkeypatch):
    """A PriceStore whose only price source is BARS, so no test hits network."""

    class FakeTicker:
        def __init__(self, symbol):
            self.symbol = symbol

        def history(self, **kwargs):
            return BARS.copy()

    monkeypatch.setattr(prices_module.yf, "Ticker", FakeTicker)
    return PriceStore(conn, max_workers=1)


class TestDatePrices:
    """A 13F filing date is a calendar date, not a trading day, so the close
    used for a return window is the last one at or before it. Which day that
    actually was gets recorded, because a wide gap means the series ended
    rather than that a weekend intervened."""

    def test_trading_day_uses_its_own_close(self, store):
        store.ensure_dates({"AAA": {"2021-01-06"}})
        assert store.load_date_prices({"AAA"}) == {
            ("AAA", "2021-01-06"): (10.8, "2021-01-06")
        }

    def test_weekend_walks_back_to_the_previous_close(self, store):
        # 2021-01-10 is a Sunday; the last bar is Friday the 8th.
        store.ensure_dates({"AAA": {"2021-01-10"}})
        assert store.load_date_prices({"AAA"})[("AAA", "2021-01-10")] == (
            12.6, "2021-01-08"
        )

    def test_date_before_the_first_bar_yields_nothing(self, store):
        store.ensure_dates({"AAA": {"2020-06-30"}})
        assert store.load_date_prices({"AAA"}) == {}

    def test_date_long_after_the_last_bar_is_recorded_as_stale(self, store):
        """The row is still written. Rejecting it is `_fresh`'s job, and it
        needs the real close date to make that call."""
        store.ensure_dates({"AAA": {"2023-05-15"}})
        assert store.load_date_prices({"AAA"})[("AAA", "2023-05-15")] == (
            12.6, "2021-01-08"
        )

    def test_adjusted_close_is_stored_not_the_raw_close(self, store):
        store.ensure_dates({"AAA": {"2021-01-04"}})
        assert store.load_date_prices({"AAA"})[("AAA", "2021-01-04")][0] == 9.0

    def test_already_cached_dates_are_not_refetched(self, store, monkeypatch):
        store.ensure_dates({"AAA": {"2021-01-04"}})

        def explode(*args, **kwargs):
            raise AssertionError("should not have hit the network")

        monkeypatch.setattr(prices_module.yf, "Ticker", explode)
        store.ensure_dates({"AAA": {"2021-01-04"}})
        assert len(store.load_date_prices({"AAA"})) == 1

    def test_other_tickers_are_not_returned(self, store):
        store.ensure_dates({"AAA": {"2021-01-04"}, "BBB": {"2021-01-04"}})
        assert set(store.load_date_prices({"AAA"})) == {("AAA", "2021-01-04")}
