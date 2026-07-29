"""Amendment semantics.

A 13F-HR/A means two different things depending on its amendment type, and the
filing itself is the only place that distinction is recorded.
"""

from thirteenf.ingest import _mark_superseded

CIK = "0001000000"
PERIOD = "2023-12-31"


def add_filing(conn, accession, form, filed_date, amendment_type=None, period=PERIOD):
    conn.execute("INSERT OR IGNORE INTO filers (cik,name) VALUES (?,?)", (CIK, "TEST"))
    conn.execute(
        "INSERT INTO filings (cik,accession,form,period,filed_date,is_amendment,"
        "amendment_type,value_units,superseded,info_table_url) "
        "VALUES (?,?,?,?,?,?,?,'dollars',0,NULL)",
        (
            CIK,
            accession,
            form,
            period,
            filed_date,
            int(form.endswith("/A")),
            amendment_type,
        ),
    )
    conn.commit()


def superseded(conn):
    return {
        r["accession"]: r["superseded"]
        for r in conn.execute("SELECT accession, superseded FROM filings")
    }


def test_restatement_supersedes_the_original(conn):
    """A RESTATEMENT reports the complete holdings for the period and replaces
    what came before."""
    add_filing(conn, "orig", "13F-HR", "2024-02-14")
    add_filing(conn, "amend", "13F-HR/A", "2024-03-01", "RESTATEMENT")

    _mark_superseded(conn, CIK)

    assert superseded(conn) == {"orig": 1, "amend": 0}


def test_new_holdings_amendment_keeps_the_original(conn):
    """A NEW HOLDINGS amendment only adds rows, so dropping the original would
    delete most of the portfolio."""
    add_filing(conn, "orig", "13F-HR", "2024-02-14")
    add_filing(conn, "amend", "13F-HR/A", "2024-03-01", "NEW HOLDINGS")

    _mark_superseded(conn, CIK)

    assert superseded(conn) == {"orig": 0, "amend": 0}


def test_latest_restatement_wins(conn):
    add_filing(conn, "orig", "13F-HR", "2024-02-14")
    add_filing(conn, "amend1", "13F-HR/A", "2024-03-01", "RESTATEMENT")
    add_filing(conn, "amend2", "13F-HR/A", "2024-04-01", "RESTATEMENT")

    _mark_superseded(conn, CIK)

    assert superseded(conn) == {"orig": 1, "amend1": 1, "amend2": 0}


def test_other_periods_are_unaffected(conn):
    add_filing(conn, "q4", "13F-HR", "2024-02-14")
    add_filing(conn, "q4a", "13F-HR/A", "2024-03-01", "RESTATEMENT")
    add_filing(conn, "q3", "13F-HR", "2023-11-14", period="2023-09-30")

    _mark_superseded(conn, CIK)

    assert superseded(conn)["q3"] == 0


def test_rerun_is_idempotent(conn):
    """Re-ingesting recomputes the flag from scratch, so a filing that stopped
    being superseded gets cleared rather than staying stale."""
    add_filing(conn, "orig", "13F-HR", "2024-02-14")
    add_filing(conn, "amend", "13F-HR/A", "2024-03-01", "NEW HOLDINGS")
    conn.execute("UPDATE filings SET superseded=1 WHERE accession='orig'")

    _mark_superseded(conn, CIK)

    assert superseded(conn) == {"orig": 0, "amend": 0}
