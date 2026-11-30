"""Pace: how far behind this month's deposits are (ADR-0063)."""

import sqlite3
from contextlib import closing

from e1f import pace
from e1f.common import Status

ISIN = "IE00EUR000001"


def _db(tmp_path, rows):
    db = tmp_path / "e1f.db"
    with closing(sqlite3.connect(str(db))) as conn:
        conn.execute(
            "CREATE TABLE transactions (broker TEXT, transaction_id TEXT, datetime TEXT, "
            "symbol TEXT, side TEXT, shares REAL, price REAL, fee REAL, tax REAL, "
            "PRIMARY KEY (broker, transaction_id))"
        )
        conn.executemany(
            "INSERT INTO transactions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [("tr", f"t{i}", day, ISIN, side, sh, px, fee, 0.0)
             for i, (day, side, sh, px, fee) in enumerate(rows)],
        )
        conn.commit()
    return str(db)


def test_monthly_deposits_sums_buys_with_fee_and_skips_sells_and_future(tmp_path):
    db = _db(tmp_path, [
        ("2026-09-03 10:00:00", "BUY", 10.0, 100.0, 1.0),  # 1001
        ("2026-09-20 10:00:00", "SAVINGS_PLAN", 5.0, 100.0, 0.0),  # 500
        ("2026-09-21 10:00:00", "SELL", 5.0, 100.0, 0.0),
        ("2026-11-20 10:00:00", "BUY", 1.0, 100.0, 0.0),  # after as-of
    ])
    deposits = pace.load_deposits(db, "2026-11-16")
    assert pace.aggregate(deposits) == {"2026-09": 1501.0}


def test_behind_is_mean_of_previous_months_minus_current_hand_computed():
    totals = {"2026-08": 1000.0, "2026-09": 2000.0, "2026-10": 1500.0, "2026-11": 400.0}
    result = pace.compute_pace(totals, "2026-11-16", periods=3)
    assert result.status is Status.CALCULATED
    assert result.reference == 1500.0
    assert result.behind == 1100.0
    assert [k for k, _ in result.previous] == ["2026-08", "2026-09", "2026-10"]


def test_skipped_month_counts_as_zero():
    totals = {"2026-08": 1500.0, "2026-10": 1500.0}
    result = pace.compute_pace(totals, "2026-11-16", periods=3)
    assert result.reference == 1000.0
    assert result.behind == 1000.0


def test_ahead_is_negative():
    result = pace.compute_pace({"2026-10": 1000.0, "2026-11": 1300.0}, "2026-11-16", periods=1)
    assert result.behind == -300.0


def test_short_history_is_bounded_and_disclosed(capsys):
    result = pace.compute_pace({"2026-10": 1000.0}, "2026-11-16", periods=6)
    assert result.status is Status.BOUNDED
    assert result.reason == pace.REASON_SHORT_HISTORY
    assert result.periods_used == 1
    assert "only 1 previous month(s)" in "\n".join(pace.render(result, "2026-11-16"))


def test_no_previous_months_is_unavailable_and_discloses():
    result = pace.compute_pace({"2026-11": 500.0}, "2026-11-16")
    assert result.status is Status.UNAVAILABLE
    assert result.reason == pace.REASON_NO_HISTORY
    assert result.behind is None
    assert "Pace unavailable" in "\n".join(pace.render(result, "2026-11-16"))


def test_target_overrides_history():
    result = pace.compute_pace({"2026-11": 500.0}, "2026-11-16", target=1500.0)
    assert result.status is Status.CALCULATED
    assert result.behind == 1000.0
    assert "--target" in "\n".join(pace.render(result, "2026-11-16"))


def test_year_boundary_lookback():
    totals = {"2025-12": 1000.0, "2026-01": 2000.0}
    result = pace.compute_pace(totals, "2026-02-10", periods=2)
    assert result.reference == 1500.0


def test_main_end_to_end(tmp_path, capsys):
    db = _db(tmp_path, [
        ("2026-10-05 10:00:00", "BUY", 10.0, 100.0, 0.0),
        ("2026-11-05 10:00:00", "BUY", 4.0, 100.0, 0.0),
    ])
    assert pace.main(["--db", db, "--as-of", "2026-11-16", "--months", "1"]) == 0
    out = capsys.readouterr().out
    assert "Behind by €600.00" in out


def test_main_rejects_bad_args(tmp_path, capsys):
    db = _db(tmp_path, [])
    assert pace.main(["--db", db, "--as-of", "nope"]) == 1
    assert pace.main(["--db", db, "--months", "0"]) == 1
    assert pace.main(["--db", db, "--target", "-5"]) == 1
    capsys.readouterr()


