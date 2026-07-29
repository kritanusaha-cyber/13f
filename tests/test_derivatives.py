"""Option value-convention classification.

13F carries no strike or expiry, so the reported value can only be compared
against an independently computed notional. One case per branch.
"""

from thirteenf.analytics.derivatives import (
    AMBIGUOUS,
    LIKELY_CONTRACT_COUNT,
    LIKELY_FAIR_VALUE,
    LIKELY_NOTIONAL,
    UNKNOWN,
    classify_value_convention,
)

SHARES = 1_000_000.0
PRICE = 50.0
NOTIONAL = SHARES * PRICE  # 50,000,000


def test_reported_value_equal_to_notional():
    # The observed case: every Scion option lands on ratio 1.0 exactly.
    result = classify_value_convention(SHARES, NOTIONAL, PRICE)
    assert result.convention == LIKELY_NOTIONAL
    assert result.implied_notional == NOTIONAL
    assert result.ratio == 1.0


def test_reported_value_far_below_notional():
    result = classify_value_convention(SHARES, NOTIONAL * 0.01, PRICE)
    assert result.convention == LIKELY_FAIR_VALUE
    assert result.ratio == 0.01


def test_reported_value_far_above_notional():
    # Filing contract counts rather than share equivalents understates the
    # computed notional by ~100x.
    result = classify_value_convention(SHARES, NOTIONAL * 100, PRICE)
    assert result.convention == LIKELY_CONTRACT_COUNT


def test_value_between_fair_value_and_notional():
    # Also what a mis-filed CUSIP looks like: the notional is computed against
    # the wrong underlying, so the ratio lands nowhere meaningful.
    result = classify_value_convention(SHARES, NOTIONAL * 0.6, PRICE)
    assert result.convention == AMBIGUOUS


def test_missing_underlying_price():
    for price in (None, 0.0, -1.0):
        result = classify_value_convention(SHARES, NOTIONAL, price)
        assert result.convention == UNKNOWN
        assert result.ratio is None


def test_zero_reported_value_keeps_the_notional():
    result = classify_value_convention(SHARES, 0.0, PRICE)
    assert result.convention == UNKNOWN
    assert result.implied_notional == NOTIONAL


def test_every_convention_carries_an_explanation():
    for args in [
        (SHARES, NOTIONAL, PRICE),
        (SHARES, NOTIONAL * 0.01, PRICE),
        (SHARES, NOTIONAL * 100, PRICE),
        (SHARES, NOTIONAL * 0.6, PRICE),
        (SHARES, NOTIONAL, None),
    ]:
        assert classify_value_convention(*args).explanation
