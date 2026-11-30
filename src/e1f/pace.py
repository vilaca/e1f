#!/usr/bin/env python
"""e1f pace — how far behind (or ahead) this month's (or week's) deposits are (ADR-0063).

A deposit is the cash a BUY / SAVINGS_PLAN row put in (shares × price + fee, EUR as
the broker charged). The reference is the mean of the previous full periods — calendar
months, or ISO weeks (Monday to Sunday) with ``--by week`` — counted from the first
period with a deposit (a period with no buy counts as 0, so a skipped one lowers the
reference). Behind = reference − deposited so far this period; negative means ahead.
``--target`` replaces the reference with a fixed amount per period.

Usage:
    e1f pace
    e1f pace --months 3
    e1f pace --target 1500
    e1f pace --as-of 2026-10-15
    e1f pace --by week
    e1f pace --by week --weeks 4 --target 350
"""

import argparse
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from e1f.common import DEFAULT_DB, Status, load_trades

_BUY_SIDES = frozenset({"BUY", "SAVINGS_PLAN"})
DEFAULT_LOOKBACK = 6  # previous full months (--by month)
DEFAULT_WEEK_LOOKBACK = 26  # previous full ISO weeks (--by week): ~6 months
BY_MONTH = "month"
BY_WEEK = "week"

REASON_NO_HISTORY = "NO_PREVIOUS_PERIODS"
REASON_SHORT_HISTORY = "SHORT_HISTORY"


@dataclass(frozen=True)
class PaceResult:
    """Typed outcome of one pace run (EUR)."""

    status: Status
    reason: str | None
    period: str  # the as-of period: YYYY-MM, or YYYY-Www with by="week"
    deposited: float  # Σ deposits in the as-of period, up to the as-of day
    reference: float | None  # per-period reference; None when UNAVAILABLE
    behind: float | None  # reference − deposited; negative = ahead
    periods_requested: int
    periods_used: int  # previous periods actually in the mean (0 with --target)
    previous: tuple[tuple[str, float], ...]  # (period key, EUR) of the periods in the mean
    target_given: bool
    year_total: float = 0.0  # Σ deposits from Jan 1 of the as-of year to the as-of day
    # Mean of the previous periods plus the as-of period so far (reference only; the
    # partial current period pulls it down until the period is complete). None with
    # --target or when the pace is unavailable.
    mean_with_current: float | None = None
    by: str = BY_MONTH


def _month_key(day: str) -> str:
    return day[:7]


def _shift_month(key: str, delta: int) -> str:
    year, month = int(key[:4]), int(key[5:7])
    index = year * 12 + (month - 1) + delta
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def _week_key(day: str) -> str:
    year, week, _weekday = date.fromisoformat(day[:10]).isocalendar()
    return f"{year:04d}-W{week:02d}"


def _week_start(key: str) -> date:
    return date.fromisocalendar(int(key[:4]), int(key[6:8]), 1)


def _shift_week(key: str, delta: int) -> str:
    return _week_key((_week_start(key) + timedelta(weeks=delta)).isoformat())


def _period_key(day: str, by: str) -> str:
    return _week_key(day) if by == BY_WEEK else _month_key(day)


def _shift_period(key: str, delta: int, by: str) -> str:
    return _shift_week(key, delta) if by == BY_WEEK else _shift_month(key, delta)


def load_deposits(db_path: str, as_of: str) -> list[tuple[str, float]]:
    """``(YYYY-MM-DD, EUR)`` of each BUY / SAVINGS_PLAN row on or before ``as_of``."""
    deposits: list[tuple[str, float]] = []
    for _broker, dt, _isin, side, shares, price, fee in load_trades(db_path):
        day = str(dt)[:10]
        if side not in _BUY_SIDES or day > as_of or (shares or 0.0) <= 0.0:
            continue
        deposits.append((day, (shares or 0.0) * (price or 0.0) + (fee or 0.0)))
    return deposits


