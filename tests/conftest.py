import sqlite3

import pytest

from thirteenf.db import SCHEMA


@pytest.fixture
def conn():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript(SCHEMA)
    yield connection
    connection.close()


def make_rows(prices, shares=1000.0, units="dollars", put_call=None, share_type="SH"):
    """Build info-table rows whose implied price per share is `prices`."""
    scale = 1.0 if units == "dollars" else 0.001
    return [
        {
            "cusip": f"{i:09d}",
            "issuer": f"ISSUER {i}",
            "value_raw": price * shares * scale,
            "shares": shares,
            "share_type": share_type,
            "put_call": put_call,
        }
        for i, price in enumerate(prices)
    ]
