"""The derived-history engine: splits, actions, streaks, cost-basis honesty.

Every test builds its filings directly in an in-memory database and pre-seeds
the ticker and price caches, so nothing here touches the network.
"""

import pytest

from thirteenf.analytics.history import (
    ADDED,
    EXITED,
    HIGH,
    MEDIUM,
    NEW,
    PRE_HISTORY,
    TRIMMED,
    UNCHANGED,
    build_history,
)

CIK = "0001000000"
AAPL = "037833100"


def add_filer(conn, cik=CIK):
    conn.execute("INSERT OR IGNORE INTO filers (cik,name) VALUES (?,?)", (cik, "TEST"))


def add_filing(conn, period, holdings, cik=CIK, form="13F-HR", filed=None):
    """Store one filing. `holdings` is a list of (cusip, shares, value) tuples."""
    add_filer(conn, cik)
    cur = conn.execute(
        "INSERT INTO filings (cik,accession,form,period,filed_date,is_amendment,"
        "amendment_type,value_units,superseded,info_table_url) "
        "VALUES (?,?,?,?,?,0,NULL,'dollars',0,NULL)",
        (cik, f"{cik}-{period}-{form}", form, period, filed or period),
    )
    filing_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO holdings (filing_id,cusip,issuer,title_class,value_usd,shares,"
        "share_type,put_call) VALUES (?,?,?,?,?,?,'SH',NULL)",
        [(filing_id, c, c, "COM", v, s) for c, s, v in holdings],
    )
    conn.commit()


def seed_ticker(conn, cusip, ticker):
    conn.execute(
        "INSERT OR REPLACE INTO cusip_map (cusip,ticker,resolved) VALUES (?,?,1)",
        (cusip, ticker),
    )
    conn.commit()


def seed_price(conn, ticker, period, price):
    conn.execute(
        "INSERT OR REPLACE INTO quarter_prices (ticker,period,vwap,avg_close,low,"
        "high,period_end_close,split_factor,bars,fetched_at) "
        "VALUES (?,?,?,?,?,?,?,1.0,60,'')",
        (ticker, period, price, price, price * 0.9, price * 1.1, price),
    )
    conn.commit()


def seed_split(conn, ticker, date, ratio):
    conn.execute("INSERT OR REPLACE INTO splits VALUES (?,?,?)", (ticker, date, ratio))
    conn.commit()


def by_period(history, cusip):
    rows = history[history["cusip"] == cusip]
    return {r["period"]: r for r in rows.to_dict("records")}


def test_split_reads_as_a_trim_not_a_purchase(conn):
    """Berkshire's Apple stake goes 245M -> 944M shares across the 2020 4:1
    split. Compared raw that is a 285% purchase; in current share terms it is a
    small trim. This is the regression the whole price layer exists for."""
    seed_ticker(conn, AAPL, "AAPL")
    seed_split(conn, "AAPL", "2020-08-31", 4.0)
    add_filing(conn, "2020-06-30", [(AAPL, 245_155_566, 91_500_000_000)])
    add_filing(conn, "2020-09-30", [(AAPL, 944_295_554, 111_700_000_000)])

    rows = by_period(build_history(conn, CIK, with_prices=False), AAPL)

    after = rows["2020-09-30"]
    assert after["action"] == TRIMMED
    assert after["pct_change"] == pytest.approx(-3.7, abs=0.1)
    # Flagged so the UI can explain why the filed share count leapt.
    assert after["split_adjusted"] == 1
    # The filed count is preserved; only the comparison is normalised.
    assert after["shares"] == 944_295_554


def test_position_older_than_the_data_yields_pre_history(conn):
    """A position already on the books in the earliest filing has no observable
    cost. Berkshire's Coca-Cola stake dates to 1988; a figure derived from a
    2013-onward window describes the window, not what was paid."""
    seed_ticker(conn, AAPL, "AAPL")
    for period, price in [("2023-03-31", 100.0), ("2023-06-30", 120.0)]:
        seed_price(conn, "AAPL", period, price)
        add_filing(conn, period, [(AAPL, 1000, 1000 * price)])

    rows = by_period(build_history(conn, CIK), AAPL)

    assert rows["2023-03-31"]["cost_basis_confidence"] == PRE_HISTORY
    assert rows["2023-06-30"]["cost_basis_confidence"] == PRE_HISTORY