def test_year_total_and_deviation_rendered():
    totals = {"2025-12": 900.0, "2026-01": 1000.0, "2026-02": 2000.0, "2026-03": 500.0}
    result = pace.compute_pace(totals, "2026-03-10", periods=2)
    assert result.year_total == 3500.0
    out = "\n".join(pace.render(result, "2026-03-10"))
    assert "Year to date (2026): €3,500.00" in out
    assert "-500.00" in out and "+500.00" in out


def test_current_month_is_a_row_in_the_same_table():
    totals = {"2026-09": 2000.0, "2026-10": 1000.0, "2026-11": 400.0}
    result = pace.compute_pace(totals, "2026-11-16", periods=2)
    lines = pace.render(result, "2026-11-16")
    rows = [ln.split() for ln in lines[:4]]
    assert rows[0] == ["Month", "Deposited", "vs", "ref"]
    assert rows[1][:3] == ["2026-09", "€2,000.00", "+500.00"]
    assert rows[2][:3] == ["2026-10", "€1,000.00", "-500.00"]
    assert rows[3][:3] == ["2026-11", "€400.00", "-1,100.00"]  # reference 1500
    assert "this month, to 2026-11-16" in lines[3]


def test_unavailable_still_lists_the_current_month_row():
    lines = pace.render(pace.compute_pace({"2026-11": 500.0}, "2026-11-16"), "2026-11-16")
    assert lines[1].split()[:3] == ["2026-11", "€500.00", "—"]


def test_mean_including_current_month():
    totals = {"2026-09": 1000.0, "2026-10": 2000.0, "2026-11": 600.0}
    result = pace.compute_pace(totals, "2026-11-16", periods=2)
    assert result.reference == 1500.0
    assert result.mean_with_current == 1200.0  # (1000 + 2000 + 600) / 3
    out = "\n".join(pace.render(result, "2026-11-16"))
    assert "Mean incl. this month so far (3 months): €1,200.00" in out


def test_mean_including_current_month_absent_with_target():
    result = pace.compute_pace({"2026-11": 500.0}, "2026-11-16", target=1500.0)
    assert result.mean_with_current is None
    assert "Mean incl." not in "\n".join(pace.render(result, "2026-11-16"))


# --- --by week (ADR-0063 §6) ---------------------------------------------------


def test_weekly_aggregation_splits_on_the_monday_boundary(tmp_path):
    db = _db(tmp_path, [
        ("2026-11-22 23:59:00", "BUY", 1.0, 100.0, 0.0),  # Sunday, ISO 2026-W47
        ("2026-11-23 00:01:00", "BUY", 2.0, 100.0, 0.0),  # Monday, ISO 2026-W48
        ("2026-11-28 10:00:00", "SAVINGS_PLAN", 3.0, 100.0, 5.0),  # Saturday, W48
    ])
    deposits = pace.load_deposits(db, "2026-11-28")
    assert pace.aggregate(deposits, "week") == {"2026-W47": 100.0, "2026-W48": 505.0}
    assert pace.aggregate(deposits) == {"2026-11": 605.0}


def test_weekly_behind_is_mean_of_previous_weeks_minus_current_hand_computed():
    # as-of Sat 2026-11-28 is in W48; previous 3 weeks are W45, W46, W47.
    totals = {"2026-W45": 300.0, "2026-W46": 900.0, "2026-W47": 600.0, "2026-W48": 250.0}
    result = pace.compute_pace(totals, "2026-11-28", periods=3, by="week")
    assert result.status is Status.CALCULATED
    assert result.period == "2026-W48"
    assert [k for k, _ in result.previous] == ["2026-W45", "2026-W46", "2026-W47"]
    assert result.reference == 600.0
    assert result.behind == 350.0
    assert result.mean_with_current == 512.5  # (300 + 900 + 600 + 250) / 4


def test_weekly_skipped_week_counts_as_zero():
    totals = {"2026-W45": 600.0, "2026-W47": 600.0}  # W46 had no buy
    result = pace.compute_pace(totals, "2026-11-28", periods=3, by="week")
    assert result.reference == 400.0
    assert result.behind == 400.0


def test_weekly_lookback_crosses_the_iso_year_53_week_boundary():
    # 2026 has 53 ISO weeks; Mon 2027-01-04 is 2027-W01, the week before is 2026-W53.
    totals = {"2026-W52": 400.0, "2026-W53": 800.0}
    result = pace.compute_pace(totals, "2027-01-04", periods=2, by="week")
    assert result.period == "2027-W01"
    assert [k for k, _ in result.previous] == ["2026-W52", "2026-W53"]
    assert result.reference == 600.0