def aggregate(deposits: list[tuple[str, float]], by: str = BY_MONTH) -> dict[str, float]:
    """EUR deposited per period key (``YYYY-MM`` months or ``YYYY-Www`` ISO weeks)."""
    totals: dict[str, float] = {}
    for day, amount in deposits:
        key = _period_key(day, by)
        totals[key] = totals.get(key, 0.0) + amount
    return totals


def year_to_date(deposits: list[tuple[str, float]], as_of: str) -> float:
    """Σ deposits from 1 January of the as-of year to the as-of day (calendar year)."""
    return sum(amount for day, amount in deposits if day[:4] == as_of[:4])


def compute_pace(
    totals: dict[str, float],
    as_of: str,
    *,
    periods: int | None = None,
    target: float | None = None,
    by: str = BY_MONTH,
    year_total: float | None = None,
) -> PaceResult:
    """Pace of the as-of period against the previous ``periods`` full ones (or ``target``).

    ``year_total`` is the calendar-year-to-date deposits; left ``None`` it is summed from
    the month keys of ``totals`` (valid for ``by="month"`` only — week keys carry the ISO
    year, which differs from the calendar year around 1 January).
    """
    if periods is None:
        periods = DEFAULT_WEEK_LOOKBACK if by == BY_WEEK else DEFAULT_LOOKBACK
    current = _period_key(as_of, by)
    deposited = totals.get(current, 0.0)
    if year_total is None:
        year_total = sum(v for k, v in totals.items() if k[:4] == current[:4])
    if target is not None:
        return PaceResult(
            Status.CALCULATED, None, current, deposited, target, target - deposited,
            periods, 0, (), True, year_total, None, by,
        )
    earlier = [key for key in totals if key < current]
    if not earlier:
        return PaceResult(
            Status.UNAVAILABLE, REASON_NO_HISTORY, current, deposited, None, None,
            periods, 0, (), False, year_total, None, by,
        )
    first = min(earlier)
    window = [_shift_period(current, -k, by) for k in range(periods, 0, -1)]
    window = [key for key in window if key >= first]
    previous = tuple((key, totals.get(key, 0.0)) for key in window)
    reference = sum(amount for _key, amount in previous) / len(previous)
    short = len(previous) < periods
    with_current = (reference * len(previous) + deposited) / (len(previous) + 1)
    return PaceResult(
        Status.BOUNDED if short else Status.CALCULATED,
        REASON_SHORT_HISTORY if short else None,
        current, deposited, reference, reference - deposited,
        periods, len(previous), previous, False, year_total, with_current, by,
    )


def _fmt(value: float) -> str:
    return f"€{value:,.2f}"


def _table_row(label: str, amount: float, reference: float | None, note: str = "") -> str:
    dev = "—" if reference is None else f"{amount - reference:+,.2f}"
    return f"  {label:<8} {_fmt(amount):>12} {dev:>12}{note}"


