# 13F analytics

A local tool for tracking what institutional investors hold, and how those
holdings change over time.

Form 13F tells you a fund's shares and dollar value per position, once a
quarter, up to 135 days late. It does not tell you what changed, how long a
position has been held, what was paid for it, or whether an option line is
quoted at fair value or at notional exposure. This tool derives those things
and — the part that matters — keeps the derived figures visibly separate from
the filed ones.

## What is filed vs. what is derived

| Filed by the fund | Derived by this tool |
| --- | --- |
| `shares`, `value`, `put/call`, `issuer`, `cusip`, `period` | quarters held, position action (new/added/trimmed/exited), % change, split adjustment, estimated cost basis, estimated unrealized %, implied option notional, value convention |

Every derived column can be wrong. The estimated cost basis carries a
confidence label on every row, and the derivatives view never merges the filed
value and the computed notional into a single column. `thirteenf notes` prints
the full explanation of each derived field.

## Quickstart

```bash
uv venv --python 3.12
uv pip install -e .

# SEC requires a descriptive User-Agent with real contact info.
export SEC_USER_AGENT="your-project (contact: you@example.com)"

thirteenf ingest "Berkshire Hathaway"          # download + analyse
thirteenf holdings "Berkshire Hathaway" --limit 20
thirteenf derivatives "Scion Asset Management"
thirteenf master "Berkshire Hathaway" "Scion Asset Management" --weighting equal
thirteenf notes                                 # what each derived column means

streamlit run app.py                            # browser UI
```

Ingestion is incremental: rerunning only fetches filings that aren't stored.
`--refresh` re-downloads everything. Data lands in `data/thirteenf.db`
(SQLite), which is gitignored and fully rebuildable from EDGAR.

If a fund name matches several filers, the tool refuses to guess and prints the
candidates with their CIKs. Pass the CIK, or use `-i` to pick interactively.

## Sources

- **SEC EDGAR** — filings and information tables. Free, no key. Rate-limited to
  7 req/s against the SEC's published ceiling of 10.
- **OpenFIGI** — CUSIP/CINS to ticker. Free tier works; set `OPENFIGI_API_KEY`
  for a higher rate limit.
- **yfinance** — quarterly price statistics and split history.

## Known limitations

**Structural — inherent to Form 13F, no fix possible**

- 45–135 day reporting lag. Every holding shown is already stale.
- Long US equity positions only. No shorts, cash, bonds, foreign-listed shares,
  or anything else outside the 13(f) securities list.
- Intra-quarter round trips are invisible. A position bought and sold inside
  one quarter never appears.
- Options carry no strike and no expiry, so a true fair value cannot be
  recomputed from the filing.
- Confidential treatment requests let filers omit positions entirely.

**Of this implementation**

- **Pre-2013 filings are skipped.** XML information tables were only mandated
  from Q2 2013; earlier filings carry free-text tables whose layout differs per
  filer. For Berkshire that means 150 of 210 filings are not parsed.
- **CUSIP resolution is incomplete** — about 82% by count, but ~96% by value.
  The misses are mostly delisted or merged names. Unresolved positions still
  appear, keyed by CUSIP, but get no price-derived columns.
- **Cost basis runs high.** Berkshire's Apple stake estimates at **$39.85**
  against a disclosed **$33.96** — roughly 17% high, and the estimated band
  does not fully cover the true figure. The estimate treats each quarter's net
  share change as a single trade at that quarter's VWAP, which smooths away
  timing within the quarter.
- **Positions acquired outside the open market inflate the estimate further.**
  Berkshire's Bank of America stake came largely from exercising warrants at a
  fixed strike, not from buying at market. The model has no way to know that
  and prices the increase at market VWAP.
- **Positions older than the data window return `PRE_HISTORY`, not a number.**
  Berkshire's Coca-Cola stake dates to 1988; any figure derived from a
  2013-onward window would describe the window, not the cost.
- **Value units are inferred, not trusted.** The SEC moved the value column
  from thousands to whole dollars for periods on or after 2023-01-01, but
  filers deviate in both directions — Scion filed Q4 2022 in whole dollars, a
  quarter early. Units are decided by scoring both readings for share-price
  plausibility, which is a heuristic and can be wrong on filings with very few
  positions.
- **Amendments.** A `RESTATEMENT` amendment supersedes the original filing; a
  `NEW HOLDINGS` amendment adds to it. The distinction is read from the filing
  header, and a filer that mislabels one will be aggregated wrongly.
- The option value-convention classifier compares reported value against an
  independently computed notional. A ratio far from both 1.0 and ~0 can equally
  mean the filer wrote down the wrong CUSIP.

## Tests

```bash
pytest
```

Offline and deterministic — fixtures and an in-memory database, no network. The
suite exists mainly to pin the four bugs found by checking output against known
facts: value-unit inference, split adjustment, cost-basis honesty for
pre-history positions, and CINS identifier handling.
