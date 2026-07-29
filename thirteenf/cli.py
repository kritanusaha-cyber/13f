"""Command line interface."""

from __future__ import annotations

import argparse
import logging
import sys

import pandas as pd

from . import db
from .analytics import (
    build_history,
    compare_funds,
    consensus_holdings,
    long_book_returns,
    master_portfolio,
    performance_summary,
    portfolio_timeline,
)
from .analytics.derivatives import EXPLANATIONS
from .analytics.history import CONFIDENCE_NOTES, latest_period, load_history
from .edgar import EdgarClient
from .ingest import AmbiguousFilerError, ingest_filer, resolve_filer

log = logging.getLogger("thirteenf")


def _show(frame: pd.DataFrame, limit: int | None = None) -> None:
    if frame is None or frame.empty:
        print("  (no rows)")
        return
    if limit:
        frame = frame.head(limit)
    with pd.option_context(
        "display.max_rows", None, "display.width", 250, "display.max_columns", None
    ):
        print(frame.to_string(index=False))


def _resolve_all(conn, client, names: list[str], interactive: bool) -> list:
    filers = []
    for name in names:
        try:
            filers.append(resolve_filer(conn, name, client, interactive=interactive))
        except AmbiguousFilerError as exc:
            print(exc, file=sys.stderr)
            raise SystemExit(2)
    return filers


def cmd_search(args, conn) -> None:
    for m in EdgarClient().resolve_cik(args.query):
        print(f"{m.score:.2f}  {m.cik}  {m.name}")


def cmd_ingest(args, conn) -> None:
    client = EdgarClient()
    for name in args.fund:
        filer = _resolve_all(conn, client, [name], args.interactive)[0]
        print(f"\n== {filer.name} ({filer.cik})")
        stats = ingest_filer(
            conn, filer, client, limit=args.limit, refresh=args.refresh
        )
        print(f"   {stats}")
        if not args.no_analyze:
            history = build_history(conn, filer.cik, refresh_prices=args.refresh)
            print(f"   history rows: {len(history)}")


def cmd_analyze(args, conn) -> None:
    for name in args.fund:
        filer = resolve_filer(conn, name, interactive=args.interactive)
        history = build_history(conn, filer.cik, refresh_prices=args.refresh_prices)
        print(f"{filer.name}: {len(history)} history rows")


def cmd_holdings(args, conn) -> None:
    filer = resolve_filer(conn, args.fund, interactive=args.interactive)
    period = args.period or latest_period(conn, filer.cik)
    history = load_history(conn, filer.cik, period)
    if history.empty:
        print("No history. Run 'thirteenf ingest' first.")
        return

    if not args.include_exited:
        history = history[history["shares"] > 0]
    if not args.options:
        history = history[history["put_call"] == ""]
    if args.action:
        history = history[history["action"] == args.action.upper()]

    total = history["value_usd"].sum()
    print(f"\n{filer.name} - {period}")
    print(f"Reported value: ${total:,.0f} across {len(history)} positions\n")

    cols = [
        "ticker", "issuer", "put_call", "shares", "value_usd", "portfolio_pct",
        "action", "pct_change", "quarters_held", "est_avg_cost",
        "cost_basis_confidence", "est_unrealized_pct",
    ]
    frame = history.sort_values("value_usd", ascending=False)[cols]
    _show(frame.round(2), args.limit)

    flagged = history[history["split_adjusted"] == 1]
    if not flagged.empty:
        print(
            "\nSplit-adjusted this quarter (raw share counts are not comparable): "
            + ", ".join(sorted(str(t) for t in flagged["ticker"].dropna().unique()))
        )
    print(
        "\nest_avg_cost is a VWAP-derived estimate, not a filed figure. "
        "See 'thirteenf notes'."
    )


def cmd_derivatives(args, conn) -> None:
    filer = resolve_filer(conn, args.fund, interactive=args.interactive)
    period = args.period or latest_period(conn, filer.cik)
    history = load_history(conn, filer.cik, period)
    options = history[(history["put_call"] != "") & (history["shares"] > 0)]
    if options.empty:
        print(f"{filer.name} reported no option positions for {period}.")
        return

    print(f"\n{filer.name} - {period} - derivative positions\n")
    frame = options.assign(
        reported_value=options["value_usd"],
        notional_exposure=options["implied_notional"],
    ).sort_values("notional_exposure", ascending=False)
    _show(
        frame[
            [
                "ticker", "issuer", "put_call", "shares", "reported_value",
                "notional_exposure", "notional_ratio", "value_convention",
            ]
        ].round(3)
    )
    print()
    for convention in frame["value_convention"].dropna().unique():
        print(f"  {convention}: {EXPLANATIONS[convention]}")
    print(
        "\n13F discloses no strike or expiry, so a true option fair value "
        "cannot be recomputed. These are signals, not determinations."
    )


