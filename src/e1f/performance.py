#!/usr/bin/env python
"""e1f performance — market value, unrealized P&L, and return metrics (ADR-0011).

Values the buy-and-hold portfolio in EUR (shares x close x FX) and reports, per
held ISIN and for the portfolio as a whole: XIRR (money-weighted, headline), TWR
(time-weighted cumulative), annualized volatility, max drawdown, and CAGR.

Usage:
    e1f performance
    e1f performance --as-of 2025-12-31 --sort value --reverse
    e1f performance --series 60 --isin IE00B3VSSL01
"""

import argparse
import itertools
import math
import statistics
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import NamedTuple

import matplotlib.pyplot as plt

from e1f.common import (
    DEFAULT_BENCHMARK_LABELS,
    DEFAULT_CONFIG,
    DEFAULT_CURRENCY_META,
    DEFAULT_DB,
    ConfigManager,
    HoldingSeries,
    MetricContract,
    PositionEvent,
    Status,
    _explain_metric,
    aggregate_value_series as _aggregate_series,
    annual_fee_estimate,
    build_series as _build_series,
    close_asof as _close_asof,
    contribution_to_return,
    days_since_high,
    drawdown_episodes,
    eur_return_series,
    isin_series_points,
    load_price_series,
    load_trades,
    position_asof as _position_asof,
    portfolio_return_series,
    position_timeline,
    price_date_asof as _price_date_asof,
    value_on as _value_on,
    wealth_and_returns as _wealth_and_returns,
    wealth_pct,
    weighted_ter_cost,
    xirr,
)

# Canonical tokens (ADR-0037); ctr/weight are --contrib columns, still accepted here.
SORT_FIELDS = (
    "isin", "name", "value", "cost", "pnl", "pnl_pct", "pnl_ctr",
    "xirr", "twr", "vol", "maxdd", "sincehi", "cagr", "weight", "ctr",
)
_TRADING_DAYS = 252
_SHARE_EPSILON = 1e-9
_SHORT_HISTORY_DAYS = 365


# ---------------------------------------------------------------------------
# Provenance contracts (ADR-0014). ``Status`` / ``MetricContract`` and the
# ``--explain`` helpers live in ``common`` (ADR-0013 decision 8); these instances
# stay here — performance's metrics fall into two provenance families.
# ---------------------------------------------------------------------------


VALUATION_CONTRACT = MetricContract(
    method_version="eur_valuation_v1",
    requires=(
        "a close on/before the as-of date",
        "an FX rate to EUR for a foreign-priced fund",
    ),
    does_not_require=("look-through holdings", "canonical security identity"),
    supports=("market value", "unrealized P&L", "P&L %", "P&L share"),
    limitations=(
        "shares × close × FX at the as-of date; a stale close is carried forward "
        "and flagged (~), never re-priced",
    ),
)
RETURN_CONTRACT = MetricContract(
    method_version="xirr_twr_v1",
    requires=("a dated contribution series", "a terminal EUR value"),
    does_not_require=("a benchmark", "intraday prices"),
    supports=("XIRR", "TWR", "CAGR", "volatility", "max drawdown"),
    limitations=(
        "annualized figures (Vol, CAGR) under a year of history are extrapolated "
        "and flagged (*)",
        "XIRR/TWR are n/a without a sign change or ≥2 valuation points",
    ),
)


# ---------------------------------------------------------------------------
# Pure return math (no DB) — the silent-bug-prone core, tested in isolation.
# ``xirr`` (and its Newton/bisection helpers) graduated to ``common`` in
# ADR-0019 so the backtest core can share it; imported above, re-exported here
# so ``from e1f.performance import xirr`` keeps working.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RiskMetrics:
    """Time-weighted return, annualized volatility, and max drawdown."""

    twr: float | None
    volatility: float | None
    max_drawdown: float | None


def risk_metrics(series: list[tuple[str, float, float]]) -> RiskMetrics:
    """TWR, volatility, and max drawdown from a dated value/contribution series.

    ``series`` is chronological ``(date, end_value, contribution_on_day)``. Each
    sub-period return is ``r_t = V_t / (V_prev + CF_t) - 1`` (contribution treated
    as start-of-day), chain-linked into TWR. Volatility is
    ``stdev(r_t) * sqrt(252)``; max drawdown is the deepest peak-to-trough decline
    of the wealth index ``W_t = prod(1 + r_i)``, not of the raw value line, which
    contributions would keep rising (ADR-0011).
    """
    returns: list[float] = []
    previous_value = 0.0
    wealth = 1.0
    peak = float("-inf")  # the best point while held, not the 1.0 pre-investment seed
    max_drawdown = 0.0

    for _day, value, contribution in series:
        denominator = previous_value + contribution
        if denominator > 0.0:
            period_return = value / denominator - 1.0
            returns.append(period_return)
            wealth *= 1.0 + period_return
            peak = max(peak, wealth)
            max_drawdown = min(max_drawdown, wealth / peak - 1.0)
        previous_value = value

    if not returns:
        return RiskMetrics(twr=None, volatility=None, max_drawdown=None)
    twr = wealth - 1.0
    volatility = (
        statistics.stdev(returns) * (_TRADING_DAYS ** 0.5) if len(returns) >= 2 else None
    )
    return RiskMetrics(twr=twr, volatility=volatility, max_drawdown=max_drawdown)


def annualize(twr: float | None, days: int) -> float | None:
    """CAGR from cumulative TWR: ``(1+twr)^(365/days) - 1``; None if not defined."""
    if twr is None or days <= 0 or twr <= -1.0:
        return None
    return float((1.0 + twr) ** (365.0 / days) - 1.0)


# ---------------------------------------------------------------------------
# Extended drawdown-shape + daily-extreme metrics (ADR-0033, Phase A). Computed
# from the same time-weighted daily return series as ``risk_metrics``, so the
# MaxDD they report is identical; these add its duration, the total underwater
# time, the recovery factor, and the best/worst single-period moves. Pure, no DB.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExtendedMetrics:
    """Drawdown-shape, extreme-period, and trailing-window metrics over a series.

    ``max_drawdown`` equals ``risk_metrics``'s (same return series). Durations are
    **calendar days** between the dated wealth-index points; ``max_dd_ongoing``
    marks a deepest drawdown not yet recovered as of the last day (its duration is
    then measured to that day). ``days_since_high`` counts calendar days since the
    *current* running peak (0 when the last day is itself a new high) — distinct
    from ``max_dd_duration_days``, which tracks the *deepest* episode; the two
    coincide only while the deepest drawdown is also the open one.
    ``current_drawdown`` is the last day's ``wealth/peak − 1`` (0 at a new high) and
    ``ulcer_index`` the root-mean-square of that drawdown over every day. Any field is
    ``None`` when the series is too short to define it — and ``recovery_factor`` is
    ``None`` when there is no drawdown to recover from.
    """

    max_drawdown: float | None
    max_dd_duration_days: int | None
    max_dd_peak_date: str | None
    max_dd_recovery_date: str | None
    max_dd_ongoing: bool
    underwater_days: int | None
    days_since_high: int | None
    current_drawdown: float | None
    ulcer_index: float | None
    recovery_factor: float | None
    best_day: float | None
    best_day_date: str | None
    worst_day: float | None
    worst_day_date: str | None
    gain_loss_ratio: float | None
    # Share of daily returns above zero, and the mean of the worst 5% of daily returns
    # (historical CVaR / expected shortfall, ≤ 0 in a loss tail). None on an empty series.
    hit_rate: float | None
    cvar_5: float | None
    # Calendar-month buckets of the daily return series, chain-linked (partial first/
    # last months included); labels are ``YYYY-MM``. None on an empty series.
    best_month: float | None
    best_month_label: str | None
    worst_month: float | None
    worst_month_label: str | None
    # Trailing time-weighted returns over the 1/3/6-month windows ending at the latest
    # valued day; None when the window's start predates inception (not enough history).
    trailing_1m: float | None
    trailing_3m: float | None
    trailing_6m: float | None


_CVAR_TAIL = 0.05  # the worst 5% of daily returns


def _cvar(returns: list[float], tail: float) -> float | None:
    """Historical CVaR: the mean of the worst ``tail`` share of ``returns``.

    The tail holds ``ceil(tail × n)`` observations (at least one), so a short series
    reads off its few worst days rather than interpolating. ``None`` when empty.
    """
    if not returns:
        return None
    count = max(1, math.ceil(tail * len(returns)))
    return statistics.fmean(sorted(returns)[:count])


def _depth_metrics(wealth_path: list[tuple[str, float]]) -> tuple[float | None, float | None]:
    """``(current drawdown, Ulcer Index)`` of the wealth index; both ``None`` when empty.

    Drawdown is ``wealth/peak − 1`` against the running peak of the held period (as in
    ``drawdown_episodes``). The current drawdown is the last day's; the Ulcer Index is
    the root-mean-square of the daily drawdowns, so depth and duration both count.
    """
    if not wealth_path:
        return None, None
    peak = float("-inf")
    squares = 0.0
    drawdown = 0.0
    for _day, wealth in wealth_path:
        peak = max(peak, wealth)
        drawdown = wealth / peak - 1.0
        squares += drawdown * drawdown
    return drawdown, math.sqrt(squares / len(wealth_path))


def _monthly_returns(returns: list[tuple[str, float]]) -> list[tuple[str, float]]:
    """Calendar-month returns ``(YYYY-MM, return)`` from dated daily sub-period returns.

    Buckets the date-sorted daily time-weighted returns by the ``YYYY-MM`` of their date
    and chain-links each month; partial first/last months are included as-is. Empty in,
    empty out.
    """
    monthly: list[tuple[str, float]] = []
    for month, group in itertools.groupby(returns, key=lambda dr: dr[0][:7]):
        wealth = 1.0
        for _day, period_return in group:
            wealth *= 1.0 + period_return
        monthly.append((month, wealth - 1.0))
    return monthly


def _subtract_months(anchor: date, months: int) -> date:
    """``anchor`` shifted back ``months`` calendar months, clamping the day to the target
    month's length (e.g. Mar 31 − 1 month → Feb 28)."""
    month_index = anchor.year * 12 + (anchor.month - 1) - months
    year, month_zero = divmod(month_index, 12)
    month = month_zero + 1
    next_month = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last_day = (next_month - timedelta(days=1)).day
    return date(year, month, min(anchor.day, last_day))


def _trailing_return(
    wealth_path: list[tuple[str, float]], inception: str, months: int
) -> float | None:
    """Time-weighted return over the trailing ``months``-calendar-month window.

    Anchored at the latest wealth-index day; ``None`` when there is no wealth path or the
    window's start predates ``inception`` (not enough history). The base is the last
    wealth-index value on/before the window start, defaulting to 1.0 (the inception seed)
    when the start falls before the first defined return.
    """
    if not wealth_path:
        return None
    anchor_day, end_wealth = wealth_path[-1]
    start = _subtract_months(date.fromisoformat(anchor_day), months).isoformat()
    if start < inception:
        return None
    base = 1.0
    for day, wealth in wealth_path:
        if day <= start:
            base = wealth
        else:
            break
    return end_wealth / base - 1.0


def extended_metrics(
    points: list[tuple[str, float, float]], twr: float | None
) -> ExtendedMetrics:
    """Drawdown-shape and daily-extreme metrics over a value/contribution series.

    ``twr`` (from ``risk_metrics``) feeds the recovery factor ``twr/|MaxDD|`` so the
    two stay consistent; it is the only input not derivable here. The deepest
    drawdown episode (by trough) supplies the duration / peak / recovery / ongoing
    fields; underwater time sums every episode's peak-to-recovery span.
    """
    wealth_path, returns = _wealth_and_returns(points)

    best_day: float | None
    worst_day: float | None
    best_day_date: str | None
    worst_day_date: str | None
    if returns:
        best_day_date, best_day = max(returns, key=lambda dr: dr[1])
        worst_day_date, worst_day = min(returns, key=lambda dr: dr[1])
        gain_loss_ratio = abs(best_day) / abs(worst_day) if worst_day != 0.0 else None
    else:
        best_day = worst_day = gain_loss_ratio = None
        best_day_date = worst_day_date = None

    hit_rate = (
        sum(1 for _day, r in returns if r > 0.0) / len(returns) if returns else None
    )
    cvar_5 = _cvar([r for _day, r in returns], _CVAR_TAIL)

    episodes = drawdown_episodes(wealth_path)
    if episodes:
        deepest = min(episodes, key=lambda episode: episode.trough)
        max_drawdown: float | None = deepest.trough
        max_dd_duration: int | None = _window_days(deepest.peak_date, deepest.end_date)
        max_dd_peak_date: str | None = deepest.peak_date
        max_dd_recovery_date: str | None = deepest.end_date
        max_dd_ongoing = not deepest.recovered
        underwater_days: int | None = sum(
            _window_days(episode.peak_date, episode.end_date) for episode in episodes
        )
    elif wealth_path:  # priced days but never below the seed peak — no drawdown
        max_drawdown = 0.0
        max_dd_duration = 0
        max_dd_peak_date = max_dd_recovery_date = None
        max_dd_ongoing = False
        underwater_days = 0
    else:  # no defined return at all
        max_drawdown = max_dd_duration = underwater_days = None
        max_dd_peak_date = max_dd_recovery_date = None
        max_dd_ongoing = False

    # Distinct from the deepest episode's duration above; one shared definition.
    since_high = days_since_high(wealth_path)

    current_drawdown, ulcer_index = _depth_metrics(wealth_path)

    recovery_factor = (
        None if twr is None or not max_drawdown else twr / abs(max_drawdown)
    )

    best_month: float | None
    worst_month: float | None
    best_month_label: str | None
    worst_month_label: str | None
    monthly = _monthly_returns(returns)
    if monthly:
        best_month_label, best_month = max(monthly, key=lambda mr: mr[1])
        worst_month_label, worst_month = min(monthly, key=lambda mr: mr[1])
    else:
        best_month = worst_month = None
        best_month_label = worst_month_label = None

    inception = points[0][0] if points else None
    if inception is None:
        trailing_1m = trailing_3m = trailing_6m = None
    else:
        trailing_1m = _trailing_return(wealth_path, inception, 1)
        trailing_3m = _trailing_return(wealth_path, inception, 3)
        trailing_6m = _trailing_return(wealth_path, inception, 6)

    return ExtendedMetrics(
        max_drawdown=max_drawdown,
        max_dd_duration_days=max_dd_duration,
        max_dd_peak_date=max_dd_peak_date,
        max_dd_recovery_date=max_dd_recovery_date,
        max_dd_ongoing=max_dd_ongoing,
        underwater_days=underwater_days,
        days_since_high=since_high,
        current_drawdown=current_drawdown,
        ulcer_index=ulcer_index,
        recovery_factor=recovery_factor,
        best_day=best_day,
        best_day_date=best_day_date,
        worst_day=worst_day,
        worst_day_date=worst_day_date,
        gain_loss_ratio=gain_loss_ratio,
        hit_rate=hit_rate,
        cvar_5=cvar_5,
        best_month=best_month,
        best_month_label=best_month_label,
        worst_month=worst_month,
        worst_month_label=worst_month_label,
        trailing_1m=trailing_1m,
        trailing_3m=trailing_3m,
        trailing_6m=trailing_6m,
    )


