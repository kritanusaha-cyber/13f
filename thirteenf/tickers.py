"""CUSIP -> ticker resolution via OpenFIGI, cached in SQLite."""

from __future__ import annotations

import datetime as dt
import logging
import re
import sqlite3
import time

import requests

from .config import OPENFIGI_API_KEY, OPENFIGI_BATCH, OPENFIGI_MIN_INTERVAL

log = logging.getLogger(__name__)

MAPPING_URL = "https://api.openfigi.com/v3/mapping"

# US composite listings first; these carry the ticker a user expects to see.
_EXCH_PREFERENCE = ["US", "UN", "UQ", "UW", "UA", "UR", "UP"]


def _headers() -> dict:
    h = {"Content-Type": "application/json"}
    if OPENFIGI_API_KEY:
        h["X-OPENFIGI-APIKEY"] = OPENFIGI_API_KEY
    return h


def _id_type(identifier: str) -> str:
    """Non-US issuers are identified by CINS, which OpenFIGI treats as its own
    identifier type. A CINS looks like a CUSIP but starts with a letter, and
    querying it as ID_CUSIP returns nothing - that is why Chubb (H1467J104)
    silently fails to resolve otherwise."""
    return "ID_CINS" if identifier[:1].isalpha() else "ID_CUSIP"


_CURRENCY_SUFFIX = re.compile(
    r"^([A-Z][A-Z.\-]{0,5})(USD|GBP|EUR|CHF|JPY|CAD|AUD|HKD|SEK|NOK|DKK|SGD)$"
)


def _clean_ticker(ticker: str | None) -> str | None:
    """Strip Bloomberg's currency suffix from composite tickers.

    When an instrument has no US listing, OpenFIGI falls back to a foreign
    venue whose ticker carries a currency code - XOP comes back as 'XOPUSD',
    which no price provider recognises.
    """
    if not ticker:
        return None
    match = _CURRENCY_SUFFIX.match(ticker.strip().upper())
    return match.group(1) if match else ticker.strip().upper()


def _pick(records: list[dict]) -> dict | None:
    """Choose the most representative listing among FIGI matches."""
    if not records:
        return None
    equities = [r for r in records if r.get("marketSector") == "Equity"] or records
    for exch in _EXCH_PREFERENCE:
        for r in equities:
            if r.get("exchCode") == exch and r.get("ticker"):
                return r
    for r in equities:
        if r.get("ticker"):
            return r
    return equities[0]


def resolve_cusips(
    conn: sqlite3.Connection, cusips: list[str], refresh: bool = False
) -> dict[str, str | None]:
    """Map CUSIPs to tickers, consulting the cache first.

    Unresolvable CUSIPs are cached as misses too - a large share of 13F CUSIPs
    are bonds, ADRs or delisted names that OpenFIGI will never resolve, and
    re-querying them every run wastes the free-tier budget.
    """
    wanted = sorted({c.strip().upper() for c in cusips if c and c.strip()})
    if not wanted:
        return {}

    cached: dict[str, str | None] = {}
    if not refresh:
        placeholders = ",".join("?" * len(wanted))
        for row in conn.execute(
            f"SELECT cusip, ticker FROM cusip_map WHERE cusip IN ({placeholders})",
            wanted,
        ):
            cached[row["cusip"]] = row["ticker"]

    todo = [c for c in wanted if c not in cached]
    if not todo:
        return cached

    log.info("resolving %d CUSIPs via OpenFIGI (%d cached)", len(todo), len(cached))
    session = requests.Session()
    now = dt.datetime.now(dt.timezone.utc).isoformat()

    for i in range(0, len(todo), OPENFIGI_BATCH):
        batch = todo[i : i + OPENFIGI_BATCH]
        payload = [{"idType": _id_type(c), "idValue": c} for c in batch]
        results = _post_with_backoff(session, payload)

        rows = []
        for cusip, result in zip(batch, results):
            best = _pick(result.get("data", []) if isinstance(result, dict) else [])
            if best:
                ticker = _clean_ticker(best.get("ticker"))
                rows.append(
                    (
                        cusip,
                        ticker,
                        best.get("compositeFIGI") or best.get("figi"),
                        best.get("name"),
                        best.get("securityType"),
                        best.get("exchCode"),
                        1,
                        now,
                    )
                )
                cached[cusip] = ticker
            else:
                rows.append((cusip, None, None, None, None, None, 0, now))
                cached[cusip] = None

        conn.executemany(
            "INSERT OR REPLACE INTO cusip_map "
            "(cusip,ticker,figi,name,sec_type,exch_code,resolved,checked_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        time.sleep(OPENFIGI_MIN_INTERVAL)

    return cached


def _post_with_backoff(session: requests.Session, payload: list[dict]) -> list[dict]:
    for attempt in range(5):
        try:
            resp = session.post(
                MAPPING_URL, json=payload, headers=_headers(), timeout=30
            )
        except requests.RequestException as exc:
            log.warning("OpenFIGI request error: %s", exc)
            time.sleep(2**attempt)
            continue
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code == 429:
            wait = min(60, OPENFIGI_MIN_INTERVAL * (2 ** (attempt + 1)))
            log.warning("OpenFIGI rate limited, sleeping %.1fs", wait)
            time.sleep(wait)
            continue
        log.warning("OpenFIGI HTTP %s: %s", resp.status_code, resp.text[:200])
        time.sleep(2**attempt)
    # Degrade to "unresolved" rather than aborting an entire ingest run.
    return [{} for _ in payload]