def cmd_performance(args, conn) -> None:
    filer = resolve_filer(conn, args.fund, interactive=args.interactive)
    frame = long_book_returns(conn, filer.cik, benchmark=args.benchmark)
    if frame.empty:
        print(f"{filer.name}: not enough filing history to build a return series.")
        return

    print(f"\n{filer.name} - disclosed long book vs {args.benchmark}\n")
    _show(
        frame[
            [
                "period", "window_start", "window_end", "positions_priced",
                "coverage_pct", "fund_return", "benchmark_return",
                "excess_return", "cum_fund", "cum_benchmark", "partial",
                "lapsed",
            ]
        ].round(2),
        args.limit,
    )

    summary = performance_summary(frame)
    print(
        f"\n  {summary['quarters']} quarters  "
        f"{summary['first_window']} to {summary['last_window']}"
    )
    print(
        f"  cumulative {summary['total_return']:.1f}%  "
        f"vs {args.benchmark} {summary['benchmark_total']:.1f}%"
    )
    if summary["annualised"] is not None:
        print(f"  annualised {summary['annualised']:.1f}%")
    print(
        f"  beat benchmark in {summary['hit_rate']:.0f}% of quarters  "
        f"best {summary['best']:.1f}%  worst {summary['worst']:.1f}%"
    )
    print(f"  average price coverage {summary['avg_coverage']:.1f}% of book value")
    if frame["lapsed"].any():
        print(
            f"\n  {int(frame['lapsed'].sum())} window(s) marked lapsed: the fund "
            "stopped filing, so the book is treated as closed one quarter after "
            "its last disclosure rather than held across the gap."
        )
    print(
        "\nEach window opens on the filing date, not the quarter end, so this is "
        "what a reader of the 13F could have replicated. It excludes shorts, "
        "cash, bonds and non-US holdings, and is not the fund's actual return."
    )


def cmd_timeline(args, conn) -> None:
    filer = resolve_filer(conn, args.fund, interactive=args.interactive)
    frame = portfolio_timeline(conn, filer.cik)
    if frame.empty:
        print(f"{filer.name}: no history.")
        return
    print(f"\n{filer.name} - portfolio by quarter\n")
    _show(frame.round(2), args.limit)


def cmd_compare(args, conn) -> None:
    filers = _resolve_all(conn, EdgarClient(), args.fund, args.interactive)
    ciks = [f.cik for f in filers]
    print("\nComparing: " + ", ".join(f.name for f in filers))
    _show(
        compare_funds(conn, ciks, args.period, args.options).round(2), args.limit
    )


def cmd_consensus(args, conn) -> None:
    filers = _resolve_all(conn, EdgarClient(), args.fund, args.interactive)
    ciks = [f.cik for f in filers]
    print(f"\nHeld by at least {args.min_funds} of {len(ciks)} funds\n")
    _show(
        consensus_holdings(
            conn, ciks, args.period, args.min_funds, args.options
        ).round(2),
        args.limit,
    )


def cmd_master(args, conn) -> None:
    filers = _resolve_all(conn, EdgarClient(), args.fund, args.interactive)
    ciks = [f.cik for f in filers]
    print(f"\nMaster portfolio ({args.weighting}-weighted) of {len(ciks)} funds\n")
    _show(
        master_portfolio(
            conn, ciks, args.period, args.weighting, args.options
        ).round(3),
        args.limit,
    )


def cmd_funds(args, conn) -> None:
    rows = conn.execute(
        "SELECT f.cik, f.name, COUNT(fl.id) AS filings, MAX(fl.period) AS latest "
        "FROM filers f LEFT JOIN filings fl ON fl.cik=f.cik GROUP BY f.cik, f.name "
        "ORDER BY f.name"
    ).fetchall()
    if not rows:
        print("No funds tracked yet. Try: thirteenf ingest 'Scion Asset Management'")
        return
    for r in rows:
        print(f"{r['cik']}  {r['name'][:48]:50} {r['filings']:>4} filings  {r['latest']}")


def cmd_notes(args, conn) -> None:
    print(__doc_notes__)


