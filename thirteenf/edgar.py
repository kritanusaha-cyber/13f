"""SEC EDGAR client: CIK resolution, 13F filing discovery, info-table parsing."""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from difflib import SequenceMatcher

import requests
from lxml import etree

from .config import SEC_MAX_REQUESTS_PER_SEC, SEC_USER_AGENT, VALUE_IN_DOLLARS_FROM

log = logging.getLogger(__name__)

SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik}.json"
SUBMISSIONS_PAGE = "https://data.sec.gov/submissions/{name}"
FULLTEXT = "https://efts.sec.gov/LATEST/search-index"
BROWSE = "https://www.sec.gov/cgi-bin/browse-edgar"
ARCHIVE_DIR = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}"

THIRTEEN_F_FORMS = {"13F-HR", "13F-HR/A"}


class RateLimiter:
    """Blocking rate limiter shared across all SEC requests."""

    def __init__(self, rps: float):
        self._min_interval = 1.0 / rps
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self) -> None:
        with self._lock:
            delta = time.monotonic() - self._last
            if delta < self._min_interval:
                time.sleep(self._min_interval - delta)
            self._last = time.monotonic()


_limiter = RateLimiter(SEC_MAX_REQUESTS_PER_SEC)


class EdgarError(RuntimeError):
    pass


