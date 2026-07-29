"""Ingestion: fund name -> CIK -> filings -> holdings rows in SQLite."""

from __future__ import annotations

import datetime as dt
import logging
import sqlite3

from .edgar import EdgarClient, FilerMatch, value_units_for
from .tickers import resolve_cusips

log = logging.getLogger(__name__)

AUTO_ACCEPT_SCORE = 0.90

# The SEC only began requiring XML information tables with Q2 2013 filings.
XML_ERA_FROM = "2013-04-01"


class AmbiguousFilerError(RuntimeError):
    def __init__(self, query: str, matches: list[FilerMatch]):
        self.query = query
        self.matches = matches
        listing = "\n".join(f"  {m.score:.2f}  {m.cik}  {m.name}" for m in matches)
        super().__init__(
            f"'{query}' matched several 13F filers - re-run with the CIK:\n{listing}"
        )


def resolve_filer(
    conn: sqlite3.Connection,
    query: str,
    client: EdgarClient | None = None,
    interactive: bool = False,
) -> FilerMatch:
    """Resolve a fund name to a single filer, recording the query as an alias."""
    client = client or EdgarClient()

    row = conn.execute(
        "SELECT f.cik, f.name FROM filers f JOIN filer_aliases a ON a.cik=f.cik "
        "WHERE lower(a.alias)=lower(?)",
        (query.strip(),),
    ).fetchone()
    if row:
        return FilerMatch(cik=row["cik"], name=row["name"], score=1.0, source="cache")

    matches = client.resolve_cik(query)
    if not matches:
        raise RuntimeError(f"no 13F filer found for '{query}'")

    best = matches[0]
    runner_up = matches[1].score if len(matches) > 1 else 0.0
    ambiguous = best.score < AUTO_ACCEPT_SCORE or (
        len(matches) > 1 and abs(best.score - runner_up) < 1e-9
    )

    if ambiguous:
        if not interactive:
            raise AmbiguousFilerError(query, matches[:8])
        best = _prompt(query, matches[:8])

    _save_filer(conn, best, alias=query)
    return best


def _prompt(query: str, matches: list[FilerMatch]) -> FilerMatch:
    print(f"\nMultiple 13F filers match '{query}':")
    for i, m in enumerate(matches, 1):
        print(f"  [{i}] {m.cik}  {m.name}   (score {m.score:.2f})")
    while True:
        choice = input("Select a number (or 'q' to abort): ").strip()
        if choice.lower() in {"q", "quit", ""}:
            raise SystemExit("aborted")
        if choice.isdigit() and 1 <= int(choice) <= len(matches):
            return matches[int(choice) - 1]
        print("  invalid selection")


def _save_filer(conn: sqlite3.Connection, filer: FilerMatch, alias: str | None) -> None:
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO filers (cik,name,first_seen) VALUES (?,?,?) "
        "ON CONFLICT(cik) DO UPDATE SET name=excluded.name",
        (filer.cik, filer.name, now),
    )
    aliases = {filer.name}
    if alias:
        aliases.add(alias.strip())
    conn.executemany(
        "INSERT OR IGNORE INTO filer_aliases (cik,alias) VALUES (?,?)",
        [(filer.cik, a) for a in aliases if a],
    )
    conn.commit()