def render(result: PaceResult, as_of: str) -> list[str]:
    ref = result.reference
    unit = result.by  # "month" | "week"
    basis = (
        "--target"
        if result.target_given
        else f"mean of the previous {result.periods_used} {unit}(s)"
    )
    here = f"  ← this {unit}"
    if unit == BY_WEEK:
        here += f" (from {_week_start(result.period).isoformat()})"
    lines = [f"  {unit.capitalize():<8} {'Deposited':>12} {'vs ref':>12}"]
    lines.extend(_table_row(key, amount, ref) for key, amount in result.previous)
    lines.append(_table_row(result.period, result.deposited, ref, f"{here}, to {as_of}"))
    lines.append("")
    if ref is None or result.behind is None:
        lines.append(f"Year to date ({as_of[:4]}): {_fmt(result.year_total)} deposited")
        lines.append(
            f"Pace unavailable: no deposits before this {unit} to set a reference "
            "(pass --target EUR)."
        )
        return lines
    lines.append(f"Reference: {basis}: {_fmt(ref)}")
    if result.mean_with_current is not None:
        lines.append(
            f"Mean incl. this {unit} so far ({result.periods_used + 1} {unit}s): "
            f"{_fmt(result.mean_with_current)}"
        )
    lines.append(f"Year to date ({as_of[:4]}): {_fmt(result.year_total)} deposited")
    if result.behind > 0.0:
        lines.append(f"Behind by {_fmt(result.behind)}")
    elif result.behind < 0.0:
        lines.append(f"Ahead by {_fmt(-result.behind)}")
    else:
        lines.append("On pace")
    if result.reason == REASON_SHORT_HISTORY:
        lines.append(
            f"⚠ only {result.periods_used} previous {unit}(s) since the first deposit "
            f"(asked for {result.periods_requested}); the reference rests on fewer "
            f"{unit}s."
        )
    return lines


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="e1f pace",
        description="How far behind (or ahead) this month's (or week's) deposits are",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Deposits are BUY / SAVINGS_PLAN cash (shares × price + fee). The reference is the
mean of the previous full calendar months (ISO weeks with --by week, Monday to Sunday)
since your first deposit (periods without a buy count as 0). Behind = reference −
deposited so far this period.

Examples:
  e1f pace
  e1f pace --months 3
  e1f pace --target 1500
  e1f pace --by week
  e1f pace --by week --weeks 4 --target 350
        """,
    )
    parser.add_argument("--db", "-d", default=DEFAULT_DB, help="Database file path")
    parser.add_argument(
        "--as-of",
        default=datetime.now(UTC).date().isoformat(),
        metavar="YYYY-MM-DD",
        help="Measure the period containing this date, up to it (default: today)",
    )
    parser.add_argument(
        "--by",
        choices=(BY_MONTH, BY_WEEK),
        default=BY_MONTH,
        help="Period to measure: calendar month or ISO week (default: month)",
    )
    parser.add_argument(
        "--months",
        type=int,
        default=None,
        help=f"Previous full months in the reference mean (default: {DEFAULT_LOOKBACK}; "
        "--by month only)",
    )
    parser.add_argument(
        "--weeks",
        type=int,
        default=None,
        help="Previous full ISO weeks in the reference mean "
        f"(default: {DEFAULT_WEEK_LOOKBACK}; --by week only)",
    )
    parser.add_argument(
        "--target",
        type=float,
        default=None,
        metavar="EUR",
        help="Use this per-period amount (monthly, or weekly with --by week) as the "
        "reference instead of past deposits",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        date.fromisoformat(args.as_of)
    except ValueError:
        print(f"✗ Error: --as-of must be YYYY-MM-DD: {args.as_of}")
        return 1
    if args.by == BY_WEEK and args.months is not None:
        print("✗ Error: --months applies to --by month; use --weeks with --by week")
        return 1
    if args.by == BY_MONTH and args.weeks is not None:
        print("✗ Error: --weeks applies to --by week; use --months with --by month")
        return 1
    lookback = args.weeks if args.by == BY_WEEK else args.months
    flag = "--weeks" if args.by == BY_WEEK else "--months"
    if lookback is not None and lookback < 1:
        print(f"✗ Error: {flag} must be at least 1")
        return 1
    if args.target is not None and args.target <= 0.0:
        print("✗ Error: --target must be greater than 0")
        return 1
    try:
        deposits = load_deposits(args.db, args.as_of)
        result = compute_pace(
            aggregate(deposits, args.by), args.as_of,
            periods=lookback, target=args.target, by=args.by,
            year_total=year_to_date(deposits, args.as_of),
        )
    except Exception as e:  # noqa: BLE001 — CLI top-level; all errors become exit code 1
        print(f"✗ Error: {e}")
        return 1
    for line in render(result, args.as_of):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
