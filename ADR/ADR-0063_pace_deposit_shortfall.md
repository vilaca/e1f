# ADR-0063 — `pace`: how far behind this month's deposits are

**Scope:** a stable command, `e1f pace`, that compares the cash deposited so far this
calendar month (or ISO week, `--by week`) with a reference taken from earlier periods,
and reports the shortfall (or surplus). It reads `transactions` only; no prices or FX.

## Context

On 2026-11-16 the user asked for a command that "looks at previous months deposits and
figures out for the current month how behind we are". The book is fed by a monthly
contribution, so the useful number is how much of it is still to come.

## Decisions

### 1. A deposit is BUY / SAVINGS_PLAN cash

Amount is `shares × price + fee`, as `deposits` computes it (ADR-0033), summed per
calendar month by trade date. SELLs are ignored: the command measures cash put in,
and needs no valuation, so it works on a book `deposits` refuses.

### 2. The reference is the mean of the previous full months

The mean of the previous `--months` (default 6) full calendar months, counted from
the first month with a deposit. A month with no buy inside that span counts as 0, so a
skipped month lowers the reference instead of being hidden. The current month is
never in the mean. `--target EUR` replaces the reference with a fixed amount.

### 3. Behind = reference − deposited so far

No pro-rating by day of month: deposits arrive on the broker's schedule, so a
day-fraction pace would mark a plan that buys on the 15th as behind on the 10th. The
output shows the full-month gap; negative is reported as "Ahead".

### 4. Context lines: deviation and year to date

Each previous month is listed with its deviation from the reference mean, so a lumpy
history is visible next to the mean it produces. A year-to-date line totals deposits
from 1 January of the as-of year to the as-of day (`PaceResult.year_total`); it is
shown even when the pace is unavailable. A second reference line gives the mean of the
previous months plus the as-of month so far (`PaceResult.mean_with_current`); the
partial month drags it down until the month completes, so it is shown for reference
only and never feeds Behind. It is absent with `--target` or when the pace is unavailable.

### 5. Typed outcomes

`PaceResult.status`: `CALCULATED` (full lookback or `--target`), `BOUNDED` with reason
`SHORT_HISTORY` (fewer previous periods than asked for; disclosed), `UNAVAILABLE` with
reason `NO_PREVIOUS_PERIODS` (no deposit before this period and no `--target`).

### 6. `--by week`: the same measure over ISO weeks

`--by {month,week}` (default `month`) picks the period. With `week` the period is the
ISO week, Monday–Sunday, keyed `YYYY-Www` by trade date; the as-of week is the Monday
through the as-of day. Decisions 1–5 hold with "period" for "month": the reference is
the mean of the previous `--weeks` (default 26, about six months) full weeks counted
from the first week with a deposit, a week without a buy counts as 0, Behind is the whole-period gap with
no day-of-week pro-rating, and `--target EUR` is a per-week amount. The lookback flag
must match the period (`--months` with `--by month`, `--weeks` with `--by week`); the
other is refused rather than ignored. The current row names the week's Monday.

Weekly deposits are lumpier than monthly ones (a monthly contribution lands in one or
two weeks, the rest are 0), so the weekly reference is low and Behind swings; the
weekly view is for spotting cadence, not a replacement for the monthly gap.

The year-to-date line stays a calendar-year total from trade dates, not summed from
week buckets: an ISO week can straddle 1 January (2026-W53 runs to 2027-01-03), so its
key year is not the calendar year.
