"""Classify how a filer valued its option positions.

Form 13F asks for the fair market value of the option contracts, but many
filers instead report the notional value of the underlying shares. The filing
carries no field saying which convention was used, and the two differ by an
order of magnitude, so the same row can read as a $900M bet or a $30M one.

Since the filing gives share-equivalents and a put/call flag but no strike or
expiry, a true fair value can't be recomputed. What can be done is compare the
reported value against an independently computed notional: if they match, the
filer almost certainly reported notional. That is a strong signal, not proof.
"""

from __future__ import annotations

from dataclasses import dataclass

# An option's fair value is a small fraction of its notional unless it is deep
# in the money near expiry, so a reported value that lands on the notional is
# very unlikely to be a fair value.
NOTIONAL_LOW, NOTIONAL_HIGH = 0.75, 1.35
FAIR_VALUE_MAX = 0.50
# Reporting contract counts instead of share equivalents understates the
# computed notional by ~100x, which shows up as a huge ratio.
CONTRACT_COUNT_MIN = 20.0

LIKELY_NOTIONAL = "LIKELY_NOTIONAL"
LIKELY_FAIR_VALUE = "LIKELY_FAIR_VALUE"
LIKELY_CONTRACT_COUNT = "LIKELY_CONTRACT_COUNT"
AMBIGUOUS = "AMBIGUOUS"
UNKNOWN = "UNKNOWN"

EXPLANATIONS = {
    LIKELY_NOTIONAL: (
        "Reported value matches the underlying share value, so it is most "
        "likely notional exposure rather than the option's market value."
    ),
    LIKELY_FAIR_VALUE: (
        "Reported value is far below notional, consistent with the option's "
        "fair market value as the instructions require."
    ),
    LIKELY_CONTRACT_COUNT: (
        "Reported value far exceeds the computed notional, which suggests the "
        "share field holds contract counts (x100 shares each), not shares."
    ),
    AMBIGUOUS: (
        "Reported value sits between fair value and notional; the convention "
        "cannot be determined without strike and expiry. A ratio well above 1 "
        "can also mean the filed CUSIP does not match the real underlying."
    ),
    UNKNOWN: "No underlying price available, so no comparison could be made.",
}


@dataclass
class DerivativeValuation:
    implied_notional: float | None
    ratio: float | None
    convention: str

    @property
    def explanation(self) -> str:
        return EXPLANATIONS[self.convention]


def classify_value_convention(
    shares_or_equiv: float,
    reported_value: float,
    underlying_price: float | None,
) -> DerivativeValuation:
    """Compare a filing's reported option value against computed notional."""
    if not underlying_price or underlying_price <= 0 or shares_or_equiv <= 0:
        return DerivativeValuation(None, None, UNKNOWN)

    notional = shares_or_equiv * underlying_price
    if notional <= 0 or reported_value <= 0:
        return DerivativeValuation(notional or None, None, UNKNOWN)

    ratio = reported_value / notional
    if ratio >= CONTRACT_COUNT_MIN:
        convention = LIKELY_CONTRACT_COUNT
    elif NOTIONAL_LOW <= ratio <= NOTIONAL_HIGH:
        convention = LIKELY_NOTIONAL
    elif ratio < FAIR_VALUE_MAX:
        convention = LIKELY_FAIR_VALUE
    else:
        convention = AMBIGUOUS
    return DerivativeValuation(notional, ratio, convention)