class EdgarClient:
    def __init__(self, user_agent: str = SEC_USER_AGENT, timeout: int = 30):
        self.session = requests.Session()
        self.session.headers.update(
            {"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"}
        )
        self.timeout = timeout

    def _get(self, url: str, **kwargs) -> requests.Response:
        last_exc = None
        for attempt in range(4):
            _limiter.wait()
            try:
                resp = self.session.get(url, timeout=self.timeout, **kwargs)
            except requests.RequestException as exc:
                last_exc = exc
                time.sleep(2**attempt)
                continue
            if resp.status_code == 200:
                return resp
            # 403 from SEC usually means throttling or a bad User-Agent.
            if resp.status_code in (403, 429, 500, 502, 503, 504):
                last_exc = EdgarError(f"{resp.status_code} for {url}")
                time.sleep(2**attempt)
                continue
            raise EdgarError(f"HTTP {resp.status_code} for {url}")
        raise EdgarError(f"failed after retries: {url} ({last_exc})")

    # ---------------------------------------------------------------- CIK

    def resolve_cik(self, query: str, limit: int = 10) -> list[FilerMatch]:
        """Find 13F filers matching a fund name.

        Brand names rarely equal registered filer names ("Scion" ->
        "Scion Asset Management, LLC"), so results are fuzzy-ranked rather than
        assumed unique. Caller decides whether to auto-accept.
        """
        query = query.strip()
        if re.fullmatch(r"\d{1,10}", query):
            cik = query.zfill(10)
            name = self.company_name(cik)
            return [FilerMatch(cik=cik, name=name, score=1.0, source="cik")]

        found: dict[str, str] = {}
        for fn in (self._search_fulltext, self._search_browse):
            try:
                found.update(fn(query))
            except Exception as exc:  # one source failing shouldn't kill lookup
                log.warning("CIK lookup via %s failed: %s", fn.__name__, exc)
            if len(found) >= limit:
                break

        matches = [
            FilerMatch(cik=cik, name=name, score=_similarity(query, name))
            for cik, name in found.items()
        ]
        matches.sort(key=lambda m: m.score, reverse=True)
        return matches[:limit]

    def _search_fulltext(self, query: str) -> dict[str, str]:
        """EDGAR full-text search. Returns display names with CIKs attached."""
        resp = self._get(
            FULLTEXT, params={"q": f'"{query}"', "forms": "13F-HR"}
        )
        hits = resp.json().get("hits", {}).get("hits", [])
        out: dict[str, str] = {}
        for hit in hits:
            for display in hit.get("_source", {}).get("display_names", []):
                m = re.match(r"^(.*?)\s*\(CIK (\d{10})\)$", display.strip())
                if m:
                    out[m.group(2)] = m.group(1).strip()
        return out

    def _search_browse(self, query: str) -> dict[str, str]:
        """Company-name browse. Its atom output mangles company names, so we
        take only the CIKs from it and resolve names via the submissions API."""
        resp = self._get(
            BROWSE,
            params={
                "action": "getcompany",
                "company": query,
                "type": "13F-HR",
                "dateb": "",
                "owner": "include",
                "count": "10",
                "output": "atom",
            },
        )
        ciks = re.findall(r"<cik>(\d{10})</cik>", resp.text)
        out: dict[str, str] = {}
        for cik in dict.fromkeys(ciks):
            try:
                out[cik] = self.company_name(cik)
            except EdgarError:
                continue
        return out

    def company_name(self, cik: str) -> str:
        return self._submissions(cik).get("name", "")

    def _submissions(self, cik: str) -> dict:
        return self._get(SUBMISSIONS.format(cik=cik.zfill(10))).json()

    # ------------------------------------------------------------- filings

    def list_13f_filings(self, cik: str) -> list[FilingRef]:
        """All 13F-HR and 13F-HR/A filings for a CIK, oldest first.

        The submissions API keeps only recent filings inline; older ones live in
        paginated side files, which prolific filers (and any fund older than a
        few years) will have.
        """
        cik = cik.zfill(10)
        data = self._submissions(cik)
        rows = list(_iter_filing_rows(data.get("filings", {}).get("recent", {})))
        for page in data.get("filings", {}).get("files", []):
            extra = self._get(SUBMISSIONS_PAGE.format(name=page["name"])).json()
            rows.extend(_iter_filing_rows(extra))

        out = []
        for row in rows:
            if row.get("form") not in THIRTEEN_F_FORMS:
                continue
            period = row.get("reportDate") or ""
            if not period:
                continue
            acc = row["accessionNumber"]
            out.append(
                FilingRef(
                    cik=cik,
                    accession=acc,
                    form=row["form"],
                    period=period,
                    filed_date=row.get("filingDate", ""),
                    is_amendment=row["form"].endswith("/A"),
                )
            )
        out.sort(key=lambda f: (f.period, f.filed_date))
        return out

    def find_info_table_url(self, cik: str, accession: str) -> str | None:
        """Locate the information-table XML inside a filing directory.

        Filers name it arbitrarily (53405.xml, form13fInfoTable.xml, ...), so we
        rule out the cover page and confirm by root element.
        """
        acc = accession.replace("-", "")
        base = ARCHIVE_DIR.format(cik=str(int(cik)), acc=acc)
        index = self._get(f"{base}/index.json").json()
        items = [i["name"] for i in index.get("directory", {}).get("item", [])]

        candidates = [
            n
            for n in items
            if n.lower().endswith(".xml") and n.lower() != "primary_doc.xml"
        ]
        # Obvious names first to avoid downloading junk.
        candidates.sort(key=lambda n: 0 if "info" in n.lower() else 1)
        for name in candidates:
            url = f"{base}/{name}"
            try:
                content = self._get(url).content
            except EdgarError:
                continue
            if _root_localname(content) == "informationTable":
                return url
        return None

    def fetch_info_table(self, url: str) -> list[dict]:
        return parse_info_table(self._get(url).content)

    def fetch_amendment_type(self, cik: str, accession: str) -> str | None:
        """Read amendmentType from the cover page of a 13F-HR/A.

        RESTATEMENT replaces the original holdings wholesale; NEW HOLDINGS is
        additive. Treating the two the same silently corrupts every downstream
        delta.
        """
        acc = accession.replace("-", "")
        base = ARCHIVE_DIR.format(cik=str(int(cik)), acc=acc)
        try:
            content = self._get(f"{base}/primary_doc.xml").content
        except EdgarError:
            return None
        root = etree.fromstring(content)
        for el in root.iter():
            if etree.QName(el).localname == "amendmentType" and el.text:
                return el.text.strip().upper()
        return None


# -------------------------------------------------------------- parsing


def _root_localname(content: bytes) -> str | None:
    try:
        root = etree.fromstring(content)
    except etree.XMLSyntaxError:
        try:
            parser = etree.XMLParser(recover=True)
            root = etree.fromstring(content, parser=parser)
        except Exception:
            return None
    if root is None:
        return None
    return etree.QName(root).localname


def _text(el) -> str | None:
    return el.text.strip() if el is not None and el.text else None