# ---------------------------------------------------------------------------
# Per-ISIN series assembly on the shared valuation core (graduated to
# ``common``, ADR-0013 decision 4). Breakpoint-day assembly and per-point series
# stay here — they are performance's own return-metric machinery.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Row assembly + metrics.
# ---------------------------------------------------------------------------


@dataclass
class PerformanceRow:
    isin: str
    name: str
    cost: float
    market_value: float | None
    xirr: float | None
    twr: float | None
    volatility: float | None
    max_drawdown: float | None
    cagr: float | None
    short_history: bool
    # Date of the close backing ``market_value`` (nearest-prior <= as-of), and
    # whether that date precedes the as-of date — i.e. the value is carried
    # forward from stale data rather than priced on the as-of day itself.
    price_date: str | None = None
    estimated: bool = False
    # Share of the portfolio's total unrealized P&L this holding accounts for,
    # as a percentage (assigned post-hoc once the total is known; see
    # ``_assign_pnl_contributions``). None when the holding has no P&L or the
    # total P&L is zero.
    pnl_contribution: float | None = None
    # Native-currency fields for --chart --chart-metric units/avg/last_px/ter/
    # fee_yr (ADR-0046). shares/ter are populated for every row; last_close/
    # currency stay None when the fund has no price/pinned currency yet.
    shares: float = 0.0
    last_close: float | None = None
    currency: str | None = None
    ter: float | None = None
    # Share of the WHOLE book's cost basis (not just this view's holdings),
    # assigned post-hoc like pnl_contribution; see ``_assign_cost_weights``.
    cost_weight: float | None = None
    # Calendar days since the holding's running TWR peak (0 at a new high).
    days_since_high: int | None = None

    @property
    def valuable(self) -> bool:
        return self.market_value is not None

    @property
    def pnl(self) -> float | None:
        return None if self.market_value is None else self.market_value - self.cost

    @property
    def pnl_pct(self) -> float | None:
        if self.market_value is None or self.cost <= 0.0:
            return None
        return 100.0 * (self.market_value - self.cost) / self.cost


@dataclass
class DiffRow:
    """Per-ISIN signed delta row for ``--diff`` mode (ADR-0029)."""

    isin: str
    name: str
    delta_market_value: float | None  # None = held but unpriceable at either endpoint
    delta_cost: float
    estimated: bool  # at least one endpoint's price was carried forward

    @property
    def valuable(self) -> bool:
        return self.delta_market_value is not None

    @property
    def delta_pnl(self) -> float | None:
        if self.delta_market_value is None:
            return None
        return self.delta_market_value - self.delta_cost


def _contribution_cash_flows(
    events: list[PositionEvent], terminal_value: float | None, as_of: str
) -> list[tuple[str, float]]:
    flows = [(e.date, -e.cash_flow) for e in events if e.cash_flow > 0.0]
    if terminal_value is not None:
        flows.append((as_of, terminal_value))
    return flows


def _window_days(first_day: str, as_of: str) -> int:
    return (date.fromisoformat(as_of) - date.fromisoformat(first_day)).days


def _metrics_from_series(
    points: list[tuple[str, float, float]], window_days: int
) -> tuple[RiskMetrics, float | None]:
    risk = risk_metrics(points)
    return risk, annualize(risk.twr, window_days)


def _build_row(
    isin: str, series: HoldingSeries, as_of: str, config_path: str, db_path: str
) -> PerformanceRow | None:
    """One per-ISIN row, or None when the ISIN is not held as of ``as_of``."""
    events = series.events
    if not events:
        return None
    first_day = events[0].date
    shares, cost = _position_asof(events, as_of)
    if shares <= _SHARE_EPSILON:
        return None

    market_value = _value_on(series, as_of, db_path)
    points = isin_series_points(series, first_day, as_of, db_path)
    window_days = _window_days(first_day, as_of)
    risk, cagr = _metrics_from_series(points, window_days)
    since_high = days_since_high(_wealth_and_returns(points)[0])

    first_priced = series.price_dates[0] if series.price_dates else None
    short_history = window_days < _SHORT_HISTORY_DAYS or (
        first_priced is not None and first_priced > first_day
    )

    price_date = _price_date_asof(series, as_of) if market_value is not None else None
    estimated = price_date is not None and price_date < as_of

    return PerformanceRow(
        isin=isin,
        name=_etf_name(config_path, isin),
        cost=cost,
        market_value=market_value,
        xirr=xirr(_contribution_cash_flows(events, market_value, as_of)),
        twr=risk.twr,
        volatility=risk.volatility,
        max_drawdown=risk.max_drawdown,
        cagr=cagr,
        short_history=short_history,
        price_date=price_date,
        estimated=estimated,
        shares=shares,
        last_close=_close_asof(series, as_of),
        currency=series.currency,
        ter=_etf_ter(config_path, isin),
        days_since_high=since_high,
    )


def _etf_name(config_path: str, isin: str) -> str:
    data = ConfigManager(config_path).get(isin)
    return str((data or {}).get("name", ""))[:28]


def _etf_ter(config_path: str, isin: str) -> float | None:
    """This holding's TER (percent) from config metadata; None where unset (ADR-0007)."""
    ter = (ConfigManager(config_path).get(isin) or {}).get("ter")
    return float(ter) if isinstance(ter, (int, float)) else None


def _total_row(
    rows: list[PerformanceRow], holdings: list[HoldingSeries], as_of: str, db_path: str
) -> PerformanceRow:
    """Portfolio TOTAL over the valuable holdings only (P&L stays coherent)."""
    valuable = [series for series in holdings if _value_on(series, as_of, db_path) is not None]
    valuable_isins = {series.isin for series in valuable}
    included = [row for row in rows if row.valuable and row.isin in valuable_isins]

    cost = sum(row.cost for row in included)
    market_value = sum(row.market_value or 0.0 for row in included)

    first_day = min((series.events[0].date for series in valuable), default=as_of)
    points = _aggregate_series(valuable, first_day, as_of, db_path)
    window_days = _window_days(first_day, as_of)
    risk, cagr = _metrics_from_series(points, window_days)
    since_high = days_since_high(_wealth_and_returns(points)[0])

    flows: list[tuple[str, float]] = []
    for series in valuable:
        flows.extend((e.date, -e.cash_flow) for e in series.events if e.cash_flow > 0.0)
    flows.append((as_of, market_value))

    # A per-share/native-currency figure is only meaningful when TOTAL is really
    # one holding (e.g. --isin restricted the book); a multi-holding TOTAL leaves
    # these None/0 (never read — --chart-metric gates units/avg/last_px/ter/fee_yr
    # off the multi-holding total series; ADR-0046).
    solo = included[0] if len(included) == 1 else None

    return PerformanceRow(
        isin="TOTAL",
        name="",
        cost=cost,
        market_value=market_value,
        xirr=xirr(flows),
        twr=risk.twr,
        volatility=risk.volatility,
        max_drawdown=risk.max_drawdown,
        cagr=cagr,
        short_history=any(row.short_history for row in included),
        estimated=any(row.estimated for row in included),
        shares=solo.shares if solo else 0.0,
        last_close=solo.last_close if solo else None,
        currency=solo.currency if solo else None,
        ter=solo.ter if solo else None,
        days_since_high=since_high,
    )


def _snapshot(
    db_path: str,
    config_path: str,
    currency_meta_path: str,
    timeline: dict[str, list[PositionEvent]],
    as_of: str,
) -> tuple[list[PerformanceRow], list[HoldingSeries]]:
    """Per-ISIN rows + their series for every ISIN held on/before ``as_of``.

    The single definition of "the portfolio as of a day" — shared by the snapshot
    command and the ``--series`` per-day totals so both agree to the cent. Events
    are capped to ``as_of`` before the series is built, since the return-metric
    flow helpers read ``series.events`` unfiltered.
    """
    holdings: list[HoldingSeries] = []
    rows: list[PerformanceRow] = []
    for isin, events in timeline.items():
        capped = [event for event in events if event.date <= as_of]
        if not capped:
            continue
        series = _build_series(db_path, isin, capped, as_of, currency_meta_path)
        row = _build_row(isin, series, as_of, config_path, db_path)
        if row is None:
            continue
        holdings.append(series)
        rows.append(row)
    return rows, holdings


def _snapshot_total(
    db_path: str,
    config_path: str,
    currency_meta_path: str,
    timeline: dict[str, list[PositionEvent]],
    as_of: str,
) -> PerformanceRow | None:
    """The portfolio TOTAL row as of ``as_of``, or None when nothing is valuable.

    Identical to the TOTAL line ``performance --as-of <as_of>`` prints (same
    ``_snapshot`` + ``_total_row`` path). None when no held ISIN can be valued on
    the day, so ``--series`` never emits a phantom €0 row.
    """
    rows, holdings = _snapshot(db_path, config_path, currency_meta_path, timeline, as_of)
    if not any(row.valuable for row in rows):
        return None
    return _total_row(rows, holdings, as_of, db_path)


def _normalize_isins(raw: list[str] | None) -> list[str] | None:
    """Strip/upper each ``--isin`` value, de-duplicate preserving order (ADR-0047).

    ``None`` or an empty list stays ``None`` (the whole book); an empty-after-strip
    value is rejected.
    """
    if not raw:
        return None
    ordered: dict[str, None] = {}
    for item in raw:
        key = item.strip().upper()
        if not key:
            raise ValueError("--isin must be a non-empty ISIN")
        ordered.setdefault(key, None)
    return list(ordered)


def _restrict_timeline(
    timeline: dict[str, list[PositionEvent]], isins: list[str], config_path: str
) -> dict[str, list[PositionEvent]]:
    """Keep the named holdings, or raise with the held list (ADR-0038, ADR-0047)."""
    missing = [isin for isin in isins if isin not in timeline]
    if missing:
        held = "\n".join(
            f"  {key}  {_etf_name(config_path, key)}" for key in sorted(timeline)
        )
        raise ValueError(f"--isin {', '.join(missing)}: not a holding. Held:\n{held}")
    return {isin: timeline[isin] for isin in isins}


def _require_timeline(
    db_path: str, config_path: str, isins: list[str] | None
) -> dict[str, list[PositionEvent]] | None:
    """Load holdings, optionally restricted to ``isins``. None = empty book (message printed)."""
    timeline = position_timeline(load_trades(db_path))
    if not timeline:
        print("No ETF holdings in database")
        print("Ingest trades: e1f transactions trade-republic path/to/transactions.csv")
        return None
    if isins is None:
        return timeline
    return _restrict_timeline(timeline, isins, config_path)


def _subject_phrase(
    config_path: str, isins: list[str] | None, *, default: str = "Portfolio"
) -> str:
    """Banner noun: ``default``, a single ``Name (ISIN)``, or ``N holdings (A, B)`` (ADR-0047)."""
    if not isins:
        return default
    if len(isins) == 1:
        isin = isins[0]
        name = _etf_name(config_path, isin)
        return f"{name} ({isin})" if name else isin
    return f"{len(isins)} holdings ({', '.join(isins)})"


# ---------------------------------------------------------------------------
# Diff-mode merge (pure, no DB — the primary test seam for --diff).
# ---------------------------------------------------------------------------


def _build_endpoint_rows(
    db_path: str,
    config_path: str,
    currency_meta_path: str,
    timeline: dict[str, list[PositionEvent]],
    as_of: str,
) -> dict[str, PerformanceRow]:
    """Return {isin: PerformanceRow} for all ISINs held at *as_of* (including unvaluable)."""
    rows: dict[str, PerformanceRow] = {}
    for isin, events in timeline.items():
        capped = [e for e in events if e.date <= as_of]
        if not capped:
            continue
        series = _build_series(db_path, isin, capped, as_of, currency_meta_path)
        row = _build_row(isin, series, as_of, config_path, db_path)
        if row is not None:
            rows[isin] = row
    return rows


def _diff_rows(
    start_rows: dict[str, PerformanceRow],
    end_rows: dict[str, PerformanceRow],
) -> list[DiffRow]:
    """Merge two endpoint dicts into signed delta rows over their ISIN union.

    An absent key means the ISIN was not held at that endpoint (contributes 0).
    A row present with ``valuable=False`` means held-but-unpriceable — the whole
    delta is marked unavailable for that ISIN (never collapsed to zero).
    """
    result: list[DiffRow] = []
    for isin in sorted(set(start_rows) | set(end_rows)):
        s = start_rows.get(isin)
        e = end_rows.get(isin)

        if (s is not None and not s.valuable) or (e is not None and not e.valuable):
            delta_mv: float | None = None
        else:
            # In this branch s.valuable=True (s.market_value is float) when s is not None;
            # same for e. The or-0.0 fallbacks are unreachable but satisfy the type checker.
            s_mv = 0.0 if s is None else (s.market_value if s.market_value is not None else 0.0)
            e_mv = 0.0 if e is None else (e.market_value if e.market_value is not None else 0.0)
            delta_mv = e_mv - s_mv

        delta_cost = (e.cost if e is not None else 0.0) - (s.cost if s is not None else 0.0)
        estimated = (s is not None and s.estimated) or (e is not None and e.estimated)
        name = e.name if e is not None else (s.name if s is not None else "")

        result.append(
            DiffRow(
                isin=isin,
                name=name,
                delta_market_value=delta_mv,
                delta_cost=delta_cost,
                estimated=estimated,
            )
        )
    return result


