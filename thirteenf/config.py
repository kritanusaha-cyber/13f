"""Runtime configuration."""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("THIRTEENF_DATA_DIR", PROJECT_ROOT / "data"))
DB_PATH = Path(os.environ.get("THIRTEENF_DB", DATA_DIR / "thirteenf.db"))

# SEC requires a descriptive User-Agent with contact info on every request.
# Requests without one get 403'd, and abusive clients get IP-banned.
SEC_USER_AGENT = os.environ.get(
    "SEC_USER_AGENT", "thirteenf-analytics (contact: ks2484@cornell.edu)"
)

# SEC's published ceiling is 10 requests/second. Stay under it.
SEC_MAX_REQUESTS_PER_SEC = float(os.environ.get("SEC_MAX_RPS", "7"))

# OpenFIGI without an API key allows 25 requests/minute, 10 jobs per request.
# With a key: 25 requests per 6 seconds, 100 jobs per request.
OPENFIGI_API_KEY = os.environ.get("OPENFIGI_API_KEY") or None
OPENFIGI_BATCH = 100 if OPENFIGI_API_KEY else 10
OPENFIGI_MIN_INTERVAL = 0.25 if OPENFIGI_API_KEY else 2.5

# Form 13F value-unit change: for filings covering periods on/after 2023-01-01
# the VALUE column is reported in whole dollars. Before that it was thousands.
VALUE_IN_DOLLARS_FROM = "2023-01-01"

DATA_DIR.mkdir(parents=True, exist_ok=True)