def _num(value: str | None) -> float:
    if value is None:
        return 0.0
    cleaned = re.sub(r"[,$\s]", "", value)
    if not cleaned or cleaned in {"-", "."}:
        return 0.0
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def parse_info_table(content: bytes) -> list[dict]:
    """Parse a 13F information table into raw holding dicts.

    Namespace-agnostic: the thirteenf namespace URI has changed across schema
    versions and some filers omit it entirely.
    """
    parser = etree.XMLParser(recover=True, huge_tree=True)
    root = etree.fromstring(content, parser=parser)
    if root is None:
        return []

    rows = []
    for node in root.iter():
        if etree.QName(node).localname != "infoTable":
            continue
        f: dict[str, object] = {}
        for child in node.iter():
            tag = etree.QName(child).localname
            if tag == "infoTable":
                continue
            f.setdefault(tag, _text(child))

        cusip = (f.get("cusip") or "").strip().upper()
        if not cusip:
            continue
        put_call = (f.get("putCall") or "").strip().upper() or None
        if put_call not in (None, "PUT", "CALL"):
            put_call = put_call[:4] if put_call.startswith("PUT") else "CALL"

        rows.append(
            {
                "cusip": cusip.zfill(9)[:9] if len(cusip) < 9 else cusip[:9],
                "issuer": f.get("nameOfIssuer"),
                "title_class": f.get("titleOfClass"),
                "value_raw": _num(f.get("value")),
                "shares": _num(f.get("sshPrnamt")),
                "share_type": (f.get("sshPrnamtType") or "SH").strip().upper(),
                "put_call": put_call,
                "discretion": f.get("investmentDiscretion"),
                "other_mgr": f.get("otherManager"),
                "vote_sole": _num(f.get("Sole")),
                "vote_shared": _num(f.get("Shared")),
                "vote_none": _num(f.get("None")),
            }
        )
    return rows


def value_units_for(period: str, rows: list[dict] | None = None) -> str:
    """Decide whether a filing's VALUE column is dollars or thousands.

    Form 13F switched from thousands to whole dollars for periods on/after
    2023-01-01. Some filers got the transition wrong in both directions, so the
    date rule is sanity-checked against implied price per share: an implied
    price of $0.04 means the filer used thousands regardless of the date.
    """
    by_date = "dollars" if period >= VALUE_IN_DOLLARS_FROM else "thousands"
    if not rows:
        return by_date

    implied = [
        r["value_raw"] / r["shares"]
        for r in rows
        if r.get("share_type") == "SH"
        and not r.get("put_call")
        and r.get("shares", 0) > 0
        and r.get("value_raw", 0) > 0
    ]
    if len(implied) < 5:
        return by_date

    implied.sort()
    median = implied[len(implied) // 2]

    # The two readings differ by exactly 1000x, so score each against the range
    # real share prices actually occupy and take the clear winner. Simple
    # thresholds don't work here: the plausible bands for the two conventions
    # overlap, and picking a single cutoff misreads one side or the other.
    as_dollars = _price_plausibility(median)
    as_thousands = _price_plausibility(median * 1000.0)
    if as_dollars > as_thousands:
        detected = "dollars"
    elif as_thousands > as_dollars:
        detected = "thousands"
    else:
        return by_date

    if detected != by_date:
        log.warning(
            "period %s: value units look like %s (median implied price %.4f) "
            "but the filing date implies %s - trusting the data",
            period,
            detected,
            median,
            by_date,
        )
    return detected


def _price_plausibility(price: float) -> float:
    """How believable a number is as a US share price."""
    if price <= 0:
        return 0.0
    if 1.0 <= price <= 2_000.0:
        return 1.0
    if 0.2 <= price < 1.0 or 2_000.0 < price <= 30_000.0:
        return 0.6
    if 0.02 <= price < 0.2 or 30_000.0 < price <= 700_000.0:
        return 0.2
    return 0.0


def _similarity(query: str, name: str) -> float:
    q, n = query.lower().strip(), name.lower().strip()
    if q == n:
        return 1.0
    base = SequenceMatcher(None, q, n).ratio()
    # Reward prefix/substring matches: "scion" should rank
    # "Scion Asset Management, LLC" highly despite the length gap.
    if n.startswith(q):
        base = max(base, 0.95)
    elif q in n:
        base = max(base, 0.85)
    q_tokens, n_tokens = set(q.split()), set(n.split())
    if q_tokens and q_tokens <= n_tokens:
        base = max(base, 0.80)
    return base


def _iter_filing_rows(block: dict):
    if not block:
        return
    keys = list(block.keys())
    if not keys:
        return
    for i in range(len(block[keys[0]])):
        yield {k: block[k][i] for k in keys}


@dataclass
class FilerMatch:
    cik: str
    name: str
    score: float
    source: str = "search"


@dataclass
class FilingRef:
    cik: str
    accession: str
    form: str
    period: str
    filed_date: str
    is_amendment: bool = False
    amendment_type: str | None = None
    info_table_url: str | None = None
    rows: list[dict] = field(default_factory=list)


__all__ = [
    "EdgarClient",
    "EdgarError",
    "FilerMatch",
    "FilingRef",
    "parse_info_table",
    "value_units_for",
]