# ---------------------------------------------------------------------------
# Sorting + rendering.
# ---------------------------------------------------------------------------


def _sort_key(
    row: PerformanceRow,
    sort_by: str,
    *,
    ctr_by_isin: dict[str, float] | None = None,
) -> str | float:
    if sort_by == "isin":
        return row.isin
    if sort_by == "name":
        return row.name.lower()
    # Numeric fields: None sorts to the bottom regardless of direction (−∞).
    # weight is market-value share, so it shares value's order. ctr is --contrib.
    if sort_by == "ctr":
        value = None if ctr_by_isin is None else ctr_by_isin.get(row.isin)
    else:
        value = {
            "value": row.market_value,
            "cost": row.cost,
            "pnl": row.pnl,
            "pnl_pct": row.pnl_pct,
            "pnl_ctr": row.pnl_contribution,
            "xirr": row.xirr,
            "twr": row.twr,
            "vol": row.volatility,
            "maxdd": row.max_drawdown,
            "sincehi": row.days_since_high,
            "cagr": row.cagr,
            "weight": row.market_value,
        }[sort_by]
    return float("-inf") if value is None else value


def sort_rows(
    rows: list[PerformanceRow],
    *,
    sort_by: str = "isin",
    reverse: bool = False,
    ctr_by_isin: dict[str, float] | None = None,
) -> list[PerformanceRow]:
    return sorted(
        rows,
        key=lambda row: _sort_key(row, sort_by, ctr_by_isin=ctr_by_isin),
        reverse=reverse,
    )


def _assign_pnl_contributions(rows: list[PerformanceRow]) -> None:
    """Set each row's share of the total unrealized P&L (mutates in place).

    The denominator is the sum of every valuable holding's P&L — the same set
    the ``TOTAL`` row aggregates — so contributions add up to 100%. When the
    net P&L is zero the shares are undefined and left as None.
    """
    total = sum(row.pnl for row in rows if row.pnl is not None)
    for row in rows:
        if row.pnl is None or total == 0.0:
            row.pnl_contribution = None
        else:
            row.pnl_contribution = 100.0 * row.pnl / total


def _book_cost_on(timeline: dict[str, list[PositionEvent]], day: str) -> float:
    """Cost basis summed across every ISIN in *timeline* still held on *day*.

    Pure position math (no pricing/FX) — cost basis is known for a held ISIN
    even when it can't be priced, so this never excludes a holding the way
    market-value aggregation does.
    """
    total = 0.0
    for events in timeline.values():
        shares, cost = _position_asof(events, day)
        if shares > _SHARE_EPSILON:
            total += cost
    return total


def _assign_cost_weights(rows: list[PerformanceRow], book_cost: float) -> None:
    """Set each row's share of ``book_cost`` (mutates in place; ADR-0046 pweight).

    Unlike ``_assign_pnl_contributions``, the denominator is passed in rather
    than derived from *rows* — ``pweight``'s denominator is always the WHOLE
    book's cost, independent of any ``--isin``/``--all-holdings`` display filter.
    """
    for row in rows:
        row.cost_weight = None if book_cost <= 0.0 else 100.0 * row.cost / book_cost


def _whole_book_cost(
    db_path: str, config_path: str, isins: list[str] | None, rows: list[PerformanceRow], as_of: str
) -> float:
    """The full book's cost basis on *as_of*, regardless of any ``--isin`` filter.

    When unfiltered, *rows* already covers the whole book (cheap reuse). When
    ``--isin`` restricted the timeline to a subset upstream, *rows* only knows
    about those holdings, so the unrestricted timeline is reloaded just for this
    denominator.
    """
    if isins is None:
        return sum(row.cost for row in rows)
    full_timeline = _require_timeline(db_path, config_path, None)
    return 0.0 if full_timeline is None else _book_cost_on(full_timeline, as_of)


def _fmt_money(value: float | None, *, flag: bool = False) -> str:
    if value is None:
        return "n/a"
    return f"{value:,.2f}" + ("~" if flag else "")


def _fmt_pct(
    value: float | None, *, scaled: bool = False, flag: bool = False, decimals: int = 1
) -> str:
    if value is None:
        return "n/a"
    pct = value if scaled else value * 100.0
    text = f"{pct:.{decimals}f}"
    if float(text) == 0.0:  # a tiny negative rounds to "-0.0"; show it as plain zero
        text = text.lstrip("-")
    return f"{text}%" + ("*" if flag else "")


_HEADER = (
    f"\n{'ISIN':<14} {'Name':<28} {'MktVal€':>10} {'Cost€':>10} {'P&L€':>10} "
    f"{'P&L%':>8} {'P&Lctr':>7} {'XIRR':>7} {'CAGR':>8} {'TWR':>7} {'Vol':>7} "
    f"{'MaxDD':>7} {'SinceHi':>8}"
)
_RULE_WIDTH = 14 + 28 + 10 * 3 + 8 + 7 * 4 + 7 + 8 + 11 + 9
_STATUS_COL = 11


def row_status(row: PerformanceRow) -> Status:
    """The row's valuation gate: CALCULATED with a EUR value, else UNAVAILABLE (ADR-0014)."""
    return Status.CALCULATED if row.valuable else Status.UNAVAILABLE


def _header(show_status: bool) -> str:
    return _HEADER + (f" {'Status':>{_STATUS_COL}}" if show_status else "")


def _rule_width(show_status: bool) -> int:
    return _RULE_WIDTH + (_STATUS_COL + 1 if show_status else 0)


def _format_row(row: PerformanceRow, *, show_status: bool = False) -> str:
    flag = row.short_history
    base = (
        f"{row.isin:<14} {row.name:<28} "
        f"{_fmt_money(row.market_value, flag=row.estimated):>10} {_fmt_money(row.cost):>10} "
        f"{_fmt_money(row.pnl):>10} {_fmt_pct(row.pnl_pct, scaled=True, decimals=2):>8} "
        f"{_fmt_pct(row.pnl_contribution, scaled=True):>7} "
        f"{_fmt_pct(row.xirr):>7} {_fmt_pct(row.cagr, flag=flag):>8} "
        f"{_fmt_pct(row.twr):>7} "
        f"{_fmt_pct(row.volatility, flag=flag):>7} {_fmt_pct(row.max_drawdown):>7} "
        f"{_fmt_duration(row.days_since_high):>8}"
    )
    if show_status:
        base += f" {row_status(row).value:>{_STATUS_COL}}"
    return base


def render_row_explain(row: PerformanceRow) -> list[str]:
    """Reconstruct a holding's provenance chain from the row itself.

    Nothing is read from a persisted log — the chain is recomputed from the row's
    fields, so it is always what the code did (ADR-0012 decision 7, ADR-0014).
    """
    title = f"{row.isin}  {row.name}".rstrip()
    lines = [f"\n{title}"]

    if row.valuable:
        when = f" @ {row.price_date}" if row.price_date else ""
        stale = " (carried forward — stale close)" if row.estimated else ""
        val_result = (
            f"MktVal €{_fmt_money(row.market_value)} ; "
            f"P&L €{_fmt_money(row.pnl)} ({_fmt_pct(row.pnl_pct, scaled=True, decimals=2)}) ; "
            f"P&L share {_fmt_pct(row.pnl_contribution, scaled=True)}"
        )
        val_inputs = f"shares × close × FX{when}{stale}"
    else:
        val_result = "unavailable — no close/FX on or before the as-of date (excluded from TOTAL)"
        val_inputs = "no price/FX for this holding"
    lines.extend(_explain_metric(
        "Market valuation",
        row_status(row),
        val_result,
        val_inputs,
        "shares × close × FX → EUR (ADR-0010/0011)",
        VALUATION_CONTRACT,
    ))

    return_metrics = (row.xirr, row.twr, row.cagr, row.volatility, row.max_drawdown)
    ret_status = (
        Status.CALCULATED if any(m is not None for m in return_metrics) else Status.UNAVAILABLE
    )
    extrapolated = (
        " ; annualized figures extrapolated (short history)"
        if row.short_history and ret_status is Status.CALCULATED
        else ""
    )
    ret_result = (
        f"XIRR {_fmt_pct(row.xirr)} ; CAGR {_fmt_pct(row.cagr)} ; TWR {_fmt_pct(row.twr)} ; "
        f"Vol {_fmt_pct(row.volatility)} ; MaxDD {_fmt_pct(row.max_drawdown)}{extrapolated}"
    )
    lines.extend(_explain_metric(
        "Return metrics",
        ret_status,
        ret_result,
        "dated contribution series + terminal EUR value",
        "XIRR money-weighted ; CAGR = annualized TWR ; TWR chain-linked ; "
        "Vol = stdev(daily r)×√252 ; MaxDD on the wealth index",
        RETURN_CONTRACT,
    ))
    return lines


def diff_row_status(row: DiffRow) -> Status:
    """Diff row gate: CALCULATED when the delta is known, UNAVAILABLE otherwise."""
    return Status.CALCULATED if row.valuable else Status.UNAVAILABLE


def _diff_sort_key(row: DiffRow, sort_by: str) -> str | float:
    if sort_by == "isin":
        return row.isin
    if sort_by == "name":
        return row.name.lower()
    # Fields absent in diff output (xirr) fall back to delta_market_value (value).
    value = {
        "value": row.delta_market_value,
        "cost": row.delta_cost,
        "pnl": row.delta_pnl,
    }.get(sort_by, row.delta_market_value)
    return float("-inf") if value is None else value


def sort_diff_rows(
    rows: list[DiffRow], *, sort_by: str = "isin", reverse: bool = False
) -> list[DiffRow]:
    return sorted(rows, key=lambda row: _diff_sort_key(row, sort_by), reverse=reverse)


def _fmt_signed_money(value: float | None, *, flag: bool = False) -> str:
    if value is None:
        return "—"  # em dash — unavailable
    prefix = "+" if value > 0 else ""
    return f"{prefix}{value:,.2f}" + ("~" if flag else "")


_DIFF_HEADER = (
    f"\n{'ISIN':<14} {'Name':<28} {'ΔMktVal€':>12} {'ΔCost€':>12} {'ΔP&L€':>12}"
)
_DIFF_RULE_WIDTH = 14 + 1 + 28 + 1 + 12 + 1 + 12 + 1 + 12  # = 82
_DIFF_STATUS_COL = 11


def _diff_header(show_status: bool) -> str:
    return _DIFF_HEADER + (f" {'Status':>{_DIFF_STATUS_COL}}" if show_status else "")


def _diff_rule_width(show_status: bool) -> int:
    return _DIFF_RULE_WIDTH + (_DIFF_STATUS_COL + 1 if show_status else 0)


def _format_diff_row(row: DiffRow, *, show_status: bool = False) -> str:
    if row.valuable:
        mv = _fmt_signed_money(row.delta_market_value, flag=row.estimated)
        cost = _fmt_signed_money(row.delta_cost)
        pnl = _fmt_signed_money(row.delta_pnl)
    else:
        mv = cost = pnl = "—"  # em dash for all three when unpriceable
    base = (
        f"{row.isin:<14} {row.name:<28} "
        f"{mv:>12} {cost:>12} {pnl:>12}"
    )
    if show_status:
        base += f" {diff_row_status(row).value:>{_DIFF_STATUS_COL}}"
    return base


def _cmd_performance_diff(
    db_path: str,
    config_path: str,
    *,
    end: str,
    start: str,
    sort_by: str = "isin",
    reverse: bool = False,
    show_status: bool = False,
    explain: bool = False,
    currency_meta_path: str = DEFAULT_CURRENCY_META,
    isins: list[str] | None = None,
) -> int:
    show_status = show_status or explain
    timeline = _require_timeline(db_path, config_path, isins)
    if timeline is None:
        return 0

    start_rows = _build_endpoint_rows(db_path, config_path, currency_meta_path, timeline, start)
    end_rows = _build_endpoint_rows(db_path, config_path, currency_meta_path, timeline, end)

    rows = _diff_rows(start_rows, end_rows)
    if not rows:
        print(f"No holdings in window {start} → {end}")
        return 0

    rows = sort_diff_rows(rows, sort_by=sort_by, reverse=reverse)

    valuable = [r for r in rows if r.valuable]
    total_mv: float | None = (
        sum(r.delta_market_value for r in valuable if r.delta_market_value is not None)
        if valuable
        else None
    )
    total_cost = sum(r.delta_cost for r in valuable)
    total_row = DiffRow(
        isin="TOTAL",
        name="",
        delta_market_value=total_mv,
        delta_cost=total_cost,
        estimated=any(r.estimated for r in valuable),
    )

    excluded = [r.isin for r in rows if not r.valuable]

    print(
        f"\n{_subject_phrase(config_path, isins, default='Performance')} change "
        f"{start} → {end} (EUR)"
    )
    print(_diff_header(show_status))
    print("-" * _diff_rule_width(show_status))
    for row in rows:
        print(_format_diff_row(row, show_status=show_status))
    print("-" * _diff_rule_width(show_status))
    print(_format_diff_row(total_row, show_status=show_status))

    estimated = [r for r in rows if r.estimated and r.valuable]
    if estimated:
        print(
            "\n~ ΔMktVal estimated: at least one window endpoint used a "
            "carried-forward close (fetch to refresh)."
        )
    if excluded:
        print(
            "\n⚠ excluded from TOTAL (held but unpriceable at an endpoint): "
            + ", ".join(sorted(excluded))
        )
    if explain:
        print(
            "\nProvenance (--explain): reading-A — each endpoint valued at its own prices"
            " (shares × close × FX; carry-forward if no close on the day)."
        )
    return 0


