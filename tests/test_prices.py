"""Quarter boundaries and split arithmetic.

Split factors decide whether a position reads as a trim or a 285% buy, so the
boundary conditions matter more than the arithmetic.
"""

from thirteenf.prices import cumulative_split_factor, quarter_bounds, split_between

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