def test_position_rebuilt_after_a_full_exit_is_observable(conn):
    """Re-entry is a build we watched start, so it must not inherit the
    unobservable label from the fund's opening snapshot."""
    other = "111111111"
    seed_ticker(conn, AAPL, "AAPL")
    seed_ticker(conn, other, "MSFT")
    prices = {"2023-03-31": 100.0, "2023-06-30": 110.0, "2023-09-30": 120.0}
    for period, price in prices.items():
        seed_price(conn, "AAPL", period, price)
        seed_price(conn, "MSFT", period, price)

    add_filing(conn, "2023-03-31", [(AAPL, 1000, 100_000), (other, 10, 1_000)])
    add_filing(conn, "2023-06-30", [(other, 10, 1_100)])
    add_filing(conn, "2023-09-30", [(AAPL, 500, 60_000), (other, 10, 1_200)])

    rows = by_period(build_history(conn, CIK), AAPL)

    assert rows["2023-06-30"]["action"] == EXITED
    reentry = rows["2023-09-30"]
    assert reentry["action"] == NEW
    assert reentry["quarters_held"] == 1
    assert reentry["cost_basis_confidence"] in {HIGH, MEDIUM}
    assert reentry["est_avg_cost"] == pytest.approx(120.0)


def test_sub_manager_rows_aggregate_before_the_delta(conn):
    """Filers split one position across sub-manager rows. Comparing a fragment
    of this quarter against the whole of the last invents a trade."""
    seed_ticker(conn, AAPL, "AAPL")
    add_filing(conn, "2023-03-31", [(AAPL, 600, 60_000), (AAPL, 400, 40_000)])
    add_filing(conn, "2023-06-30", [(AAPL, 1000, 120_000)])

    rows = by_period(build_history(conn, CIK, with_prices=False), AAPL)

    assert rows["2023-03-31"]["shares"] == 1000
    assert rows["2023-06-30"]["action"] == UNCHANGED
    assert rows["2023-06-30"]["quarters_held"] == 2


def test_selling_leaves_the_average_cost_untouched(conn):
    """13F gives no lot-level detail, so attributing a sell to specific lots
    would be invention. Sells reduce the share count at the existing average."""
    seed_ticker(conn, AAPL, "AAPL")
    seed_price(conn, "AAPL", "2023-03-31", 100.0)
    seed_price(conn, "AAPL", "2023-06-30", 200.0)
    seed_price(conn, "AAPL", "2023-09-30", 300.0)
    add_filing(conn, "2023-03-31", [(AAPL, 10, 1_000)])  # opening snapshot
    add_filing(conn, "2023-06-30", [(AAPL, 1010, 202_000)])  # buy 1000 @ 200
    add_filing(conn, "2023-09-30", [(AAPL, 510, 153_000)])  # sell 500 @ 300

    rows = by_period(build_history(conn, CIK), AAPL)

    assert rows["2023-06-30"]["action"] == ADDED
    assert rows["2023-09-30"]["action"] == TRIMMED
    assert rows["2023-09-30"]["est_avg_cost"] == pytest.approx(
        rows["2023-06-30"]["est_avg_cost"]
    )


def test_superseded_filings_are_excluded(conn):
    """A restatement replaces the original in full; counting both would double
    the position."""
    seed_ticker(conn, AAPL, "AAPL")
    add_filing(conn, "2023-03-31", [(AAPL, 1000, 100_000)])
    add_filing(conn, "2023-03-31", [(AAPL, 700, 70_000)], form="13F-HR/A")
    conn.execute("UPDATE filings SET superseded=1 WHERE form='13F-HR'")
    conn.commit()

    rows = by_period(build_history(conn, CIK, with_prices=False), AAPL)

    assert rows["2023-03-31"]["shares"] == 700