def _cmd_performance(
    db_path: str,
    config_path: str,
    *,
    as_of: str,
    sort_by: str = "isin",
    reverse: bool = False,
    show_status: bool = False,
    explain: bool = False,
    currency_meta_path: str = DEFAULT_CURRENCY_META,
    isins: list[str] | None = None,
    chart: str | None = None,
    chart_metrics: list[str] | None = None,
) -> int:
    show_status = show_status or explain  # --explain implies status visibility (ADR-0014)
    timeline = _require_timeline(db_path, config_path, isins)
    if timeline is None:
        return 0

    rows, holdings = _snapshot(db_path, config_path, currency_meta_path, timeline, as_of)
    if not rows:
        print(f"No holdings as of {as_of}")
        return 0

    excluded = [row.isin for row in rows if not row.valuable]
    _assign_pnl_contributions(rows)
    rows = sort_rows(rows, sort_by=sort_by, reverse=reverse)

    total = _total_row(rows, holdings, as_of, db_path)
    total.pnl_contribution = None if not total.pnl else 100.0

    quiet = chart is not None
    if not quiet:
        print(f"\n{_subject_phrase(config_path, isins)} performance as of {as_of} (EUR)")
        print(_header(show_status))
        print("-" * _rule_width(show_status))
        for row in rows:
            print(_format_row(row, show_status=show_status))
        print("-" * _rule_width(show_status))
        print(_format_row(total, show_status=show_status))

    estimated = [row for row in rows if row.estimated]
    if not quiet and any(row.short_history for row in rows):
        print("\n* < 1y or short history — annualized figures (Vol, CAGR) extrapolated")
    if estimated:
        dates = {row.price_date for row in estimated}
        if len(dates) == 1:
            price_date = dates.pop()
            assert price_date is not None  # estimated rows always carry one
            stale = _window_days(price_date, as_of)
            scope = (
                "all holdings"
                if len(estimated) == len(rows)
                else f"{len(estimated)} holdings"
            )
            print(
                f"\n~ MktVal estimated: no close on {as_of} — freshest data is "
                f"{price_date} ({stale}d stale) for {scope} (fetch to refresh)."
            )
        else:
            print(
                f"\n~ MktVal estimated from the latest price before {as_of} "
                f"(no close on the as-of day — fetch to refresh):"
            )
            for row in sorted(estimated, key=lambda r: r.isin):
                assert row.price_date is not None  # estimated rows always carry one
                stale = _window_days(row.price_date, as_of)
                print(f"    {row.isin}  {row.price_date} ({stale}d stale)")
    if excluded:
        print(
            f"\n⚠ excluded from TOTAL (no price/FX on or before {as_of}): "
            + ", ".join(sorted(excluded))
        )

    if not quiet and explain:
        print("\nProvenance (--explain) — reconstructed from source, not a log:")
        for row in rows:
            for line in render_row_explain(row):
                print(line)
        for line in render_row_explain(total):
            print(line)
    if chart is not None:
        metrics = chart_metrics or ["pnl"]
        if "pweight" in metrics:
            _assign_cost_weights(rows, _whole_book_cost(db_path, config_path, isins, rows, as_of))
        _render_snapshot_chart(rows, metrics, as_of, chart)
    return 0


# ---------------------------------------------------------------------------
# Series mode (ADR-0030): one TOTAL row per trading day over the window.
# ---------------------------------------------------------------------------


_SERIES_HEADER = (
    f"\n{'Date':<12} {'MktVal€':>13} {'Cost€':>13} {'P&L€':>13} "
    f"{'P&L%':>9} {'XIRR':>8} {'CAGR':>8} {'TWR':>8} {'Daily TWR':>10} "
    f"{'Vol':>8} {'MaxDD':>8} {'WTER':>8} {'Fee€/yr':>10}"
)
_SERIES_RULE_WIDTH = len(_SERIES_HEADER.lstrip("\n"))


@dataclass
class SeriesPoint:
    """One trading day's portfolio TOTAL plus series-only columns (ADR-0031, ADR-0040)."""

    day: str
    total: PerformanceRow
    weighted_ter: float | None  # market-value-weighted TER, in percent
    annual_cost: float | None  # estimated EUR/yr in fees at that day's MktVal
    daily_twr: float | None  # that day's time-weighted sub-period return (ADR-0040)


def _ter_by_isin(config_path: str, isins: list[str]) -> dict[str, float | None]:
    """TER (percent) per ISIN from config metadata; None where unset (ADR-0007)."""
    config = ConfigManager(config_path)
    result: dict[str, float | None] = {}
    for isin in isins:
        ter = (config.get(isin) or {}).get("ter")
        result[isin] = float(ter) if isinstance(ter, (int, float)) else None
    return result


def _weighted_ter_cost(
    rows: list[PerformanceRow], ter_by_isin: dict[str, float | None]
) -> tuple[float | None, float | None]:
    """Command-row adapter for the shared fee primitive."""
    return weighted_ter_cost(
        (
            ter_by_isin.get(row.isin),
            row.market_value if row.valuable else None,
        )
        for row in rows
    )


def _daily_twr(
    holdings: list[HoldingSeries], day: str, db_path: str
) -> float | None:
    """The book's time-weighted sub-period return dated ``day``, or None.

    Same ``wealth_and_returns`` series cumulative TWR chain-links (ADR-0040).
    """
    valuable = [series for series in holdings if _value_on(series, day, db_path) is not None]
    if not valuable:
        return None
    first_day = min(series.events[0].date for series in valuable)
    _wealth, returns = _wealth_and_returns(
        _aggregate_series(valuable, first_day, day, db_path)
    )
    for dated, ret in reversed(returns):
        if dated == day:
            return ret
    return None


def _format_series_row(point: SeriesPoint) -> str:
    """One dated TOTAL row; ~ flags a carried-forward close, * a short history."""
    row = point.total
    flag = row.short_history
    return (
        f"{point.day:<12} "
        f"{_fmt_money(row.market_value, flag=row.estimated):>13} "
        f"{_fmt_money(row.cost):>13} {_fmt_money(row.pnl):>13} "
        f"{_fmt_pct(row.pnl_pct, scaled=True, decimals=2):>9} "
        f"{_fmt_pct(row.xirr):>8} {_fmt_pct(row.cagr, flag=flag):>8} "
        f"{_fmt_pct(row.twr):>8} {_fmt_signed_pct(point.daily_twr):>10} "
        f"{_fmt_pct(row.volatility, flag=flag):>8} {_fmt_pct(row.max_drawdown):>8} "
        f"{_fmt_ter(point.weighted_ter):>8} {_fmt_money(point.annual_cost):>10}"
    )


def _fmt_ter(ter: float | None) -> str:
    """Weighted TER as ``x.xxx%``; n/a when no held holding has TER metadata."""
    return "n/a" if ter is None else f"{ter:.3f}%"


def _trading_days(
    db_path: str, timeline: dict[str, list[PositionEvent]], start: str, end: str
) -> list[str]:
    """Sorted days with a close in the DB within ``[start, end]`` across held ISINs.

    The price data defines a trading day, so weekends and market holidays (no
    close) drop out with no hardcoded calendar. A day that predates the first
    holding is dropped later, when its snapshot has nothing valuable.
    """
    days: set[str] = set()
    for isin in timeline:
        dates, _closes = load_price_series(db_path, isin, end)
        days.update(d for d in dates if start <= d)
    return sorted(days)


def _series_point(
    db_path: str,
    config_path: str,
    currency_meta_path: str,
    timeline: dict[str, list[PositionEvent]],
    ter_by_isin: dict[str, float | None],
    day: str,
) -> SeriesPoint | None:
    """The day's TOTAL + weighted-TER columns, or None when nothing is valuable.

    The TOTAL comes from the same ``_snapshot`` + ``_total_row`` path as
    ``_snapshot_total`` (and thus ``performance --as-of <day>``), so the shared
    columns stay identical; the TER columns are computed from the same per-ISIN
    rows in one snapshot pass.
    """
    rows, holdings = _snapshot(db_path, config_path, currency_meta_path, timeline, day)
    if not any(row.valuable for row in rows):
        return None
    total = _total_row(rows, holdings, day, db_path)
    weighted_ter, annual_cost = _weighted_ter_cost(rows, ter_by_isin)
    return SeriesPoint(
        day=day,
        total=total,
        weighted_ter=weighted_ter,
        annual_cost=annual_cost,
        daily_twr=_daily_twr(holdings, day, db_path),
    )


def _series_rows(
    db_path: str,
    config_path: str,
    currency_meta_path: str,
    timeline: dict[str, list[PositionEvent]],
    *,
    start: str,
    end: str,
) -> list[SeriesPoint]:
    """One ``SeriesPoint`` per trading day in the window, cumulative since inception.

    Each point's TOTAL is the same row ``performance --as-of <day>`` prints. Days
    with nothing valuable are skipped.
    """
    ter_by_isin = _ter_by_isin(config_path, list(timeline))
    result: list[SeriesPoint] = []
    for day in _trading_days(db_path, timeline, start, end):
        point = _series_point(
            db_path, config_path, currency_meta_path, timeline, ter_by_isin, day
        )
        if point is not None:
            result.append(point)
    return result


def _cmd_performance_series(
    db_path: str,
    config_path: str,
    *,
    as_of: str,
    n: int,
    reverse: bool = False,
    currency_meta_path: str = DEFAULT_CURRENCY_META,
    isins: list[str] | None = None,
    chart: str | None = None,
    chart_metrics: list[str] | None = None,
    all_holdings: bool = False,
    chart_overlay: bool = False,
    chart_split: str | None = None,
    chart_split_panel: str = "drawdown",
) -> int:
    timeline = _require_timeline(db_path, config_path, isins)
    if timeline is None:
        return 0

    start = (date.fromisoformat(as_of) - timedelta(days=n)).isoformat()
    rows = _series_rows(db_path, config_path, currency_meta_path, timeline, start=start, end=as_of)
    if not rows:
        print(f"No priced trading days in window {start} → {as_of}")
        return 0
    if reverse:
        rows = list(reversed(rows))

    quiet = chart is not None
    if not quiet:
        print(
            f"\n{_subject_phrase(config_path, isins)} performance series "
            f"{start} → {as_of} (EUR, cumulative since inception)"
        )
        print(_SERIES_HEADER)
        print("-" * _SERIES_RULE_WIDTH)
        for point in rows:
            print(_format_series_row(point))

        if any(point.total.short_history for point in rows):
            print("\n* < 1y or short history — annualized figures (Vol, CAGR) extrapolated")
        if any(point.total.estimated for point in rows):
            print(
                "\n~ MktVal carried forward from an earlier close on flagged days "
                "(no close on the day itself — fetch to refresh)."
            )
        if any(point.daily_twr is not None for point in rows):
            print(
                "\nDaily TWR is that day's time-weighted return (the increment that "
                "compounds into TWR); a gap-bridged period, not always one calendar day."
            )
        if any(point.weighted_ter is not None for point in rows):
            print(
                "\nWTER = market-value-weighted TER; Fee€/yr = WTER × MktVal. "
                "Holdings without TER metadata contribute 0 (dilutes)."
            )
    metrics = chart_metrics or ["pnl"]
    if chart is not None and chart_split in _SPLIT_WHOLE_BOOK_TOP:
        top = {p.day: _row_metric_value(p.total, chart_split) for p in rows}
        panel_top: dict[str, float | None] | None = None
        if chart_split_panel == "vsbench":
            panel_top = _best_benchmark_gap(
                db_path, currency_meta_path, as_of, [p.day for p in rows]
            )
        elif chart_split_panel != "drawdown":
            panel_top = {p.day: _row_metric_value(p.total, chart_split_panel) for p in rows}
        _render_split_pnl_chart(
            [_SplitDay(p.day, 0.0, 0.0, ()) for p in rows], chart, metric=chart_split,
            panel=chart_split_panel, panel_series=panel_top, top_series=top,
        )
    elif chart is not None and chart_split is not None:
        per_isin_pnl = _per_isin_series(
            db_path, config_path, currency_meta_path, timeline,
            start=start, end=as_of, metrics=_SPLIT_FETCH[chart_split],
        )
        pnl_eur = per_isin_pnl["pnl_eur"]
        if chart_split == "pnl":
            split = _split_pnl_pct(pnl_eur, per_isin_pnl["cost"])
        elif chart_split == "value":
            split = _split_pnl(pnl_eur, per_isin_pnl["value"])
        else:
            split = _split_pnl(pnl_eur)
        panel_series: dict[str, float | None] | None
        if chart_split_panel == "drawdown":
            panel_series = None
        elif chart_split_panel == "vsbench":
            panel_series = _best_benchmark_gap(
                db_path, currency_meta_path, as_of, [p.day for p in rows]
            )
        else:
            panel_series = {p.day: _row_metric_value(p.total, chart_split_panel) for p in rows}
        _render_split_pnl_chart(
            split, chart, metric=chart_split, panel=chart_split_panel,
            panel_series=panel_series,
        )
    elif chart is not None:
        if all_holdings:
            # One line per holding (whole book, or the --isin subset). pweight's
            # denominator is the WHOLE book, so a subset needs the unrestricted
            # timeline reloaded per day (ADR-0047).
            full_timeline = (
                _require_timeline(db_path, config_path, None)
                if "pweight" in metrics and isins is not None
                else None
            )
            per_isin_all = _per_isin_series(
                db_path, config_path, currency_meta_path, timeline,
                start=start, end=as_of, metrics=metrics, full_timeline=full_timeline,
            )
            all_isins = {isin_ for m_data in per_isin_all.values() for isin_ in m_data}
            names = {isin_: _etf_name(config_path, isin_) or isin_ for isin_ in all_isins}
            _PORTFOLIO_KEY = "__portfolio__"
            chrono = list(reversed(rows)) if reverse else rows
            for metric in metrics:
                pts = [
                    (p.day, v) for p in chrono
                    if (v := _row_metric_value(p.total, metric)) is not None
                ]
                if pts:
                    per_isin_all.setdefault(metric, {})[_PORTFOLIO_KEY] = pts
            names[_PORTFOLIO_KEY] = "Portfolio (total)"
            _render_holdings_series_chart(
                per_isin_all, names, metrics, start, as_of, chart, overlay=chart_overlay
            )
        else:
            # A single combined total line (whole book or the --isin subset).
            # pweight here only survives gating for a single --isin, whose total
            # IS that fund — its book share needs the unrestricted book per day.
            if "pweight" in metrics:
                full_timeline = _require_timeline(db_path, config_path, None)
                if full_timeline is not None:
                    for point in rows:
                        _assign_cost_weights(
                            [point.total], _book_cost_on(full_timeline, point.day)
                        )
            # The chart always reads chronological order regardless of --reverse.
            chrono = list(reversed(rows)) if reverse else rows
            _render_series_chart(chrono, metrics, chart, overlay=chart_overlay)
    return 0