def test_weekly_year_total_is_calendar_year_not_iso_year(tmp_path):
    db = _db(tmp_path, [
        ("2026-12-30 10:00:00", "BUY", 5.0, 100.0, 0.0),  # 2026-W53, calendar 2026
        ("2027-01-01 10:00:00", "BUY", 2.0, 100.0, 0.0),  # still 2026-W53, calendar 2027
        ("2027-01-04 10:00:00", "BUY", 1.0, 100.0, 0.0),  # 2027-W01
    ])
    assert pace.main(["--db", db, "--as-of", "2027-01-04", "--by", "week", "--weeks", "1"]) == 0
    # Year to date counts only 2027 rows (200 + 100), though 2027-01-01 is in ISO 2026-W53.
    assert pace.year_to_date(pace.load_deposits(db, "2027-01-04"), "2027-01-04") == 300.0


def test_weekly_short_history_is_bounded_and_disclosed():
    result = pace.compute_pace({"2026-W47": 700.0}, "2026-11-28", periods=4, by="week")
    assert result.status is Status.BOUNDED
    assert result.reason == pace.REASON_SHORT_HISTORY
    assert result.periods_used == 1
    assert "only 1 previous week(s)" in "\n".join(pace.render(result, "2026-11-28"))


def test_weekly_no_previous_weeks_is_unavailable_and_discloses():
    result = pace.compute_pace({"2026-W48": 500.0}, "2026-11-28", by="week")
    assert result.status is Status.UNAVAILABLE
    assert result.reason == pace.REASON_NO_HISTORY
    assert result.behind is None
    out = "\n".join(pace.render(result, "2026-11-28"))
    assert "Pace unavailable: no deposits before this week" in out


def test_weekly_default_lookback_is_twenty_six_weeks():
    # 26 previous weeks before 2026-W48 are W22..W47.
    totals = {f"2026-W{w:02d}": 100.0 for w in range(22, 49)}
    result = pace.compute_pace(totals, "2026-11-28", by="week")
    assert result.periods_requested == pace.DEFAULT_WEEK_LOOKBACK == 26
    assert result.periods_used == 26
    assert result.previous[0][0] == "2026-W22"
    assert result.status is Status.CALCULATED


def test_weekly_target_is_a_per_week_reference():
    result = pace.compute_pace({"2026-W48": 250.0}, "2026-11-28", target=350.0, by="week")
    assert result.status is Status.CALCULATED
    assert result.behind == 100.0


def test_weekly_render_labels_weeks_and_names_the_week_start():
    totals = {"2026-W46": 900.0, "2026-W47": 300.0, "2026-W48": 250.0}
    lines = pace.render(pace.compute_pace(totals, "2026-11-28", periods=2, by="week"), "2026-11-28")
    assert lines[0].split() == ["Week", "Deposited", "vs", "ref"]
    assert lines[1].split()[:3] == ["2026-W46", "€900.00", "+300.00"]
    assert lines[2].split()[:3] == ["2026-W47", "€300.00", "-300.00"]
    assert lines[3].split()[:3] == ["2026-W48", "€250.00", "-350.00"]  # reference 600
    assert "this week (from 2026-11-23), to 2026-11-28" in lines[3]
    out = "\n".join(lines)
    assert "mean of the previous 2 week(s): €600.00" in out
    assert "Mean incl. this week so far (3 weeks): €483.33" in out
    assert "Behind by €350.00" in out


def test_weekly_main_end_to_end(tmp_path, capsys):
    db = _db(tmp_path, [
        ("2026-11-17 10:00:00", "BUY", 10.0, 100.0, 0.0),  # W47: 1000
        ("2026-11-24 10:00:00", "BUY", 4.0, 100.0, 0.0),  # W48: 400
    ])
    assert pace.main(["--db", db, "--as-of", "2026-11-28", "--by", "week", "--weeks", "1"]) == 0
    assert "Behind by €600.00" in capsys.readouterr().out


def test_main_rejects_lookback_flag_for_the_other_period(tmp_path, capsys):
    db = _db(tmp_path, [])
    assert pace.main(["--db", db, "--by", "week", "--months", "3"]) == 1
    assert pace.main(["--db", db, "--by", "month", "--weeks", "3"]) == 1
    assert pace.main(["--db", db, "--by", "week", "--weeks", "0"]) == 1
    assert pace.main(["--db", db, "--by", "week", "--target", "-5"]) == 1
    out = capsys.readouterr().out
    assert "--months applies to --by month" in out
    assert "--weeks applies to --by week" in out
    assert "--weeks must be at least 1" in out