__doc_notes__ = """
Reading the derived columns
===========================

Filed facts:      shares, value_usd, put_call, issuer, cusip, period
Everything else is computed by this tool and can be wrong.

quarters_held     Consecutive quarters with a non-zero position, counted only
                  over quarters the fund actually filed.

action/pct_change Compared against the previous quarter after normalising for
                  stock splits. A split makes share counts incomparable and
                  would otherwise read as a huge buy.

est_avg_cost      Running weighted-average cost. Each quarter's share change is
                  treated as one implied trade priced at that quarter's VWAP.
                  Sells reduce the position at the existing average; 13F carries
                  no lot detail, so lot-level attribution is not attempted.
                  Benchmark: Berkshire's Apple stake estimates at $39.85 against
                  a disclosed $33.96, roughly 17% high.

cost_basis_confidence
""" + "\n".join(
    f"                  {k:<12} {v}" for k, v in CONFIDENCE_NOTES.items()
) + """

Derivatives       Reported value may be the option's fair value or the notional
                  value of the underlying; the filing does not say which. The
                  notional is recomputed independently and compared. Without
                  strike and expiry, no true fair value can be derived.

Structural limits 45-135 day reporting lag; no shorts, cash, or non-13(f)
                  securities; intra-quarter round trips are invisible; XML
                  information tables only exist from Q2 2013 onward.
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="thirteenf", description="Institutional 13F holdings analytics."
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument(
        "-i", "--interactive", action="store_true",
        help="prompt when a fund name matches several filers",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("search", help="find a fund's CIK")
    p.add_argument("query")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("ingest", help="download filings and build analytics")
    p.add_argument("fund", nargs="+")
    p.add_argument("--limit", type=int, help="only the N most recent filings")
    p.add_argument("--refresh", action="store_true", help="re-download everything")
    p.add_argument("--no-analyze", action="store_true")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("analyze", help="recompute derived analytics")
    p.add_argument("fund", nargs="+")
    p.add_argument("--refresh-prices", action="store_true")
    p.set_defaults(func=cmd_analyze)

    p = sub.add_parser("holdings", help="holdings for one fund and quarter")
    p.add_argument("fund")
    p.add_argument("--period")
    p.add_argument("--limit", type=int, default=40)
    p.add_argument("--options", action="store_true", help="include derivatives")
    p.add_argument("--include-exited", action="store_true")
    p.add_argument("--action", help="filter: NEW/ADDED/TRIMMED/EXITED/UNCHANGED")
    p.set_defaults(func=cmd_holdings)

    p = sub.add_parser("derivatives", help="option positions and value convention")
    p.add_argument("fund")
    p.add_argument("--period")
    p.set_defaults(func=cmd_derivatives)

    p = sub.add_parser(
        "performance", help="return series for a fund's disclosed long book"
    )
    p.add_argument("fund")
    p.add_argument("--benchmark", default="SPY")
    p.add_argument("--limit", type=int, default=None)
    p.set_defaults(func=cmd_performance)

    p = sub.add_parser("timeline", help="portfolio size and churn by quarter")
    p.add_argument("fund")
    p.add_argument("--limit", type=int, default=None)
    p.set_defaults(func=cmd_timeline)

    p = sub.add_parser("compare", help="funds side by side")
    p.add_argument("fund", nargs="+")
    p.add_argument("--period")
    p.add_argument("--limit", type=int, default=40)
    p.add_argument("--options", action="store_true")
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser("consensus", help="securities held by several funds")
    p.add_argument("fund", nargs="+")
    p.add_argument("--period")
    p.add_argument("--min-funds", type=int, default=2)
    p.add_argument("--limit", type=int, default=40)
    p.add_argument("--options", action="store_true")
    p.set_defaults(func=cmd_consensus)

    p = sub.add_parser("master", help="weighted union of several funds")
    p.add_argument("fund", nargs="+")
    p.add_argument("--period")
    p.add_argument("--weighting", choices=["value", "equal"], default="value")
    p.add_argument("--limit", type=int, default=40)
    p.add_argument("--options", action="store_true")
    p.set_defaults(func=cmd_master)

    p = sub.add_parser("funds", help="list tracked funds")
    p.set_defaults(func=cmd_funds)

    p = sub.add_parser("notes", help="explain the derived columns and caveats")
    p.set_defaults(func=cmd_notes)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(message)s",
    )
    conn = db.connect()
    try:
        args.func(args, conn)
    except AmbiguousFilerError as exc:
        print(exc, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