# ---------------------------------------------------------------------------
# Metrics mode (ADR-0033, Phase A): a portfolio-level extended risk report.
# ---------------------------------------------------------------------------


_METRIC_LABEL = 21


def _metric_line(label: str, value: str, *, note: str = "") -> str:
    tail = f"   {note}" if note else ""
    return f"    {label:<{_METRIC_LABEL}} {value:>12}{tail}"


def _fmt_ratio(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.2f}"


def _fmt_signed_pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100.0:+.2f}%"


def _fmt_duration(days: int | None) -> str:
    return "n/a" if days is None else f"{days:,}d"


def _maxdd_duration_note(ext: ExtendedMetrics) -> str:
    if ext.max_dd_peak_date is None:  # no drawdown at all
        return "no drawdown"
    if ext.max_dd_ongoing:
        return f"peak {ext.max_dd_peak_date} → still underwater at {ext.max_dd_recovery_date}"
    return f"peak {ext.max_dd_peak_date} → recovery {ext.max_dd_recovery_date}"


def _render_metrics(
    as_of: str,
    total: PerformanceRow,
    ext: ExtendedMetrics,
    *,
    subject: str = "Portfolio",
) -> list[str]:
    """The portfolio metrics report as a list of printable lines (pure, testable)."""
    return [
        f"\n{subject} metrics as of {as_of} (EUR)",
        "",
        "  Value",
        _metric_line("MktVal€", _fmt_money(total.market_value, flag=total.estimated)),
        _metric_line("Cost€", _fmt_money(total.cost)),
        _metric_line(
            "P&L€", _fmt_money(total.pnl), note=_fmt_pct(total.pnl_pct, scaled=True, decimals=2)
        ),
        "",
        "  Return",
        _metric_line("XIRR (money-weighted)", _fmt_pct(total.xirr)),
        _metric_line("CAGR", _fmt_pct(total.cagr, flag=total.short_history)),
        _metric_line("TWR (time-weighted)", _fmt_pct(total.twr)),
        "",
        "  Risk / drawdown",
        _metric_line("Volatility (ann.)", _fmt_pct(total.volatility, flag=total.short_history)),
        _metric_line("Max Drawdown", _fmt_pct(ext.max_drawdown)),
        _metric_line(
            "MaxDD Duration",
            _fmt_duration(ext.max_dd_duration_days),
            note=_maxdd_duration_note(ext),
        ),
        _metric_line(
            "Days Since High",
            _fmt_duration(ext.days_since_high),
            note="at high" if ext.days_since_high == 0 else "",
        ),
        _metric_line(
            "Current Drawdown",
            _fmt_pct(ext.current_drawdown),
            note="at high" if ext.current_drawdown == 0 else "",
        ),
        _metric_line("Underwater (total)", _fmt_duration(ext.underwater_days)),
        _metric_line("Ulcer Index", _fmt_pct(ext.ulcer_index)),
        _metric_line("Recovery Factor", _fmt_ratio(ext.recovery_factor)),
        "",
        "  Extremes",
        _metric_line("Best Day", _fmt_signed_pct(ext.best_day), note=ext.best_day_date or ""),
        _metric_line("Worst Day", _fmt_signed_pct(ext.worst_day), note=ext.worst_day_date or ""),
        _metric_line(
            "Best Month", _fmt_signed_pct(ext.best_month), note=ext.best_month_label or ""
        ),
        _metric_line(
            "Worst Month", _fmt_signed_pct(ext.worst_month), note=ext.worst_month_label or ""
        ),
        _metric_line("Max Gain / Max Loss", _fmt_ratio(ext.gain_loss_ratio)),
        _metric_line("Hit Rate", _fmt_pct(ext.hit_rate)),
        _metric_line("CVaR 5% (daily)", _fmt_signed_pct(ext.cvar_5)),
        "",
        "  Trailing returns (time-weighted)",
        _metric_line("1 Month", _fmt_signed_pct(ext.trailing_1m)),
        _metric_line("3 Months", _fmt_signed_pct(ext.trailing_3m)),
        _metric_line("6 Months", _fmt_signed_pct(ext.trailing_6m)),
    ]


def _metrics_snapshot(
    db_path: str,
    config_path: str,
    currency_meta_path: str,
    timeline: dict[str, list[PositionEvent]],
    day: str,
) -> tuple[list[PerformanceRow], PerformanceRow, ExtendedMetrics] | None:
    """The day's per-ISIN rows, portfolio TOTAL, and extended metrics — or None.

    None when no held ISIN is priceable on ``day`` (so a series skips it). The
    extended metrics measure exactly the value/contribution series ``total.twr``
    comes from — the same valuable set, first_day, and ``_aggregate_series`` call
    ``_total_row`` uses.
    """
    rows, holdings = _snapshot(db_path, config_path, currency_meta_path, timeline, day)
    if not any(row.valuable for row in rows):
        return None
    total = _total_row(rows, holdings, day, db_path)
    valuable = [series for series in holdings if _value_on(series, day, db_path) is not None]
    first_day = min((series.events[0].date for series in valuable), default=day)
    points = _aggregate_series(valuable, first_day, day, db_path)
    ext = extended_metrics(points, total.twr)
    return rows, total, ext


def _cmd_performance_metrics(
    db_path: str,
    config_path: str,
    *,
    as_of: str,
    currency_meta_path: str = DEFAULT_CURRENCY_META,
    isins: list[str] | None = None,
) -> int:
    timeline = _require_timeline(db_path, config_path, isins)
    if timeline is None:
        return 0

    snapshot = _metrics_snapshot(db_path, config_path, currency_meta_path, timeline, as_of)
    if snapshot is None:
        print(f"No priceable holdings as of {as_of}")
        return 0
    rows, total, ext = snapshot

    for line in _render_metrics(as_of, total, ext, subject=_subject_phrase(config_path, isins)):
        print(line)

    if total.short_history:
        print("\n* < 1y or short history — annualized figures (Vol, CAGR) extrapolated")
    if total.estimated:
        print(
            "\n~ MktVal carried forward from an earlier close (no price on the as-of "
            "day itself — fetch to refresh)."
        )
    excluded = [row.isin for row in rows if not row.valuable]
    if excluded:
        print(
            f"\n⚠ excluded (no price/FX on or before {as_of}): " + ", ".join(sorted(excluded))
        )
    print(
        "\nDurations are calendar days (peak → recovery); MaxDD Duration is the deepest "
        "drawdown's, Days Since High counts from the current running peak (0 = at a new "
        "high). Best/Worst Day are single time-weighted return periods on the "
        "gap-bridged daily series; Best/Worst Month are calendar-month buckets of it "
        "(partial first/last months included). Trailing returns are time-weighted over "
        "each window ending at the latest valued day; a window predating inception shows "
        "n/a."
    )
    return 0


# ---------------------------------------------------------------------------
# Return-contribution view (ADR-0033): --contrib — each holding's Cariño-linked
# share of the book's time-weighted return, summing exactly to the TOTAL TWR.
# ---------------------------------------------------------------------------


_CONTRIB_HEADER = f"\n{'ISIN':<14} {'Fund':<28} {'TWR':>8} {'Weight':>8} {'Ctr%':>8}"
_CONTRIB_RULE_WIDTH = len(_CONTRIB_HEADER.lstrip("\n"))


def _format_contrib_row(
    isin: str, name: str, twr: float | None, weight: float | None, contribution: float | None
) -> str:
    return (
        f"{isin:<14} {name[:28]:<28} {_fmt_signed_pct(twr):>8} "
        f"{_fmt_pct(weight, scaled=True):>8} {_fmt_signed_pct(contribution):>8}"
    )


def _cmd_performance_contrib(
    db_path: str,
    config_path: str,
    *,
    as_of: str,
    sort_by: str = "isin",
    reverse: bool = False,
    currency_meta_path: str = DEFAULT_CURRENCY_META,
    isins: list[str] | None = None,
) -> int:
    timeline = _require_timeline(db_path, config_path, isins)
    if timeline is None:
        return 0

    rows, holdings = _snapshot(db_path, config_path, currency_meta_path, timeline, as_of)
    if not any(row.valuable for row in rows):
        print(f"No priceable holdings as of {as_of}")
        return 0

    total = _total_row(rows, holdings, as_of, db_path)
    valuable_series = [s for s in holdings if _value_on(s, as_of, db_path) is not None]
    first_day = min((s.events[0].date for s in valuable_series), default=as_of)
    contributions = contribution_to_return(valuable_series, first_day, as_of, db_path)

    print(
        f"\n{_subject_phrase(config_path, isins, default='Per-holding')} return "
        f"contribution as of {as_of} (EUR)"
    )
    print(_CONTRIB_HEADER)
    print("-" * _CONTRIB_RULE_WIDTH)
    valuable_rows = [row for row in rows if row.valuable]
    for row in sort_rows(
        valuable_rows, sort_by=sort_by, reverse=reverse, ctr_by_isin=contributions
    ):
        weight = (
            100.0 * (row.market_value or 0.0) / total.market_value
            if total.market_value
            else None
        )
        contribution = None if contributions is None else contributions.get(row.isin)
        print(_format_contrib_row(row.isin, row.name, row.twr, weight, contribution))

    print("-" * _CONTRIB_RULE_WIDTH)
    total_contribution = None if contributions is None else sum(contributions.values())
    total_weight = 100.0 if total.market_value else None
    print(_format_contrib_row("TOTAL", "", total.twr, total_weight, total_contribution))

    excluded = [row.isin for row in rows if not row.valuable]
    if excluded:
        print(
            f"\n⚠ excluded (no price/FX on or before {as_of}): " + ", ".join(sorted(excluded))
        )
    if contributions is None:
        print("\nContribution unavailable: no priced sub-period, or a total loss (≤ −100%).")
    print(
        "\nCtr% is each holding's Cariño-linked share of the book's time-weighted return "
        "(ADR-0033); the column sums to the TOTAL TWR. TWR is each holding's own "
        "time-weighted return over its history; Weight is its current market-value share."
    )
    return 0


# ---------------------------------------------------------------------------
# Metrics series (ADR-0033): --metrics + --series N — one extended-metrics row
# per trading day, cumulative since inception (each row == --metrics that day).
# ---------------------------------------------------------------------------


_METRICS_SERIES_HEADER = (
    f"\n{'Date':<12} {'TWR':>7} {'MaxDD':>7} {'DDdur':>7} {'SinceHi':>8} "
    f"{'CurDD':>7} {'UnderTot':>9} {'Ulcer':>7} {'RecFac':>7} {'Best':>8} {'Worst':>8} {'G/L':>6}"
)
_METRICS_SERIES_RULE_WIDTH = len(_METRICS_SERIES_HEADER.lstrip("\n"))


def _format_metrics_series_row(day: str, total: PerformanceRow, ext: ExtendedMetrics) -> str:
    return (
        f"{day:<12} {_fmt_pct(total.twr):>7} {_fmt_pct(ext.max_drawdown):>7} "
        f"{_fmt_duration(ext.max_dd_duration_days):>7} "
        f"{_fmt_duration(ext.days_since_high):>8} "
        f"{_fmt_pct(ext.current_drawdown):>7} "
        f"{_fmt_duration(ext.underwater_days):>9} {_fmt_pct(ext.ulcer_index):>7} "
        f"{_fmt_ratio(ext.recovery_factor):>7} "
        f"{_fmt_signed_pct(ext.best_day):>8} {_fmt_signed_pct(ext.worst_day):>8} "
        f"{_fmt_ratio(ext.gain_loss_ratio):>6}"
    )


def _cmd_performance_metrics_series(
    db_path: str,
    config_path: str,
    *,
    as_of: str,
    n: int,
    reverse: bool = False,
    currency_meta_path: str = DEFAULT_CURRENCY_META,
    isins: list[str] | None = None,
) -> int:
    timeline = _require_timeline(db_path, config_path, isins)
    if timeline is None:
        return 0

    start = (date.fromisoformat(as_of) - timedelta(days=n)).isoformat()
    points: list[tuple[str, PerformanceRow, ExtendedMetrics]] = []
    for day in _trading_days(db_path, timeline, start, as_of):
        snapshot = _metrics_snapshot(db_path, config_path, currency_meta_path, timeline, day)
        if snapshot is not None:
            _rows, total, ext = snapshot
            points.append((day, total, ext))
    if not points:
        print(f"No priced trading days in window {start} → {as_of}")
        return 0
    if reverse:
        points = list(reversed(points))

    print(
        f"\n{_subject_phrase(config_path, isins)} metrics series "
        f"{start} → {as_of} (EUR, cumulative since inception)"
    )
    print(_METRICS_SERIES_HEADER)
    print("-" * _METRICS_SERIES_RULE_WIDTH)
    for day, total, ext in points:
        print(_format_metrics_series_row(day, total, ext))

    if any(total.estimated for _day, total, _ext in points):
        print(
            "\n~ some days' MktVal is carried forward from an earlier close "
            "(no price on the day itself — fetch to refresh)."
        )
    print(
        "\nDDdur/SinceHi/UnderTot are calendar days; a still-open drawdown's duration is "
        "measured to that day. SinceHi = days since the current running peak (0 = at a new "
        "high). CurDD = today's drawdown from that peak. Ulcer = RMS of daily drawdowns "
        "(depth and duration). UnderTot = cumulative days below a prior peak across all "
        "episodes (never resets). RecFac = TWR/|MaxDD|. "
        "Best/Worst are single time-weighted returns."
    )
    return 0


_CHART_METRIC_CHOICES = (
    "pnl", "pnl_eur", "xirr", "twr", "cagr", "vol", "maxdd", "value", "cost",
    "pweight", "ter", "fee_yr", "units", "avg", "last_px",
)