def ingest_filer(
    conn: sqlite3.Connection,
    filer: FilerMatch,
    client: EdgarClient | None = None,
    limit: int | None = None,
    refresh: bool = False,
    resolve_tickers: bool = True,
) -> dict:
    """Pull every 13F filing for a filer that isn't already stored."""
    client = client or EdgarClient()
    _save_filer(conn, filer, alias=None)

    filings = client.list_13f_filings(filer.cik)
    if limit:
        filings = filings[-limit:]

    known = {
        r["accession"]
        for r in conn.execute(
            "SELECT accession FROM filings WHERE cik=?", (filer.cik,)
        )
    }
    todo = filings if refresh else [f for f in filings if f.accession not in known]

    stats = {
        "filings_seen": len(filings),
        "ingested": 0,
        "holdings": 0,
        "skipped": 0,
        "pre_xml": 0,
    }
    if not todo:
        log.info("%s: already up to date (%d filings)", filer.name, len(filings))
        _mark_superseded(conn, filer.cik)
        return stats

    for ref in todo:
        try:
            url = client.find_info_table_url(ref.cik, ref.accession)
            if not url:
                # XML information tables were only mandated from Q2 2013.
                # Earlier filings carry a free-text table whose layout differs
                # per filer and is not parsed here.
                if ref.period < XML_ERA_FROM:
                    log.debug(
                        "%s %s: pre-XML text filing, skipped",
                        ref.period,
                        ref.accession,
                    )
                    stats["pre_xml"] += 1
                else:
                    log.warning(
                        "%s %s: no information table", ref.period, ref.accession
                    )
                    stats["skipped"] += 1
                continue
            rows = client.fetch_info_table(url)
            if not rows:
                stats["skipped"] += 1
                continue

            units = value_units_for(ref.period, rows)
            multiplier = 1000.0 if units == "thousands" else 1.0
            amendment_type = (
                client.fetch_amendment_type(ref.cik, ref.accession)
                if ref.is_amendment
                else None
            )

            cur = conn.execute(
                "INSERT OR REPLACE INTO filings "
                "(cik,accession,form,period,filed_date,is_amendment,amendment_type,"
                "value_units,superseded,info_table_url) VALUES (?,?,?,?,?,?,?,?,0,?)",
                (
                    ref.cik,
                    ref.accession,
                    ref.form,
                    ref.period,
                    ref.filed_date,
                    int(ref.is_amendment),
                    amendment_type,
                    units,
                    url,
                ),
            )
            filing_id = cur.lastrowid
            conn.execute("DELETE FROM holdings WHERE filing_id=?", (filing_id,))
            conn.executemany(
                "INSERT INTO holdings (filing_id,cusip,issuer,title_class,value_usd,"
                "shares,share_type,put_call,discretion,other_mgr,vote_sole,"
                "vote_shared,vote_none) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        filing_id,
                        r["cusip"],
                        r["issuer"],
                        r["title_class"],
                        r["value_raw"] * multiplier,
                        r["shares"],
                        r["share_type"],
                        r["put_call"],
                        r["discretion"],
                        r["other_mgr"],
                        r["vote_sole"],
                        r["vote_shared"],
                        r["vote_none"],
                    )
                    for r in rows
                ],
            )
            conn.commit()
            stats["ingested"] += 1
            stats["holdings"] += len(rows)
            log.info(
                "%s %s: %d rows (%s)", ref.period, ref.form, len(rows), units
            )
        except Exception as exc:
            log.error("failed %s %s: %s", ref.period, ref.accession, exc)
            stats["skipped"] += 1

    _mark_superseded(conn, filer.cik)
    conn.execute(
        "UPDATE filers SET last_refreshed=? WHERE cik=?",
        (dt.datetime.now(dt.timezone.utc).isoformat(), filer.cik),
    )
    conn.commit()

    if resolve_tickers:
        cusips = [
            r["cusip"]
            for r in conn.execute(
                "SELECT DISTINCT h.cusip FROM holdings h "
                "JOIN filings f ON f.id=h.filing_id WHERE f.cik=?",
                (filer.cik,),
            )
        ]
        resolve_cusips(conn, cusips)

    return stats


def _mark_superseded(conn: sqlite3.Connection, cik: str) -> None:
    """Flag filings replaced by a restatement.

    A 13F-HR/A of type RESTATEMENT reports the complete holdings for the period
    and replaces what came before. A NEW HOLDINGS amendment only adds rows, so
    the original must be kept. Collapsing the two cases double-counts positions.
    """
    conn.execute("UPDATE filings SET superseded=0 WHERE cik=?", (cik,))
    periods = [
        r["period"]
        for r in conn.execute(
            "SELECT DISTINCT period FROM filings WHERE cik=?", (cik,)
        )
    ]
    for period in periods:
        rows = list(
            conn.execute(
                "SELECT id, filed_date, is_amendment, amendment_type FROM filings "
                "WHERE cik=? AND period=? ORDER BY filed_date, id",
                (cik, period),
            )
        )
        restatements = [
            r
            for r in rows
            if r["is_amendment"] and (r["amendment_type"] or "").startswith("RESTAT")
        ]
        if not restatements:
            continue
        latest = restatements[-1]
        for r in rows:
            if r["id"] != latest["id"]:
                conn.execute(
                    "UPDATE filings SET superseded=1 WHERE id=?", (r["id"],)
                )
    conn.commit()