# Metrics whose per-share/native value is only meaningful for one fund.
_ISIN_ONLY_CHART_METRICS = frozenset({"units", "avg", "last_px"})
# Metrics that would be a constant (pweight) or re-derive ADR-0031's
# market-value-weighted WTER/Fee€/yr (ter/fee_yr) on the whole-portfolio total.
_HOLDING_ONLY_CHART_METRICS = frozenset({"pweight", "ter", "fee_yr"})

_CHART_METRIC_LABEL: dict[str, tuple[str, str, bool]] = {
    #              ylabel         title fragment          signed
    "pnl":     ("P&L %",          "P&L%",                  True),
    "pnl_eur": ("P&L €",         "P&L (EUR)",              True),
    "xirr":    ("XIRR %",        "XIRR %",                True),
    "twr":   ("TWR %",          "TWR %",                  True),
    "cagr":  ("CAGR %",         "CAGR %",                 True),
    "vol":   ("Volatility %",   "Volatility (ann. %)",    False),
    "maxdd": ("Max Drawdown %", "Max Drawdown %",         False),
    "value": ("Market Value €", "Market Value (EUR)",     False),
    "cost":  ("Cost Basis €",   "Cost Basis (EUR)",       False),
    "pweight": ("Book Weight %",  "Cost-Basis Book Weight %", False),
    "ter":     ("TER %",          "TER %",                   False),
    "fee_yr":  ("Fee €/yr",       "Estimated Fee (EUR/yr)",  False),
    "units":   ("Shares",         "Shares Held",             False),
    "avg":     ("Avg Cost €",     "Average Cost (EUR)",      False),
}


def _metric_label(metric: str, currency: str | None = None) -> tuple[str, str, bool]:
    """Chart (ylabel, title fragment, signed) triple for *metric*.

    ``last_px`` is native-currency (ADR-0046) and isn't in the static
    ``_CHART_METRIC_LABEL`` table since its unit varies by fund; gating
    guarantees it's only requested with ``--isin``, so *currency* is the one
    held fund's pinned quote currency.
    """
    if metric == "last_px":
        unit = currency or "?"
        return (f"Last Close ({unit})", f"Last Close ({unit})", False)
    return _CHART_METRIC_LABEL[metric]


def _row_metric_value(row: PerformanceRow, metric: str) -> float | None:
    """Extract the chart value for *metric* from *row* (scaled to display units)."""
    if metric == "pnl":
        return row.pnl_pct
    if metric == "pnl_eur":
        return row.pnl
    if metric == "xirr":
        return None if row.xirr is None else row.xirr * 100.0
    if metric == "twr":
        return None if row.twr is None else row.twr * 100.0
    if metric == "cagr":
        return None if row.cagr is None else row.cagr * 100.0
    if metric == "vol":
        return None if row.volatility is None else row.volatility * 100.0
    if metric == "maxdd":
        return None if row.max_drawdown is None else row.max_drawdown * 100.0
    if metric == "value":
        return row.market_value
    if metric == "cost":
        return row.cost
    if metric == "pweight":
        return row.cost_weight
    if metric == "ter":
        return row.ter
    if metric == "fee_yr":
        return annual_fee_estimate(row.ter, row.market_value)
    if metric == "units":
        return row.shares if row.shares > _SHARE_EPSILON else None
    if metric == "avg":
        return None if row.shares <= _SHARE_EPSILON else row.cost / row.shares
    if metric == "last_px":
        return row.last_close
    return None  # unreachable; exhaustive over _CHART_METRIC_CHOICES


def _per_isin_series(
    db_path: str,
    config_path: str,
    currency_meta_path: str,
    timeline: dict[str, list[PositionEvent]],
    *,
    start: str,
    end: str,
    metrics: list[str],
    full_timeline: dict[str, list[PositionEvent]] | None = None,
) -> dict[str, dict[str, list[tuple[str, float]]]]:
    """Per-ISIN, per-metric ``{metric: {isin: [(day, value), ...]}}`` over the window.

    Collects all metrics in a single snapshot pass per day to avoid redundant
    DB work. ``pweight``'s denominator is the WHOLE book's cost: pass
    ``full_timeline`` when *timeline* is an ``--isin`` subset (ADR-0047);
    unfiltered, *timeline* already covers the whole book so its own cost sum is
    the denominator.
    """
    result: dict[str, dict[str, list[tuple[str, float]]]] = {m: {} for m in metrics}
    for day in _trading_days(db_path, timeline, start, end):
        rows, _holdings = _snapshot(db_path, config_path, currency_meta_path, timeline, day)
        if "pweight" in metrics:
            book_cost = (
                sum(row.cost for row in rows)
                if full_timeline is None
                else _book_cost_on(full_timeline, day)
            )
            _assign_cost_weights(rows, book_cost)
        for row in rows:
            for metric in metrics:
                val = _row_metric_value(row, metric)
                if val is not None:
                    result[metric].setdefault(row.isin, []).append((day, val))
    return result


def _render_holdings_series_chart(
    all_data: dict[str, dict[str, list[tuple[str, float]]]],
    names: dict[str, str],
    metrics: list[str],
    start: str,
    end: str,
    output: str,
    *,
    overlay: bool = False,
) -> None:
    """Save a per-holding multi-line chart to *output*.

    ``all_data`` maps metric → {isin → [(day, value)]} as returned by
    ``_per_isin_series``. Default stacks one subplot per metric (holdings
    overlaid within each); ``overlay=True`` with multiple metrics collapses
    them onto a single shared panel — one line per holding×metric (ADR-0047).
    """
    if not any(all_data.values()):
        print("No valued days to chart")
        return

    palette = [
        "#e74c3c", "#3498db", "#2ecc71", "#f39c12", "#9b59b6",
        "#1abc9c", "#e67e22", "#34495e", "#c0392b", "#16a085",
    ]
    linestyles = ["-", "--", "-.", ":"]
    markers = ["o", "s", "^", "D", "v", "P", "X", "*"]

    _PORTFOLIO_KEY = "__portfolio__"
    all_isins: list[str] = sorted({
        isin for m_data in all_data.values() for isin in m_data
        if isin != _PORTFOLIO_KEY
    })

    # Shared x-axis: union of all days across all metrics and ISINs
    all_days_set: set[str] = set()
    for m_data in all_data.values():
        for pts in m_data.values():
            all_days_set.update(d for d, _ in pts)
    all_days = sorted(all_days_set)
    day_idx = {day: i for i, day in enumerate(all_days)}

    if overlay and len(metrics) > 1:
        _render_holdings_overlay(
            all_data, names, metrics, all_isins, all_days, day_idx,
            palette, linestyles, markers, start, end, output,
        )
        return

    n = len(metrics)
    fig, axes = plt.subplots(n, 1, figsize=(13, 4.5 * n), sharex=True, squeeze=False)

    for ax, metric in zip(axes[:, 0], metrics, strict=True):
        ylabel, title_frag, signed = _CHART_METRIC_LABEL[metric]
        m_data = all_data.get(metric, {})

        for idx, isin in enumerate(all_isins):
            pts = m_data.get(isin) or []
            if not pts:
                continue
            xs = [day_idx[d] for d, _ in pts]
            values = [v for _, v in pts]
            color = palette[idx % len(palette)]
            linestyle = linestyles[(idx // len(palette)) % len(linestyles)]
            marker = markers[idx % len(markers)]
            markevery = max(1, len(xs) // 8)
            label = names.get(isin) or isin
            ax.plot(
                xs, values,
                color=color, linewidth=1.4, linestyle=linestyle,
                marker=marker, markersize=4, markevery=markevery,
                label=label,
            )

        port_pts = m_data.get(_PORTFOLIO_KEY) or []
        if port_pts:
            xs = [day_idx[d] for d, _ in port_pts if d in day_idx]
            values = [v for d, v in port_pts if d in day_idx]
            ax.plot(
                xs, values,
                color="#2c3e50", linewidth=2.2, linestyle="-", zorder=10,
                label=names.get(_PORTFOLIO_KEY, "Portfolio"),
            )

        all_values = [v for isin, pts in m_data.items() for _, v in pts if isin != _PORTFOLIO_KEY]
        if all_values:
            _focus_ylim(ax, all_values, signed=signed)
        if signed:
            ax.axhline(0, color="#555555", linewidth=0.8, linestyle="--")
        ax.set_ylabel(ylabel, fontsize=9)
        ax.set_title(title_frag, fontsize=10, loc="left")
        ax.legend(fontsize=7, loc="best", framealpha=0.7)
        ax.grid(True, which="major", linestyle="--", linewidth=0.4, alpha=0.5)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)

    bottom_ax = axes[-1, 0]
    n_ticks = min(10, len(all_days))
    step = max(1, len(all_days) // n_ticks)
    tick_positions = list(range(0, len(all_days), step))
    bottom_ax.set_xticks(tick_positions)
    bottom_ax.set_xticklabels(
        [all_days[i] for i in tick_positions], rotation=30, ha="right", fontsize=8
    )

    fig.suptitle(f"Holdings — {start} → {end}", fontsize=11)
    plt.tight_layout()
    plt.savefig(output, dpi=150)
    plt.close(fig)
    print(f"Chart saved to {output}")


_SPLIT_TOP_K = 5  # how many biggest winners the concentration panel cumulates


class _SplitDay(NamedTuple):
    """One day of the profit/loss split over the valued holdings.

    ``gains``/``losses`` sum EUR P&L per side; ``top_gains[k-1]`` is the P&L of the
    *k* biggest winners together (all of them once fewer than *k* are in profit).
    """

    day: str
    gains: float
    losses: float
    top_gains: tuple[float, ...]
    total: float | None = None  # set when gains + losses is not the net (ratio metrics)

    @property
    def net(self) -> float:
        """Net over both sides (sum of the sides unless *total* overrides it)."""
        return self.gains + self.losses if self.total is None else self.total

    def top_share(self, k: int) -> float | None:
        """Share of the profit side's P&L from the *k* biggest winners, in %."""
        return self.top_gains[k - 1] / self.gains * 100.0 if self.gains > 0.0 else None


def _split_pnl(
    pnl: dict[str, list[tuple[str, float]]],
    amount: dict[str, list[tuple[str, float]]] | None = None,
) -> list[_SplitDay]:
    """Chronological per-day split of per-holding EUR P&L into profit and loss sides.

    ``gains`` sums the holdings whose P&L is above zero that day, ``losses`` those
    below zero (≤ 0); a holding at exactly zero is on neither side. A holding flips
    side as it crosses zero, so the lines can jump without any position change.

    The side is always decided by the sign of ``pnl``; *amount* (per-holding series
    of another additive metric, e.g. market value) is what gets summed per side,
    defaulting to the P&L itself.
    """
    winners: dict[str, list[float]] = {}
    losses: dict[str, float] = {}
    for isin_, points in pnl.items():
        by_day = None if amount is None else dict(amount.get(isin_, []))
        for day, value in points:
            day_winners = winners.setdefault(day, [])
            summed = value if by_day is None else by_day.get(day)
            if summed is None:
                continue
            if value > 0.0:
                day_winners.append(summed)
            elif value < 0.0:
                losses[day] = losses.get(day, 0.0) + summed
    return [
        _SplitDay(
            day,
            sum(day_winners),
            losses.get(day, 0.0),
            tuple(
                sum(sorted(day_winners, reverse=True)[:k])
                for k in range(1, _SPLIT_TOP_K + 1)
            ),
        )
        for day, day_winners in sorted(winners.items())
    ]


def _split_pnl_pct(
    pnl: dict[str, list[tuple[str, float]]], cost: dict[str, list[tuple[str, float]]]
) -> list[_SplitDay]:
    """Per-day P&L % on cost for the profit side, the loss side and the whole book.

    Each side is its holdings' summed P&L over their summed cost (cost-weighted, not
    an average of percentages). Days with no cost basis are dropped.
    """
    sides: dict[str, list[float]] = {}  # day -> [gain_pnl, gain_cost, loss_pnl, loss_cost]
    for isin_, points in pnl.items():
        cost_by_day = dict(cost.get(isin_, []))
        for day, value in points:
            basis = cost_by_day.get(day)
            if basis is None:
                continue
            acc = sides.setdefault(day, [0.0, 0.0, 0.0, 0.0])
            if value > 0.0:
                acc[0] += value
                acc[1] += basis
            elif value < 0.0:
                acc[2] += value
                acc[3] += basis
    zero_top = (0.0,) * _SPLIT_TOP_K
    return [
        _SplitDay(
            day,
            acc[0] / acc[1] * 100.0 if acc[1] > 0.0 else 0.0,
            acc[2] / acc[3] * 100.0 if acc[3] > 0.0 else 0.0,
            zero_top,
            total=(acc[0] + acc[2]) / (acc[1] + acc[3]) * 100.0,
        )
        for day, acc in sorted(sides.items())
        if acc[1] + acc[3] > 0.0
    ]


# metric → (top-panel ylabel, drawdown ylabel); concentration panel only for additive metrics
_SPLIT_LABELS = {
    "pnl_eur": ("Unrealized P&L (EUR)", "Net P&L below peak (EUR)"),
    "value": ("Market value (EUR)", "Total value below peak (EUR)"),
    "pnl": ("P&L on cost (%)", "Net P&L % below peak (pp)"),
}
# per-holding series each split metric needs from _per_isin_series
_SPLIT_FETCH = {
    "pnl_eur": ["pnl_eur"],
    "value": ["pnl_eur", "value"],
    "pnl": ["pnl_eur", "cost"],
}


# whole-book columns selectable for the middle panel (besides the default drawdown)
_SPLIT_PANEL_METRICS = ("pnl", "pnl_eur", "xirr", "twr", "cagr", "vol", "maxdd", "value", "cost")
_SPLIT_PANEL_CHOICES = ("drawdown", *_SPLIT_PANEL_METRICS, "vsbench")
# top-panel metrics with no profit/loss sides (ratios and path stats don't sum per side):
# the top panel is the whole-book line alone and the concentration panel is dropped
_SPLIT_WHOLE_BOOK_TOP = ("xirr", "twr", "cagr", "vol", "maxdd", "cost")
_SPLIT_TOP_CHOICES = (*sorted(_SPLIT_LABELS), *_SPLIT_WHOLE_BOOK_TOP)


def _best_benchmark_gap(
    db_path: str,
    currency_meta_path: str,
    as_of: str,
    days: list[str],
) -> dict[str, float | None]:
    """Day → book minus best default benchmark, in pp of cumulative return.

    The same lines ``benchmark --chart`` draws: cumulative return (%) from the first
    date of the book's return history, for the book and for each benchmark over the
    book's return days. Each day the benchmark with the highest cumulative return is
    the best one. A day without a book point or any benchmark point maps to ``None``.
    """
    port = dict(wealth_pct(portfolio_return_series(db_path, currency_meta_path, as_of)))
    best: dict[str, float] = {}
    for isin in DEFAULT_BENCHMARK_LABELS:
        bench = eur_return_series(db_path, isin, as_of, currency_meta_path)
        for day, value in wealth_pct([(d, r) for d, r in bench if d in port]):
            best[day] = max(value, best.get(day, value))
    return {
        day: port[day] - best[day] if day in port and day in best else None for day in days
    }


def _render_split_pnl_chart(
    split: list[_SplitDay],
    output: str,
    *,
    metric: str = "pnl_eur",
    panel: str = "drawdown",
    panel_series: dict[str, float | None] | None = None,
    top_series: dict[str, float | None] | None = None,
) -> None:
    """Save the profit/loss split chart: metric by side, middle panel, gain concentration.

    The middle panel is the net drawdown unless *panel* names a whole-book column,
    in which case *panel_series* (day → value in display units) is plotted instead.
    With *top_series* (day → value, for metrics that don't split by side) the top
    panel is that whole-book line alone and the concentration panel is dropped; the
    drawdown panel is then the line's own drawdown below its running peak.
    """
    if not split:
        print("No valued days to chart")
        return
    days = [point.day for point in split]
    xs = list(range(len(days)))
    net: list[float | None] = [point.net for point in split]
    if top_series is not None:
        net = [top_series.get(d) for d in days]
        top_label, _, signed = _CHART_METRIC_LABEL[metric]
        dd_label = f"{top_label} below peak"
    else:
        top_label, dd_label = _SPLIT_LABELS[metric]
    with_concentration = metric != "pnl" and top_series is None
    ratios = [3, 1.2, 1.2] if with_concentration else [3, 1.2]
    fig, axes = plt.subplots(
        len(ratios), 1, figsize=(12, 10 if with_concentration else 8), sharex=True,
        gridspec_kw={"height_ratios": ratios},
    )
    ax, ax_d = axes[0], axes[1]
    ax_c = axes[2] if with_concentration else axes[1]
    if top_series is None:
        ax.fill_between(xs, [p.gains for p in split], 0.0, color="#2ecc71", alpha=0.35,
                        label="Holdings in profit")
        ax.fill_between(xs, [p.losses for p in split], 0.0, color="#e74c3c", alpha=0.35,
                        label="Holdings in loss")
        ax.plot(xs, net, color="#2c3e50", linewidth=1.8, label="Net P&L")
        ax.axhline(0, color="#555555", linewidth=0.8, linestyle="--")
        ax.legend(fontsize=9, loc="upper left", framealpha=0.7)
    else:
        known = [(i, v) for i, v in enumerate(net) if v is not None]
        ax.plot([i for i, _ in known], [v for _, v in known], color="#2c3e50", linewidth=1.8)
        if signed:
            ax.axhline(0, color="#555555", linewidth=0.8, linestyle="--")
    ax.set_ylabel(top_label, fontsize=9)

    peak = float("-inf")
    drawdown: list[float | None] = []
    for value in net:
        if value is None:
            drawdown.append(None)
            continue
        peak = max(peak, value)
        drawdown.append(value - peak)
    if panel == "drawdown":
        ax_d.fill_between(xs, [0.0 if v is None else v for v in drawdown], 0.0,
                          color="#e67e22", alpha=0.4)
        ax_d.set_ylabel(dd_label, fontsize=9)
    else:
        points = [(i, (panel_series or {}).get(d)) for i, d in enumerate(days)]
        points = [(i, v) for i, v in points if v is not None]
        ax_d.plot([i for i, _ in points], [v for _, v in points], color="#e67e22", linewidth=1.5)
        if panel == "vsbench":
            ax_d.axhline(0, color="#555555", linewidth=0.8, linestyle="--")
            ax_d.set_ylabel("Book − best benchmark (pp)", fontsize=9)
        else:
            if _CHART_METRIC_LABEL[panel][2]:
                ax_d.axhline(0, color="#555555", linewidth=0.8, linestyle="--")
            ax_d.set_ylabel(_CHART_METRIC_LABEL[panel][0], fontsize=9)

    for k in range(1, _SPLIT_TOP_K + 1) if with_concentration else ():
        shares = [(i, p.top_share(k)) for i, p in enumerate(split) if p.top_share(k) is not None]
        if shares:
            ax_c.plot([i for i, _ in shares], [v for _, v in shares], linewidth=1.3,
                      color=plt.cm.viridis((k - 1) / max(1, _SPLIT_TOP_K - 1) * 0.9),
                      label=f"Top {k}")
    if with_concentration:
        ax_c.set_ylim(0, 100)
        ax_c.set_ylabel("Share of gains (%)" if metric == "pnl_eur" else "Share of profit-side (%)",
                        fontsize=9)
        ax_c.legend(fontsize=8, loc="best", ncol=_SPLIT_TOP_K, framealpha=0.7)

    for axis in axes:
        axis.grid(True, which="major", linestyle="--", linewidth=0.4, alpha=0.5)
        axis.spines["top"].set_visible(False)
        axis.spines["right"].set_visible(False)
    if len(xs) > 1:  # lines run edge to edge, with a hair of room so line ends aren't clipped
        pad = 0.01 * (xs[-1] - xs[0])
        ax_c.set_xlim(xs[0] - pad, xs[-1] + pad)
    _apply_xticks(ax_c, days)
    fig.suptitle(f"Profit vs loss holdings — {days[0]} → {days[-1]}", fontsize=11)
    plt.tight_layout()
    plt.savefig(output, dpi=150)
    plt.close(fig)
    print(f"Chart saved to {output}")


def _render_holdings_overlay(
    all_data: dict[str, dict[str, list[tuple[str, float]]]],
    names: dict[str, str],
    metrics: list[str],
    all_isins: list[str],
    all_days: list[str],
    day_idx: dict[str, int],
    palette: list[str],
    linestyles: list[str],
    markers: list[str],
    start: str,
    end: str,
    output: str,
) -> None:
    """Single-panel overlay: one line per holding×metric (color=holding, dash=metric)."""
    fig, ax = plt.subplots(figsize=(13, 6))
    overlay_values: list[float] = []
    any_signed = False
    for m_idx, metric in enumerate(metrics):
        _ylabel, title_frag, signed = _CHART_METRIC_LABEL[metric]
        any_signed = any_signed or signed
        m_data = all_data.get(metric, {})
        for i_idx, isin in enumerate(all_isins):
            pts = m_data.get(isin) or []
            if not pts:
                continue
            xs = [day_idx[d] for d, _ in pts]
            values = [v for _, v in pts]
            overlay_values.extend(values)
            ax.plot(
                xs, values,
                color=palette[i_idx % len(palette)], linewidth=1.4,
                linestyle=linestyles[m_idx % len(linestyles)],
                marker=markers[i_idx % len(markers)], markersize=4,
                markevery=max(1, len(xs) // 8),
                label=f"{names.get(isin) or isin} · {title_frag}",
            )
    if overlay_values:
        _focus_ylim(ax, overlay_values, signed=any_signed)
    if any_signed:
        ax.axhline(0, color="#555555", linewidth=0.8, linestyle="--")
    ax.set_title("Overlay (mixed units)", fontsize=10, loc="left")
    ax.legend(fontsize=7, loc="best", framealpha=0.7)
    ax.grid(True, which="major", linestyle="--", linewidth=0.4, alpha=0.5)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    _apply_xticks(ax, all_days)
    fig.suptitle(f"Holdings — {start} → {end}", fontsize=11)
    plt.tight_layout()
    plt.savefig(output, dpi=150)
    plt.close(fig)
    print(f"Chart saved to {output}")


_METRIC_COLORS = [
    "#e74c3c", "#3498db", "#2ecc71", "#f39c12", "#9b59b6",
    "#1abc9c", "#e67e22", "#34495e",
]


def _focus_ylim(
    ax: plt.Axes, values: list[float], *, signed: bool = False  # type: ignore[name-defined]
) -> float:
    """Set y-limits focused on the data range with a small readable margin.

    Returns the lower bound (useful as a fill baseline for non-signed metrics).
    For signed metrics, always keeps 0 in view.
    """
    lo, hi = min(values), max(values)
    span = hi - lo
    if span == 0:
        span = abs(lo) * 0.1 or 1.0
    pad = span * 0.08
    y_lo = lo - pad
    y_hi = hi + pad
    if signed:
        y_lo = min(y_lo, 0.0)
        y_hi = max(y_hi, 0.0)
    ax.set_ylim(y_lo, y_hi)
    return y_lo


def _apply_xticks(ax: plt.Axes, all_days: list[str]) -> None:  # type: ignore[name-defined]
    xs = list(range(len(all_days)))
    n_ticks = min(10, len(xs))
    step = max(1, len(xs) // n_ticks)
    tick_positions = list(range(0, len(xs), step))
    ax.set_xticks(tick_positions)
    ax.set_xticklabels([all_days[i] for i in tick_positions], rotation=30, ha="right", fontsize=8)


def _render_series_chart(
    points: list[SeriesPoint], metrics: list[str], output: str, *, overlay: bool = False
) -> None:
    """Save a portfolio-total line chart to *output*.

    ``overlay=True`` draws all metrics as lines on a single panel; the default
    stacks one subplot per metric.
    """
    all_days: list[str] = [p.day for p in points]
    start, end = (all_days[0], all_days[-1]) if all_days else ("", "")

    currency = points[0].total.currency if points else None

    if overlay and len(metrics) > 1:
        fig, ax = plt.subplots(figsize=(12, 5))
        all_overlay_values: list[float] = []
        all_signed = True
        for m_idx, metric in enumerate(metrics):
            dated = [(i, v) for i, p in enumerate(points)
                     if (v := _row_metric_value(p.total, metric)) is not None]
            if not dated:
                continue
            xi = [i for i, _ in dated]
            values = [v for _, v in dated]
            ylabel, title_frag, signed = _metric_label(metric, currency)
            if not signed:
                all_signed = False
            all_overlay_values.extend(values)
            color = _METRIC_COLORS[m_idx % len(_METRIC_COLORS)]
            linestyle = ["-", "--", "-.", ":"][m_idx % 4]
            ax.plot(xi, values, color=color, linewidth=1.5, linestyle=linestyle, label=title_frag)
        if all_overlay_values:
            _focus_ylim(ax, all_overlay_values, signed=all_signed)
        ax.axhline(0, color="#555555", linewidth=0.8, linestyle="--")
        ax.set_ylabel("%")
        ax.legend(fontsize=9, loc="best", framealpha=0.7)
        ax.grid(True, which="major", linestyle="--", linewidth=0.4, alpha=0.5)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        _apply_xticks(ax, all_days)
        fig.suptitle(f"Portfolio — {start} → {end}", fontsize=11)
    else:
        n = len(metrics)
        fig, axes = plt.subplots(n, 1, figsize=(12, 3.5 * n), sharex=True, squeeze=False)
        for ax, metric in zip(axes[:, 0], metrics, strict=True):
            dated = [(i, v) for i, p in enumerate(points)
                     if (v := _row_metric_value(p.total, metric)) is not None]
            if not dated:
                ax.set_visible(False)
                continue
            xi = [i for i, _ in dated]
            values = [v for _, v in dated]
            ylabel, title_frag, signed = _metric_label(metric, currency)
            color = ("#2ecc71" if values[-1] >= 0 else "#e74c3c") if signed else "#3498db"
            ax.plot(xi, values, color=color, linewidth=1.5)
            y_lo = _focus_ylim(ax, values, signed=signed)
            fill_base = 0.0 if signed else y_lo
            ax.fill_between(xi, values, fill_base, alpha=0.15, color=color)
            if signed:
                ax.axhline(0, color="#555555", linewidth=0.8, linestyle="--")
            ax.set_ylabel(ylabel, fontsize=9)
            ax.set_title(title_frag, fontsize=10, loc="left")
            ax.grid(True, which="major", linestyle="--", linewidth=0.4, alpha=0.5)
            ax.spines["top"].set_visible(False)
            ax.spines["right"].set_visible(False)
        if all_days:
            _apply_xticks(axes[-1, 0], all_days)
        fig.suptitle(f"Portfolio — {start} → {end}", fontsize=11)

    plt.tight_layout()
    plt.savefig(output, dpi=150)
    plt.close(fig)
    print(f"Chart saved to {output}")


def _render_snapshot_chart(
    rows: list[PerformanceRow], metrics: list[str], as_of: str, output: str
) -> None:
    """Save a horizontal bar chart per metric (one subplot per metric) to *output*."""
    n = len(metrics)
    bar_h = max(4, 0.5 * len(rows) + 1.5)
    fig, axes = plt.subplots(1, n, figsize=(9 * n, bar_h), squeeze=False)
    currency = rows[0].currency if rows else None

    for ax, metric in zip(axes[0], metrics, strict=True):
        ylabel, _title_frag, signed = _metric_label(metric, currency)
        valued = [r for r in rows if _row_metric_value(r, metric) is not None]
        if not valued:
            ax.set_visible(False)
            continue
        sorted_rows = sorted(valued, key=lambda r: _row_metric_value(r, metric) or 0.0)
        labels = [r.name or r.isin for r in sorted_rows]
        values = [_row_metric_value(r, metric) or 0.0 for r in sorted_rows]
        colors = (
            ["#2ecc71" if v >= 0 else "#e74c3c" for v in values] if signed
            else ["#3498db"] * len(values)
        )
        bars = ax.barh(labels, values, color=colors, edgecolor="none")
        if signed:
            ax.axvline(0, color="#555555", linewidth=0.8, linestyle="--")
        offset = 0.05 * (max(values) - min(values)) if len(values) > 1 else 0.1
        for bar, val in zip(bars, values, strict=True):
            sign = "+" if signed and val >= 0 else ""
            ax.text(
                bar.get_width() + (offset if val >= 0 or not signed else -offset),
                bar.get_y() + bar.get_height() / 2,
                f"{sign}{val:.1f}",
                va="center",
                ha="left" if val >= 0 or not signed else "right",
                fontsize=9,
            )
        ax.set_xlabel(ylabel)
        ax.set_title(f"{ylabel} as of {as_of}", fontsize=10)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)

    plt.tight_layout()
    plt.savefig(output, dpi=150)
    plt.close(fig)
    print(f"Chart saved to {output}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="e1f performance",
        description="Market value, unrealized P&L, and return metrics (XIRR, TWR, "
        "volatility, max drawdown, CAGR) per holding and portfolio-wide",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Metrics (all EUR, base currency per ADR-0010):
  P&Lctr this holding's share of the portfolio's total unrealized P&L (sums to 100%)
  XIRR   money-weighted annualized return (headline — accounts for when you paid in)
  CAGR   annualized TWR
  TWR    time-weighted cumulative return (contribution timing neutralized)
  Vol    annualized volatility of daily returns (x sqrt(252))
  MaxDD  deepest peak-to-trough decline of the time-weighted wealth index

A holding with no price/FX on or before the as-of date shows n/a and is excluded
from the TOTAL (with a warning). Vol/CAGR on under a year of history are flagged *.
A MktVal carried forward from an earlier close (no price on the as-of day itself)
is flagged ~, with the price date and how stale it is listed below the table.

Provenance (ADR-0014, off by default): --show-status adds a Status column
(CALCULATED / UNAVAILABLE, the row's valuation gate); --explain adds per-holding
provenance blocks and implies --show-status.

--series N (ADR-0030) lists the portfolio TOTAL for each trading day over the
last N calendar days — one row per day, cumulative-since-inception metrics,
identical to running --as-of on each of those days. Trading days come from the
price data (weekends/holidays with no close drop out); --reverse shows newest
first. Mutually exclusive with --diff. Daily TWR (ADR-0040) is that day's
time-weighted increment (the print that compounds into TWR). Two trailing
columns (ADR-0031) add the market-value-weighted TER (WTER) and estimated annual
fee at that day's MktVal (Fee€/yr); holdings without TER metadata contribute 0
(dilutes). Add --isin X (ADR-0038) to restrict the book to one holding, or repeat
--isin to compare a subset (ADR-0047); every view composes with it. With
--series --chart, add --all-holdings for one line per holding in the subset.

--metrics (ADR-0033) replaces the per-holding table with a portfolio-level
extended risk report: XIRR/TWR/CAGR/Vol/MaxDD plus MaxDD duration, days since
the current high, total underwater time, recovery factor, the best/worst
single-period returns (day and calendar month), and trailing 1M/3M/6M
time-weighted returns (a window predating inception shows n/a). Durations are
calendar days. Composes with --as-of; add --series N for one metrics row per
trading day over the window (--reverse newest first); does not compose with --diff.

--contrib (ADR-0033) replaces the per-holding table with a return-contribution
table: each holding's own TWR, current market-value weight, and Cariño-linked
contribution (Ctr%) to the book's time-weighted return — the Ctr% column sums to
the TOTAL TWR. Composes with --as-of/--sort/--reverse; not with --diff/--series/--metrics.

Examples:
  e1f performance
  e1f performance --as-of 2025-12-31
  e1f performance --sort value --reverse
  e1f performance --show-status
  e1f performance --explain
  e1f performance --series 90
  e1f performance --series 60 --isin IE00B3VSSL01
  e1f performance --isin IE00B3VSSL01 --isin IE00B3YCGJ38   # compare two funds
  e1f performance --series 90 --chart --all-holdings --isin IE00B3VSSL01 --isin IE00B3YCGJ38
  e1f performance --as-of 2025-12-31 --series 30 --reverse
  e1f performance --metrics
  e1f performance --metrics --series 14
  e1f performance --contrib --sort ctr --reverse
        """,
    )
    parser.add_argument("--db", "-d", default=DEFAULT_DB, help="Database file path")
    parser.add_argument(
        "--config",
        "-c",
        default=DEFAULT_CONFIG,
        help="ETF universe config for security names",
    )
    parser.add_argument(
        "--currency-meta",
        default=DEFAULT_CURRENCY_META,
        help="Pinned ftgo resolution / currency sidecar path",
    )
    parser.add_argument(
        "--as-of",
        default=datetime.now(UTC).date().isoformat(),
        metavar="YYYY-MM-DD",
        help="Value the portfolio as of this date (default: today)",
    )
    parser.add_argument(
        "--sort",
        choices=SORT_FIELDS,
        default="isin",
        help="Sort holdings by column (default: isin)",
    )
    parser.add_argument(
        "--reverse", "-r", action="store_true", help="Descending sort order"
    )
    parser.add_argument(
        "--show-status",
        action="store_true",
        help="Add a per-holding provenance Status column (ADR-0014)",
    )
    parser.add_argument(
        "--explain",
        action="store_true",
        help="Per-holding provenance blocks (Status/contract/limited-by; implies --show-status)",
    )
    parser.add_argument(
        "--diff",
        metavar="N",
        default=None,
        help="Show signed change over the last N calendar days instead of a snapshot "
        "(composes with --as-of: window is [as_of − N, as_of]). N ≥ 1.",
    )
    parser.add_argument(
        "--series",
        metavar="N",
        default=None,
        help="List the portfolio TOTAL for each trading day over the last N calendar "
        "days (cumulative-since-inception metrics; composes with --as-of; --reverse "
        "shows newest first). Mutually exclusive with --diff. Add --isin to restrict "
        "to one holding. N ≥ 1.",
    )
    parser.add_argument(
        "--isin",
        nargs="+",
        action="extend",
        default=None,
        metavar="ISIN",
        help="Restrict every view to these holdings (space-separated and/or repeated) "
        "to compare a subset "
        "(ADR-0038, ADR-0047). Each must be a held ISIN. With --series --chart, add "
        "--all-holdings for one line per holding.",
    )
    parser.add_argument(
        "--metrics",
        action="store_true",
        help="Portfolio-level extended risk report (MaxDD duration, underwater time, "
        "recovery factor, best/worst day) instead of the per-holding table. Composes "
        "with --as-of, and with --series N for one metrics row per trading day; not "
        "with --diff.",
    )
    parser.add_argument(
        "--contrib",
        action="store_true",
        help="Per-holding return-contribution table (each holding's Cariño-linked share "
        "of the book's time-weighted return; the Ctr%% column sums to the TOTAL TWR) "
        "instead of the default table. Composes with --as-of/--sort/--reverse; not with "
        "--diff/--series/--metrics.",
    )
    parser.add_argument(
        "--chart",
        nargs="?",
        const="chart.png",
        metavar="FILE",
        help="Save a chart to FILE (default: chart.png). Composes with the default "
        "snapshot view or --series; not with --diff/--metrics/--contrib.",
    )
    parser.add_argument(
        "--chart-metric",
        choices=_CHART_METRIC_CHOICES,
        default=["pnl"],
        nargs="+",
        metavar="METRIC",
        help=(
            "One or more metrics to plot with --chart (default: pnl). "
            f"Choices: {', '.join(_CHART_METRIC_CHOICES)}. "
            "Multiple values produce stacked subplots. units/avg/last_px require --isin; "
            "pweight/ter/fee_yr don't compose with the portfolio-total --series."
        ),
    )
    parser.add_argument(
        "--all-holdings",
        action="store_true",
        help="With --series --chart: plot one line per holding instead of the combined total "
        "(honours a repeated --isin subset). Ignored without --chart --series.",
    )
    parser.add_argument(
        "--chart-overlay",
        action="store_true",
        help="With --series --chart and multiple --chart-metric values: draw all metrics as "
        "lines on a single shared panel instead of stacked subplots.",
    )
    parser.add_argument(
        "--chart-split",
        nargs="?",
        const="pnl_eur",
        default=None,
        choices=_SPLIT_TOP_CHOICES,
        metavar="METRIC",
        help="With --series --chart: split holdings by sign of P&L and plot the chosen metric "
        "for the profit side, the loss side and the net: pnl_eur (default; summed EUR P&L), "
        "value (summed market value) or pnl (P&L %% on cost, cost-weighted per side); or a "
        f"whole-book column ({', '.join(_SPLIT_WHOLE_BOOK_TOP)}) — one line, no sides, no "
        "concentration panel. "
        "Replaces --chart-metric; not with --all-holdings/--chart-metric/--chart-overlay.",
    )
    parser.add_argument(
        "--chart-split-panel",
        default="drawdown",
        choices=_SPLIT_PANEL_CHOICES,
        metavar="METRIC",
        help="With --chart-split: what the middle panel shows — net drawdown (default) or a "
        f"whole-book column ({', '.join(_SPLIT_PANEL_METRICS)}), or vsbench (cumulative "
        "return of the book minus the best default benchmark that day, as in "
        "benchmark --chart, pp).",
    )
    return parser


def _validate_as_of(as_of: str) -> None:
    try:
        date.fromisoformat(as_of)
    except ValueError as exc:
        raise ValueError(f"--as-of must be YYYY-MM-DD: {as_of}") from exc


def _validate_positive_int(raw: str | None, flag: str) -> int | None:
    """Parse an optional ``N`` window arg (``--diff`` / ``--series``); None when unset."""
    if raw is None:
        return None
    try:
        n = int(raw)
    except ValueError as exc:
        raise ValueError(f"{flag} must be a positive integer, got: {raw!r}") from exc
    if n < 1:
        raise ValueError(f"{flag} must be ≥ 1, got: {n}")
    return n


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        _validate_as_of(args.as_of)
        isins = _normalize_isins(args.isin)
        diff_n = _validate_positive_int(args.diff, "--diff")
        series_n = _validate_positive_int(args.series, "--series")
        if diff_n is not None and series_n is not None:
            raise ValueError("--diff and --series are mutually exclusive")
        if args.metrics and diff_n is not None:
            raise ValueError("--metrics does not compose with --diff")
        if args.contrib and (diff_n is not None or series_n is not None or args.metrics):
            raise ValueError("--contrib does not compose with --diff/--series/--metrics")
        chart_incompatible = diff_n is not None or args.metrics or args.contrib
        if args.chart and chart_incompatible:
            raise ValueError("--chart only composes with the default snapshot view or --series")
        if args.chart_split_panel != "drawdown" and args.chart_split is None:
            raise ValueError("--chart-split-panel requires --chart-split")
        if args.chart_split is not None:
            if not args.chart or series_n is None:
                raise ValueError("--chart-split requires --series N --chart")
            if args.all_holdings or args.chart_overlay or args.chart_metric != ["pnl"]:
                raise ValueError(
                    "--chart-split does not compose with --all-holdings/--chart-overlay/"
                    "--chart-metric"
                )
        if args.chart and args.chart_split is None:
            requested = set(args.chart_metric)
            isin_only = requested & _ISIN_ONLY_CHART_METRICS
            if isin_only and not (isins is not None and len(isins) == 1):
                raise ValueError(
                    f"--chart-metric {', '.join(sorted(isin_only))} requires --isin with a "
                    "single holding (a per-share value isn't comparable across funds)"
                )
            # A combined-total line: the whole book, or a 2+ ISIN subset, when not
            # decomposed by --all-holdings. A single --isin's total IS that fund,
            # so pweight/ter/fee_yr stay meaningful there (ADR-0047).
            combined_total = (
                series_n is not None
                and not args.all_holdings
                and (isins is None or len(isins) > 1)
            )
            holding_only = requested & _HOLDING_ONLY_CHART_METRICS
            if holding_only and combined_total:
                raise ValueError(
                    f"--chart-metric {', '.join(sorted(holding_only))} doesn't compose with "
                    "the portfolio-total --series (per-holding only; use one --isin or "
                    "--all-holdings)"
                )
        if args.contrib:
            return _cmd_performance_contrib(
                args.db,
                args.config,
                as_of=args.as_of,
                sort_by=args.sort,
                reverse=args.reverse,
                currency_meta_path=args.currency_meta,
                isins=isins,
            )
        if args.metrics and series_n is not None:
            return _cmd_performance_metrics_series(
                args.db,
                args.config,
                as_of=args.as_of,
                n=series_n,
                reverse=args.reverse,
                currency_meta_path=args.currency_meta,
                isins=isins,
            )
        if args.metrics:
            return _cmd_performance_metrics(
                args.db,
                args.config,
                as_of=args.as_of,
                currency_meta_path=args.currency_meta,
                isins=isins,
            )
        if series_n is not None:
            return _cmd_performance_series(
                args.db,
                args.config,
                as_of=args.as_of,
                n=series_n,
                reverse=args.reverse,
                currency_meta_path=args.currency_meta,
                isins=isins,
                chart=args.chart,
                chart_metrics=args.chart_metric,
                all_holdings=args.all_holdings,
                chart_overlay=args.chart_overlay,
                chart_split=args.chart_split,
                chart_split_panel=args.chart_split_panel,
            )
        if diff_n is not None:
            end = args.as_of
            start = (date.fromisoformat(end) - timedelta(days=diff_n)).isoformat()
            return _cmd_performance_diff(
                args.db,
                args.config,
                end=end,
                start=start,
                sort_by=args.sort,
                reverse=args.reverse,
                show_status=args.show_status,
                explain=args.explain,
                currency_meta_path=args.currency_meta,
                isins=isins,
            )
        return _cmd_performance(
            args.db,
            args.config,
            as_of=args.as_of,
            sort_by=args.sort,
            reverse=args.reverse,
            show_status=args.show_status,
            explain=args.explain,
            currency_meta_path=args.currency_meta,
            isins=isins,
            chart=args.chart,
            chart_metrics=args.chart_metric,
        )
    except Exception as e:  # noqa: BLE001 — CLI top-level; all errors become exit code 1
        print(f"✗ Error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
