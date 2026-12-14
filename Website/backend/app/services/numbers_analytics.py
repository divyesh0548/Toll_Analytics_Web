"""Plaza Numbers dashboard and portfolio volume aggregations."""

from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, timedelta

import psycopg2
from psycopg2.extras import RealDictCursor

from app.models.plaza import Plaza
from app.models.spv import Spv
from app.services.analytics_db import get_analytics_db_connection_kwargs
from app.utils.analytics_config import (
    CLASS_DISTRIBUTION_PER_LANE_TABLE,
    GAP_DISTRIBUTION_TABLE,
    LANES,
    MOP_DISTRIBUTION_PER_CLASS_TABLE,
    MOP_DISTRIBUTION_PER_LANE_TABLE,
    PLAZA_DAILY_REVENUE_TABLE,
    REVENUE_DISTRIBUTION_PER_CLASS_TABLE,
)

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTH_LABELS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def _fetch_all(query: str, params: tuple | list, conn=None) -> list[dict]:
    """Run a SELECT. Reuse `conn` when provided (preferred for multi-query requests)."""
    if conn is not None:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(query, params)
            return [dict(row) for row in cur.fetchall()]

    with psycopg2.connect(**get_analytics_db_connection_kwargs()) as owned:
        with owned.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(query, params)
            return [dict(row) for row in cur.fetchall()]


def _as_date(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def _parse_month(value: str | None) -> tuple[int, int] | None:
    """Parse YYYY-MM → (year, month)."""
    if not value:
        return None
    text = str(value).strip()
    try:
        if len(text) >= 7 and text[4] == "-":
            year = int(text[:4])
            month = int(text[5:7])
            if 1 <= month <= 12:
                return year, month
    except ValueError:
        return None
    return None


def _parse_year(value) -> int | None:
    if value is None or value == "":
        return None
    try:
        year = int(value)
        if 1990 <= year <= 2100:
            return year
    except (TypeError, ValueError):
        return None
    return None


def _month_end(year: int, month: int) -> date:
    return date(year, month, monthrange(year, month)[1])


def _ly_window(start: date, end: date) -> tuple[date, date]:
    try:
        return start.replace(year=start.year - 1), end.replace(year=end.year - 1)
    except ValueError:
        return (
            start.replace(year=start.year - 1, day=28),
            end.replace(year=end.year - 1, day=28),
        )


def _hour_start(hour_value) -> int:
    """Parse ETL hour bucket start, e.g. '14-15' → 14, '2-3' → 2."""
    text = str(hour_value or "").strip()
    if not text:
        return 0
    head = text.split("-", 1)[0].strip()
    try:
        return int(head)
    except ValueError:
        return 0


def _hour_row_sort_key(row: dict) -> tuple:
    d = _as_date(row.get("date")) or date.min
    return (d, _hour_start(row.get("hour")), str(row.get("hour") or ""))


def _build_avg_profiles(
    plaza_identifier: str,
    win_start: date,
    win_end: date,
    daily_trend: list[dict],
    *,
    conn=None,
) -> tuple[list[dict], list[dict]]:
    """
    Average traffic across the selected window:
    - hourly_avg_profile: mean of each hour bucket over all days present
    - weekday_avg_profile: mean daily traffic for Mon…Sun
    """
    hourly_rows = _fetch_all(
        f"""
        SELECT hour,
               AVG(day_hour_traffic)::float AS avg_traffic,
               MIN(day_hour_traffic)::bigint AS min_traffic,
               MAX(day_hour_traffic)::bigint AS max_traffic,
               COUNT(*)::int AS day_count
        FROM (
            SELECT date, hour, COALESCE(SUM(txn_count), 0)::bigint AS day_hour_traffic
            FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
            WHERE plaza_identifier = %s AND date >= %s AND date <= %s
            GROUP BY date, hour
        ) per_day
        GROUP BY hour
        """,
        (plaza_identifier, win_start, win_end),
        conn=conn,
    )
    hourly_avg_profile = []
    for r in sorted(hourly_rows, key=lambda row: (_hour_start(row.get("hour")), str(row.get("hour") or ""))):
        hour = str(r.get("hour") or "")
        avg_val = float(r["avg_traffic"]) if r.get("avg_traffic") is not None else 0.0
        hourly_avg_profile.append(
            {
                "hour": hour,
                "label": hour,
                "avg_traffic": round(avg_val, 1),
                "min_traffic": int(r["min_traffic"] or 0),
                "max_traffic": int(r["max_traffic"] or 0),
                "day_count": int(r["day_count"] or 0),
            }
        )

    # Weekday averages from date-level totals (works for day or hour grain trends).
    by_date_traffic: dict[str, float] = {}
    by_date_weekday: dict[str, str] = {}
    for point in daily_trend or []:
        day_key = point.get("date")
        if not day_key:
            continue
        traffic = point.get("traffic")
        if traffic is None:
            continue
        by_date_traffic[day_key] = by_date_traffic.get(day_key, 0.0) + float(traffic)
        if day_key not in by_date_weekday and point.get("weekday"):
            by_date_weekday[day_key] = str(point["weekday"])

    weekday_sums = {name: 0.0 for name in WEEKDAYS}
    weekday_counts = {name: 0 for name in WEEKDAYS}
    for day_key, traffic in by_date_traffic.items():
        name = by_date_weekday.get(day_key)
        if name not in weekday_sums:
            d = _as_date(day_key)
            if d is None:
                continue
            name = WEEKDAYS[d.weekday()]
        weekday_sums[name] += traffic
        weekday_counts[name] += 1

    weekday_avg_profile = []
    for name in WEEKDAYS:
        count = weekday_counts[name]
        avg_val = (weekday_sums[name] / count) if count else 0.0
        weekday_avg_profile.append(
            {
                "weekday": name,
                "label": name,
                "avg_traffic": round(avg_val, 1),
                "day_count": count,
            }
        )

    return hourly_avg_profile, weekday_avg_profile


def _data_bounds(plaza_identifier: str, conn=None) -> tuple[date | None, date | None]:
    rows = _fetch_all(
        f"""
        SELECT MIN(date) AS min_date, MAX(date) AS max_date
        FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s
        """,
        (plaza_identifier,),
        conn=conn,
    )
    if not rows:
        return None, None
    return _as_date(rows[0]["min_date"]), _as_date(rows[0]["max_date"])


def _window_for_period(period: str, as_of: date) -> tuple[date, date]:
    period = (period or "mtd").strip().lower()
    if period == "day":
        return as_of, as_of
    if period == "ytd":
        return date(as_of.year, 1, 1), as_of
    return date(as_of.year, as_of.month, 1), as_of


def _sum_traffic(plaza_identifier: str, start: date, end: date, conn=None) -> int:
    rows = _fetch_all(
        f"""
        SELECT COALESCE(SUM(txn_count), 0)::bigint AS total
        FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s AND date >= %s AND date <= %s
        """,
        (plaza_identifier, start, end),
        conn=conn,
    )
    return int(rows[0]["total"]) if rows else 0


def _sum_revenue_txns(
    plaza_identifier: str,
    start: date,
    end: date,
    conn=None,
) -> int | None:
    """Transaction count stored with class revenue. None when the window has no rows."""
    if conn is not None and not _table_exists(conn, REVENUE_DISTRIBUTION_PER_CLASS_TABLE):
        return None
    rows = _fetch_all(
        f"""
        SELECT
            COUNT(*)::int AS row_count,
            COALESCE(SUM(txn_count), 0)::bigint AS total
        FROM {REVENUE_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s AND date >= %s AND date <= %s
        """,
        (plaza_identifier, start, end),
        conn=conn,
    )
    if not rows or int(rows[0]["row_count"] or 0) == 0:
        return None
    return int(rows[0]["total"] or 0)


def _sum_revenue(plaza_identifier: str, start: date, end: date, conn=None) -> float | None:
    """Sum ETC class revenue. None when the table or window has no rows."""
    if conn is not None and not _table_exists(conn, REVENUE_DISTRIBUTION_PER_CLASS_TABLE):
        return None
    rows = _fetch_all(
        f"""
        SELECT
            COUNT(*)::int AS row_count,
            COALESCE(SUM(revenue), 0)::float AS total
        FROM {REVENUE_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s AND date >= %s AND date <= %s
        """,
        (plaza_identifier, start, end),
        conn=conn,
    )
    if not rows or int(rows[0]["row_count"] or 0) == 0:
        return None
    return float(rows[0]["total"] or 0)


def _sum_revenue_windows(
    plaza_identifier: str,
    windows: dict[str, tuple[date, date]],
    conn=None,
) -> dict[str, float | None]:
    if not windows:
        return {}
    empty = {label: None for label in windows}
    if conn is not None and not _table_exists(conn, REVENUE_DISTRIBUTION_PER_CLASS_TABLE):
        return empty

    select_parts: list[str] = []
    params: list = []
    min_start: date | None = None
    max_end: date | None = None
    for label, (start, end) in windows.items():
        select_parts.append(
            f"COALESCE(SUM(CASE WHEN date >= %s AND date <= %s "
            f"THEN revenue ELSE 0 END), 0)::float AS {label}"
        )
        select_parts.append(
            f"COUNT(*) FILTER (WHERE date >= %s AND date <= %s)::int AS {label}_n"
        )
        params.extend([start, end, start, end])
        min_start = start if min_start is None else min(min_start, start)
        max_end = end if max_end is None else max(max_end, end)

    params.extend([plaza_identifier, min_start, max_end])
    query = f"""
        SELECT {", ".join(select_parts)}
        FROM {REVENUE_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s AND date >= %s AND date <= %s
    """
    rows = _fetch_all(query, params, conn=conn)
    if not rows:
        return empty
    row = rows[0]
    out: dict[str, float | None] = {}
    for label in windows:
        if int(row.get(f"{label}_n") or 0) == 0:
            out[label] = None
        else:
            out[label] = float(row.get(label) or 0)
    return out


def _build_revenue_series(
    plaza_identifier: str,
    win_start: date,
    win_end: date,
    *,
    conn=None,
) -> tuple[list[dict], list[dict]]:
    """Daily and monthly revenue series for the selected window."""
    if conn is not None and not _table_exists(conn, REVENUE_DISTRIBUTION_PER_CLASS_TABLE):
        return [], []

    daily_rows = _fetch_all(
        f"""
        SELECT date,
               COALESCE(SUM(revenue), 0)::float AS revenue,
               COALESCE(SUM(txn_count), 0)::bigint AS txn_count
        FROM {REVENUE_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s AND date >= %s AND date <= %s
        GROUP BY date
        ORDER BY date ASC
        """,
        (plaza_identifier, win_start, win_end),
        conn=conn,
    )
    revenue_daily = []
    for r in daily_rows:
        d = _as_date(r["date"])
        if d is None:
            continue
        revenue_daily.append(
            {
                "date": d.isoformat(),
                "weekday": WEEKDAYS[d.weekday()],
                "label": f"{d.day} {WEEKDAYS[d.weekday()]}",
                "revenue": round(float(r["revenue"] or 0), 2),
                "txn_count": int(r["txn_count"] or 0),
            }
        )

    monthly_rows = _fetch_all(
        f"""
        SELECT
            EXTRACT(YEAR FROM date)::int AS year,
            EXTRACT(MONTH FROM date)::int AS month,
            COALESCE(SUM(revenue), 0)::float AS revenue,
            COALESCE(SUM(txn_count), 0)::bigint AS txn_count
        FROM {REVENUE_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s AND date >= %s AND date <= %s
        GROUP BY 1, 2
        ORDER BY 1, 2
        """,
        (plaza_identifier, win_start, win_end),
        conn=conn,
    )
    revenue_monthly = []
    for r in monthly_rows:
        year = int(r["year"])
        month = int(r["month"])
        revenue_monthly.append(
            {
                "year": year,
                "month": month,
                "label": f"{MONTH_LABELS[month - 1]} {year}",
                "revenue": round(float(r["revenue"] or 0), 2),
                "txn_count": int(r["txn_count"] or 0),
            }
        )
    return revenue_daily, revenue_monthly


def _money_or_none(value: float | None) -> float | None:
    if value is None:
        return None
    return round(float(value), 2)


def _arpt(revenue: float | None, traffic: int | None) -> float | None:
    if revenue is None or traffic is None or traffic <= 0:
        return None
    return round(float(revenue) / float(traffic), 2)


def _sum_traffic_windows(
    plaza_identifier: str,
    windows: dict[str, tuple[date, date]],
    conn=None,
) -> dict[str, int]:
    """
    Sum txn_count for multiple date windows in one query.
    `windows` maps label -> (start, end). Same totals as repeated `_sum_traffic`.
    """
    if not windows:
        return {}

    select_parts: list[str] = []
    params: list = []
    min_start: date | None = None
    max_end: date | None = None
    for label, (start, end) in windows.items():
        select_parts.append(
            f"COALESCE(SUM(CASE WHEN date >= %s AND date <= %s "
            f"THEN txn_count ELSE 0 END), 0)::bigint AS {label}"
        )
        params.extend([start, end])
        min_start = start if min_start is None else min(min_start, start)
        max_end = end if max_end is None else max(max_end, end)

    params.extend([plaza_identifier, min_start, max_end])
    rows = _fetch_all(
        f"""
        SELECT {", ".join(select_parts)}
        FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s
          AND date >= %s AND date <= %s
        """,
        tuple(params),
        conn=conn,
    )
    if not rows:
        return {label: 0 for label in windows}
    row = rows[0]
    return {label: int(row.get(label) or 0) for label in windows}


def build_plaza_availability(plaza_identifier: str, conn=None) -> dict:
    """Distinct dates / months / years with traffic for range pickers."""
    min_date, max_date = _data_bounds(plaza_identifier, conn=conn)
    if min_date is None or max_date is None:
        return {
            "has_data": False,
            "min_date": None,
            "max_date": None,
            "dates": [],
            "months": [],
            "years": [],
            "defaults": {},
        }

    date_rows = _fetch_all(
        f"""
        SELECT DISTINCT date
        FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s
        ORDER BY date ASC
        """,
        (plaza_identifier,),
        conn=conn,
    )
    dates: list[str] = []
    for row in date_rows:
        d = _as_date(row["date"])
        if d is not None:
            dates.append(d.isoformat())

    month_rows = _fetch_all(
        f"""
        SELECT DISTINCT date_trunc('month', date)::date AS month_start
        FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s
        ORDER BY 1 ASC
        """,
        (plaza_identifier,),
        conn=conn,
    )
    months = []
    for row in month_rows:
        m = _as_date(row["month_start"])
        if m is None:
            continue
        months.append(
            {
                "value": f"{m.year:04d}-{m.month:02d}",
                "label": f"{MONTH_LABELS[m.month - 1]} {m.year}",
            }
        )

    year_rows = _fetch_all(
        f"""
        SELECT DISTINCT EXTRACT(YEAR FROM date)::int AS year
        FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s
        ORDER BY 1 ASC
        """,
        (plaza_identifier,),
        conn=conn,
    )
    years = [int(r["year"]) for r in year_rows if r.get("year") is not None]

    day_start = max_date - timedelta(days=4)
    if min_date and day_start < min_date:
        day_start = min_date
    defaults = {
        "day": {"start": day_start.isoformat(), "end": max_date.isoformat()},
        "mtd": {
            "start": f"{max_date.year:04d}-{max_date.month:02d}",
            "end": f"{max_date.year:04d}-{max_date.month:02d}",
        },
        "ytd": {"start": str(max_date.year), "end": str(max_date.year)},
    }

    return {
        "has_data": True,
        "min_date": min_date.isoformat(),
        "max_date": max_date.isoformat(),
        "dates": dates,
        "months": months,
        "years": years,
        "defaults": defaults,
    }


def _resolve_selection_window(
    period: str,
    *,
    min_date: date,
    max_date: date,
    start_param: str | None = None,
    end_param: str | None = None,
) -> tuple[date, date, bool]:
    """
    Resolve user selection into an inclusive [start, end] window.

    day  → start/end are ISO dates
    mtd  → start/end are YYYY-MM months
    ytd  → start/end are years
    """
    period = (period or "mtd").strip().lower()
    if period not in {"day", "mtd", "ytd"}:
        period = "mtd"

    has_selection = bool(start_param or end_param)

    if period == "day":
        start = _parse_iso_date(start_param) or max_date
        end = _parse_iso_date(end_param) or start
        start = max(min_date, min(start, max_date))
        end = max(min_date, min(end, max_date))
        if start > end:
            start, end = end, start
        return start, end, not has_selection

    if period == "mtd":
        start_m = _parse_month(start_param)
        end_m = _parse_month(end_param)
        if not start_m:
            start_m = (max_date.year, max_date.month)
        if not end_m:
            end_m = start_m
        if start_m > end_m:
            start_m, end_m = end_m, start_m
        start = date(start_m[0], start_m[1], 1)
        end = _month_end(end_m[0], end_m[1])
        start = max(min_date, min(start, max_date))
        end = max(min_date, min(end, max_date))
        if start > end:
            start, end = end, start
        return start, end, not has_selection

    # ytd / year range
    start_y = _parse_year(start_param) or max_date.year
    end_y = _parse_year(end_param) or start_y
    if start_y > end_y:
        start_y, end_y = end_y, start_y
    start = date(start_y, 1, 1)
    end = date(end_y, 12, 31)
    start = max(min_date, min(start, max_date))
    end = max(min_date, min(end, max_date))
    if start > end:
        start, end = end, start
    return start, end, not has_selection


def _pct(part: float, whole: float) -> float | None:
    if whole <= 0:
        return None
    return round(100.0 * part / whole, 1)


def _table_exists(conn, table_name: str) -> bool:
    rows = _fetch_all(
        """
        SELECT 1
        FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = %s
        LIMIT 1
        """,
        (table_name,),
        conn=conn,
    )
    return bool(rows)


def _class_revenue_by_window(
    plaza_identifier: str,
    win_start: date,
    win_end: date,
    ly_start: date,
    ly_end: date,
    *,
    conn,
) -> list[dict]:
    """Hourly ETC settlement rolled up by vehicle class. Empty when table or rows are missing."""
    if not _table_exists(conn, REVENUE_DISTRIBUTION_PER_CLASS_TABLE):
        return []

    current_rows = _fetch_all(
        f"""
        SELECT
            vehicle_class,
            COALESCE(SUM(revenue), 0)::float AS revenue
        FROM {REVENUE_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s AND date >= %s AND date <= %s
        GROUP BY vehicle_class
        """,
        (plaza_identifier, win_start, win_end),
        conn=conn,
    )
    ly_rows = _fetch_all(
        f"""
        SELECT
            vehicle_class,
            COALESCE(SUM(revenue), 0)::float AS revenue
        FROM {REVENUE_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s AND date >= %s AND date <= %s
        GROUP BY vehicle_class
        """,
        (plaza_identifier, ly_start, ly_end),
        conn=conn,
    )
    ly_map = {r["vehicle_class"]: float(r["revenue"] or 0) for r in ly_rows}
    out: list[dict] = []
    for row in current_rows:
        revenue = float(row["revenue"] or 0)
        revenue_ly = float(ly_map.get(row["vehicle_class"], 0))
        out.append(
            {
                "vehicle_class": row["vehicle_class"],
                "revenue": round(revenue, 2),
                "revenue_ly": round(revenue_ly, 2),
                "vs_ly_pct": _delta_pct(revenue, revenue_ly),
            }
        )
    out.sort(key=lambda item: item["revenue"], reverse=True)
    return out


def _delta_pct(current: float | None, previous: float | None) -> float | None:
    if current is None or previous is None or previous <= 0:
        return None
    return round(100.0 * (current - previous) / previous, 1)


def _empty_payload(period: str, availability: dict | None = None) -> dict:
    return {
        "period": period if period in {"day", "mtd", "ytd"} else "mtd",
        "has_data": False,
        "used_fallback": False,
        "as_of_date": None,
        "latest_date": None,
        "start_date": None,
        "end_date": None,
        "range_label": None,
        "selection": {"start": None, "end": None},
        "trend_grain": "day",
        "availability": availability
        or {
            "has_data": False,
            "min_date": None,
            "max_date": None,
            "dates": [],
            "months": [],
            "years": [],
            "defaults": {},
        },
        "kpis": {
            "traffic_period": None,
            "traffic_today": None,
            "traffic_mtd": None,
            "traffic_ytd": None,
            "revenue_period": None,
            "revenue_today": None,
            "revenue_mtd": None,
            "revenue_ytd": None,
            "arpt": None,
            "revenue_txn_period": None,
            "revenue_avg_daily_year": None,
            "revenue_avg_monthly_year": None,
            "revenue_avg_year": None,
            "etc_share": None,
            "exempt_share": None,
            "cash_share": None,
            "upi_share": None,
            "vs_ly_traffic_pct": None,
            "vs_ly_revenue_pct": None,
            "revenue_ly": None,
            "day_date": None,
            "mtd_start": None,
            "mtd_end": None,
            "ytd_start": None,
            "ytd_end": None,
        },
        "daily_trend": [],
        "hourly_avg_profile": [],
        "weekday_avg_profile": [],
        "revenue": {"daily": [], "monthly": []},
        "class_mix": [],
        "class_revenue": [],
        "mop_mix": [],
        "lane_throughput": [],
        "gap": {
            "overall": {"avg": None, "min": None, "max": None, "lt2_count": 0},
            "by_lane": [],
            "trend": [],
        },
        "class_distribution": {
            "totals": [],
            "trend": {"categories": [], "dates": [], "series": []},
            "by_lane": {"lanes": [], "series": []},
        },
        "mop_distribution": {
            "totals": [],
            "trend": {"categories": [], "dates": [], "series": []},
            "by_lane": {"lanes": [], "series": []},
            "by_class": {"classes": [], "series": []},
        },
        "summary": {
            "by_mop": [],
            "by_class": [],
            "by_lane": [],
            "mop_x_lane": {"lanes": [], "series": []},
            "mop_x_class": {"classes": [], "series": []},
            "class_x_lane": {"lanes": [], "series": []},
        },
    }


def _selection_echo(period: str, start: date, end: date) -> dict:
    if period == "day":
        return {"start": start.isoformat(), "end": end.isoformat()}
    if period == "mtd":
        return {
            "start": f"{start.year:04d}-{start.month:02d}",
            "end": f"{end.year:04d}-{end.month:02d}",
        }
    return {"start": str(start.year), "end": str(end.year)}


def _trend_label(d: date, hour: str | None, *, span_days: int, use_hourly: bool) -> str:
    if use_hourly:
        hour_text = str(hour or "")
        if span_days == 1:
            return hour_text
        return f"{d.day} {WEEKDAYS[d.weekday()]} {hour_text}"
    return f"{d.day} {WEEKDAYS[d.weekday()]}"


def _stacked_series(
    categories: list[str],
    keys: list[str],
    values_by_cat_key: dict[tuple[str, str], int],
    *,
    name_key: str = "name",
) -> list[dict]:
    series = []
    for key in keys:
        series.append(
            {
                name_key: key,
                "name": key,
                "data": [int(values_by_cat_key.get((cat, key), 0)) for cat in categories],
            }
        )
    return series


def _build_gap_block(
    plaza_identifier: str,
    win_start: date,
    win_end: date,
    *,
    use_hourly: bool,
    span_days: int,
    conn=None,
) -> dict:
    lane_cols = list(LANES.items())  # (L01, l01)
    if not lane_cols:
        return {
            "overall": {"avg": None, "min": None, "max": None, "lt2_count": 0},
            "by_lane": [],
            "trend": [],
        }

    # One UNION ALL of non-null lane readings — same averaging as the prior Python loop.
    union_parts: list[str] = []
    for lane, col in lane_cols:
        union_parts.append(
            f"""
            SELECT date, hour, '{lane}' AS lane,
                   {col}::float AS gap_val,
                   COALESCE({col}_lt2_count, 0)::bigint AS lt2
            FROM {GAP_DISTRIBUTION_TABLE}
            WHERE plaza_identifier = %s AND date >= %s AND date <= %s
              AND {col} IS NOT NULL
            """
        )
    union_sql = " UNION ALL ".join(union_parts)
    # Each union arm needs the same 3 params.
    base_params = (plaza_identifier, win_start, win_end)
    union_params = base_params * len(lane_cols)

    by_lane_rows = _fetch_all(
        f"""
        SELECT lane,
               AVG(gap_val)::float AS avg,
               MIN(gap_val)::float AS min,
               MAX(gap_val)::float AS max,
               COALESCE(SUM(lt2), 0)::bigint AS lt2_count
        FROM ({union_sql}) AS lane_gaps
        GROUP BY lane
        ORDER BY lane ASC
        """,
        union_params,
        conn=conn,
    )
    by_lane = []
    for row in by_lane_rows:
        by_lane.append(
            {
                "lane": str(row["lane"]),
                "avg": round(float(row["avg"]), 2) if row["avg"] is not None else None,
                "min": round(float(row["min"]), 2) if row["min"] is not None else None,
                "max": round(float(row["max"]), 2) if row["max"] is not None else None,
                "lt2_count": int(row["lt2_count"] or 0),
            }
        )

    overall_rows = _fetch_all(
        f"""
        SELECT AVG(gap_val)::float AS avg,
               MIN(gap_val)::float AS min,
               MAX(gap_val)::float AS max,
               COALESCE(SUM(lt2), 0)::bigint AS lt2_count
        FROM ({union_sql}) AS lane_gaps
        """,
        union_params,
        conn=conn,
    )
    overall_row = overall_rows[0] if overall_rows else {}
    overall = {
        "avg": (
            round(float(overall_row["avg"]), 2)
            if overall_row.get("avg") is not None
            else None
        ),
        "min": (
            round(float(overall_row["min"]), 2)
            if overall_row.get("min") is not None
            else None
        ),
        "max": (
            round(float(overall_row["max"]), 2)
            if overall_row.get("max") is not None
            else None
        ),
        "lt2_count": int(overall_row.get("lt2_count") or 0),
    }

    if use_hourly:
        trend_rows = _fetch_all(
            f"""
            SELECT date, hour,
                   AVG(gap_val)::float AS avg_gap,
                   COALESCE(SUM(lt2), 0)::bigint AS lt2_count
            FROM ({union_sql}) AS lane_gaps
            GROUP BY date, hour
            ORDER BY date ASC, hour ASC
            """,
            union_params,
            conn=conn,
        )
    else:
        trend_rows = _fetch_all(
            f"""
            SELECT date,
                   AVG(gap_val)::float AS avg_gap,
                   COALESCE(SUM(lt2), 0)::bigint AS lt2_count
            FROM ({union_sql}) AS lane_gaps
            GROUP BY date
            ORDER BY date ASC
            """,
            union_params,
            conn=conn,
        )

    trend = []
    for row in trend_rows:
        d = _as_date(row.get("date"))
        if d is None:
            continue
        hour = str(row.get("hour") or "") if use_hourly else None
        avg = row.get("avg_gap")
        trend.append(
            {
                "date": d.isoformat(),
                "hour": hour,
                "label": _trend_label(
                    d, hour if use_hourly else None, span_days=span_days, use_hourly=use_hourly
                ),
                "avg_gap": round(float(avg), 2) if avg is not None else None,
                "lt2_count": int(row.get("lt2_count") or 0),
            }
        )

    return {"overall": overall, "by_lane": by_lane, "trend": trend}


def _build_class_distribution_block(
    plaza_identifier: str,
    win_start: date,
    win_end: date,
    *,
    use_hourly: bool,
    span_days: int,
    class_mix: list[dict],
    conn=None,
) -> dict:
    totals = [
        {"vehicle_class": row["vehicle_class"], "count": int(row["count"])}
        for row in class_mix
    ]
    class_order = [row["vehicle_class"] for row in totals]

    if use_hourly:
        trend_rows = _fetch_all(
            f"""
            SELECT date, hour, vehicle_class, COALESCE(SUM(txn_count), 0)::bigint AS count
            FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
            WHERE plaza_identifier = %s AND date >= %s AND date <= %s
            GROUP BY date, hour, vehicle_class
            ORDER BY date ASC, hour ASC
            """,
            (plaza_identifier, win_start, win_end),
            conn=conn,
        )
    else:
        trend_rows = _fetch_all(
            f"""
            SELECT date, vehicle_class, COALESCE(SUM(txn_count), 0)::bigint AS count
            FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
            WHERE plaza_identifier = %s AND date >= %s AND date <= %s
            GROUP BY date, vehicle_class
            ORDER BY date ASC
            """,
            (plaza_identifier, win_start, win_end),
            conn=conn,
        )

    category_keys: list[tuple] = []
    category_labels: dict[tuple, str] = {}
    values: dict[tuple[str, str], int] = {}
    seen_classes: set[str] = set(class_order)

    for row in trend_rows:
        d = _as_date(row["date"])
        if d is None:
            continue
        vehicle_class = str(row["vehicle_class"])
        seen_classes.add(vehicle_class)
        if use_hourly:
            hour = str(row.get("hour") or "")
            key = (d, hour)
            label = _trend_label(d, hour, span_days=span_days, use_hourly=True)
        else:
            key = (d,)
            label = _trend_label(d, None, span_days=span_days, use_hourly=False)
        if key not in category_labels:
            category_keys.append(key)
            category_labels[key] = label
        cat_label = category_labels[key]
        values[(cat_label, vehicle_class)] = int(row["count"])

    categories = [category_labels[k] for k in category_keys]
    category_dates = [
        (k[0].isoformat() if hasattr(k[0], "isoformat") else str(k[0])[:10])
        for k in category_keys
    ]
    ordered_classes = class_order + sorted(seen_classes - set(class_order))
    trend_series = _stacked_series(categories, ordered_classes, values)

    lane_rows = _fetch_all(
        f"""
        SELECT lane, vehicle_class, COALESCE(SUM(txn_count), 0)::bigint AS count
        FROM {CLASS_DISTRIBUTION_PER_LANE_TABLE}
        WHERE plaza_identifier = %s AND date >= %s AND date <= %s
        GROUP BY lane, vehicle_class
        ORDER BY lane ASC, count DESC
        """,
        (plaza_identifier, win_start, win_end),
        conn=conn,
    )
    lanes: list[str] = []
    lane_values: dict[tuple[str, str], int] = {}
    lane_classes: set[str] = set()
    for row in lane_rows:
        lane = str(row["lane"])
        vehicle_class = str(row["vehicle_class"])
        if lane not in lanes:
            lanes.append(lane)
        lane_classes.add(vehicle_class)
        lane_values[(lane, vehicle_class)] = int(row["count"])

    lane_class_order = [c for c in ordered_classes if c in lane_classes] + sorted(
        lane_classes - set(ordered_classes)
    )
    by_lane_series = _stacked_series(lanes, lane_class_order, lane_values)

    return {
        "totals": totals,
        "trend": {
            "categories": categories,
            "dates": category_dates,
            "series": trend_series,
        },
        "by_lane": {"lanes": lanes, "series": by_lane_series},
    }


def _build_mop_distribution_block(
    plaza_identifier: str,
    win_start: date,
    win_end: date,
    *,
    use_hourly: bool,
    span_days: int,
    mop_mix: list[dict],
    conn=None,
) -> dict:
    totals = [{"mop": row["mop"], "count": int(row["count"])} for row in mop_mix]
    mop_order = [row["mop"] for row in totals]

    if use_hourly:
        trend_rows = _fetch_all(
            f"""
            SELECT date, hour, mop, COALESCE(SUM(txn_count), 0)::bigint AS count
            FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
            WHERE plaza_identifier = %s AND date >= %s AND date <= %s
            GROUP BY date, hour, mop
            ORDER BY date ASC, hour ASC
            """,
            (plaza_identifier, win_start, win_end),
            conn=conn,
        )
    else:
        trend_rows = _fetch_all(
            f"""
            SELECT date, mop, COALESCE(SUM(txn_count), 0)::bigint AS count
            FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
            WHERE plaza_identifier = %s AND date >= %s AND date <= %s
            GROUP BY date, mop
            ORDER BY date ASC
            """,
            (plaza_identifier, win_start, win_end),
            conn=conn,
        )

    category_keys: list[tuple] = []
    category_labels: dict[tuple, str] = {}
    values: dict[tuple[str, str], int] = {}
    seen_mops: set[str] = set(mop_order)

    for row in trend_rows:
        d = _as_date(row["date"])
        if d is None:
            continue
        mop = str(row["mop"])
        seen_mops.add(mop)
        if use_hourly:
            hour = str(row.get("hour") or "")
            key = (d, hour)
            label = _trend_label(d, hour, span_days=span_days, use_hourly=True)
        else:
            key = (d,)
            label = _trend_label(d, None, span_days=span_days, use_hourly=False)
        if key not in category_labels:
            category_keys.append(key)
            category_labels[key] = label
        values[(category_labels[key], mop)] = int(row["count"])

    categories = [category_labels[k] for k in category_keys]
    category_dates = [
        (k[0].isoformat() if hasattr(k[0], "isoformat") else str(k[0])[:10])
        for k in category_keys
    ]
    ordered_mops = mop_order + sorted(seen_mops - set(mop_order))
    trend_series = _stacked_series(categories, ordered_mops, values)

    lane_rows = _fetch_all(
        f"""
        SELECT lane, mop, COALESCE(SUM(txn_count), 0)::bigint AS count
        FROM {MOP_DISTRIBUTION_PER_LANE_TABLE}
        WHERE plaza_identifier = %s AND date >= %s AND date <= %s
        GROUP BY lane, mop
        ORDER BY lane ASC, count DESC
        """,
        (plaza_identifier, win_start, win_end),
        conn=conn,
    )
    lanes: list[str] = []
    lane_values: dict[tuple[str, str], int] = {}
    lane_mops: set[str] = set()
    for row in lane_rows:
        lane = str(row["lane"])
        mop = str(row["mop"])
        if lane not in lanes:
            lanes.append(lane)
        lane_mops.add(mop)
        lane_values[(lane, mop)] = int(row["count"])
    lane_mop_order = [m for m in ordered_mops if m in lane_mops] + sorted(
        lane_mops - set(ordered_mops)
    )
    by_lane_series = _stacked_series(lanes, lane_mop_order, lane_values)

    class_rows = _fetch_all(
        f"""
        SELECT vehicle_class, mop, COALESCE(SUM(txn_count), 0)::bigint AS count
        FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s AND date >= %s AND date <= %s
        GROUP BY vehicle_class, mop
        ORDER BY vehicle_class ASC, count DESC
        """,
        (plaza_identifier, win_start, win_end),
        conn=conn,
    )
    classes: list[str] = []
    class_values: dict[tuple[str, str], int] = {}
    class_mops: set[str] = set()
    for row in class_rows:
        vehicle_class = str(row["vehicle_class"])
        mop = str(row["mop"])
        if vehicle_class not in classes:
            classes.append(vehicle_class)
        class_mops.add(mop)
        class_values[(vehicle_class, mop)] = int(row["count"])
    class_mop_order = [m for m in ordered_mops if m in class_mops] + sorted(
        class_mops - set(ordered_mops)
    )
    by_class_series = _stacked_series(classes, class_mop_order, class_values)

    return {
        "totals": totals,
        "trend": {
            "categories": categories,
            "dates": category_dates,
            "series": trend_series,
        },
        "by_lane": {"lanes": lanes, "series": by_lane_series},
        "by_class": {"classes": classes, "series": by_class_series},
    }


def _build_summary_block(
    mop_mix: list[dict],
    class_mix: list[dict],
    lane_throughput: list[dict],
    mop_distribution: dict,
    class_distribution: dict,
) -> dict:
    return {
        "by_mop": [{"mop": r["mop"], "count": int(r["count"])} for r in mop_mix],
        "by_class": [
            {"vehicle_class": r["vehicle_class"], "count": int(r["count"])}
            for r in class_mix
        ],
        "by_lane": [
            {"lane": r["lane"], "count": int(r["count"])} for r in lane_throughput
        ],
        "mop_x_lane": mop_distribution.get("by_lane") or {"lanes": [], "series": []},
        "mop_x_class": mop_distribution.get("by_class")
        or {"classes": [], "series": []},
        "class_x_lane": class_distribution.get("by_lane") or {"lanes": [], "series": []},
    }


def build_plaza_numbers(
    plaza_identifier: str,
    period: str = "mtd",
    *,
    start: str | None = None,
    end: str | None = None,
) -> dict:
    period = (period or "mtd").strip().lower()
    if period not in {"day", "mtd", "ytd"}:
        period = "mtd"

    with psycopg2.connect(**get_analytics_db_connection_kwargs()) as conn:
        return _build_plaza_numbers_with_conn(
            conn,
            plaza_identifier,
            period,
            start=start,
            end=end,
        )


def _build_plaza_numbers_with_conn(
    conn,
    plaza_identifier: str,
    period: str,
    *,
    start: str | None = None,
    end: str | None = None,
) -> dict:
    availability = build_plaza_availability(plaza_identifier, conn=conn)
    min_date = _parse_iso_date(availability.get("min_date"))
    max_date = _parse_iso_date(availability.get("max_date"))
    if min_date is None or max_date is None:
        return _empty_payload(period, availability)

    win_start, win_end, used_default = _resolve_selection_window(
        period,
        min_date=min_date,
        max_date=max_date,
        start_param=start,
        end_param=end,
    )
    ly_start, ly_end = _ly_window(win_start, win_end)

    # Snapshot KPIs always use the latest available day
    day_start, day_end = _window_for_period("day", max_date)
    mtd_start, mtd_end = _window_for_period("mtd", max_date)
    ytd_start, ytd_end = _window_for_period("ytd", max_date)

    traffic = _sum_traffic_windows(
        plaza_identifier,
        {
            "traffic_period": (win_start, win_end),
            "traffic_today": (day_start, day_end),
            "traffic_mtd": (mtd_start, mtd_end),
            "traffic_ytd": (ytd_start, ytd_end),
            "traffic_ly": (ly_start, ly_end),
        },
        conn=conn,
    )
    traffic_period = traffic["traffic_period"]
    traffic_today = traffic["traffic_today"]
    traffic_mtd = traffic["traffic_mtd"]
    traffic_ytd = traffic["traffic_ytd"]
    traffic_ly = traffic["traffic_ly"]

    revenue_windows = _sum_revenue_windows(
        plaza_identifier,
        {
            "revenue_period": (win_start, win_end),
            "revenue_today": (day_start, day_end),
            "revenue_mtd": (mtd_start, mtd_end),
            "revenue_ytd": (ytd_start, ytd_end),
            "revenue_ly": (ly_start, ly_end),
        },
        conn=conn,
    )
    revenue_period = revenue_windows["revenue_period"]
    revenue_today = revenue_windows["revenue_today"]
    revenue_mtd = revenue_windows["revenue_mtd"]
    revenue_ytd = revenue_windows["revenue_ytd"]
    revenue_ly = revenue_windows["revenue_ly"]
    revenue_txn_period = _sum_revenue_txns(
        plaza_identifier, win_start, win_end, conn=conn
    )
    arpt = _arpt(revenue_period, revenue_txn_period)

    # Calendar-year averages (explicitly not the selected interval).
    cal_year = max_date.year
    cal_year_start = date(cal_year, 1, 1)
    cal_year_end = max_date
    cal_year_revenue = _sum_revenue(
        plaza_identifier, cal_year_start, cal_year_end, conn=conn
    )
    if not _table_exists(conn, REVENUE_DISTRIBUTION_PER_CLASS_TABLE):
        day_count = 0
        month_count = 0
    else:
        revenue_day_rows = _fetch_all(
            f"""
            SELECT COUNT(DISTINCT date)::int AS day_count,
                   COUNT(DISTINCT date_trunc('month', date))::int AS month_count
            FROM {REVENUE_DISTRIBUTION_PER_CLASS_TABLE}
            WHERE plaza_identifier = %s AND date >= %s AND date <= %s
            """,
            (plaza_identifier, cal_year_start, cal_year_end),
            conn=conn,
        )
        day_count = int(revenue_day_rows[0]["day_count"] or 0) if revenue_day_rows else 0
        month_count = int(revenue_day_rows[0]["month_count"] or 0) if revenue_day_rows else 0
    revenue_avg_daily_year = (
        round(cal_year_revenue / day_count, 2)
        if cal_year_revenue is not None and day_count > 0
        else None
    )
    revenue_avg_monthly_year = (
        round(cal_year_revenue / month_count, 2)
        if cal_year_revenue is not None and month_count > 0
        else None
    )

    mop_rows = _fetch_all(
        f"""
        SELECT mop, COALESCE(SUM(txn_count), 0)::bigint AS count
        FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s AND date >= %s AND date <= %s
        GROUP BY mop
        ORDER BY count DESC
        """,
        (plaza_identifier, win_start, win_end),
        conn=conn,
    )
    mop_mix = [{"mop": r["mop"], "count": int(r["count"])} for r in mop_rows]
    mop_map = {r["mop"]: int(r["count"]) for r in mop_rows}
    etc = mop_map.get("fastag", 0)
    exempt = mop_map.get("exempt", 0)
    cash = mop_map.get("cash", 0)
    upi = mop_map.get("upi", 0)

    class_rows = _fetch_all(
        f"""
        SELECT
          vehicle_class,
          COALESCE(SUM(txn_count), 0)::bigint AS count,
          COALESCE(SUM(CASE WHEN mop = 'fastag' THEN txn_count ELSE 0 END), 0)::bigint AS etc,
          COALESCE(SUM(CASE WHEN mop = 'cash' THEN txn_count ELSE 0 END), 0)::bigint AS cash,
          COALESCE(SUM(CASE WHEN mop = 'upi' THEN txn_count ELSE 0 END), 0)::bigint AS upi,
          COALESCE(SUM(CASE WHEN mop = 'exempt' THEN txn_count ELSE 0 END), 0)::bigint AS exempt
        FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s AND date >= %s AND date <= %s
        GROUP BY vehicle_class
        ORDER BY count DESC
        """,
        (plaza_identifier, win_start, win_end),
        conn=conn,
    )
    class_ly_rows = _fetch_all(
        f"""
        SELECT vehicle_class, COALESCE(SUM(txn_count), 0)::bigint AS count
        FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
        WHERE plaza_identifier = %s AND date >= %s AND date <= %s
        GROUP BY vehicle_class
        """,
        (plaza_identifier, ly_start, ly_end),
        conn=conn,
    )
    class_ly = {r["vehicle_class"]: int(r["count"]) for r in class_ly_rows}
    class_mix = []
    for r in class_rows:
        count = int(r["count"])
        count_ly = int(class_ly.get(r["vehicle_class"], 0))
        class_mix.append(
            {
                "vehicle_class": r["vehicle_class"],
                "count": count,
                "count_ly": count_ly,
                "etc": int(r["etc"]),
                "cash": int(r["cash"]),
                "upi": int(r["upi"]),
                "exempt": int(r["exempt"]),
                "vs_ly_pct": _delta_pct(count, count_ly),
            }
        )

    class_revenue = _class_revenue_by_window(
        plaza_identifier,
        win_start,
        win_end,
        ly_start,
        ly_end,
        conn=conn,
    )

    lane_rows = _fetch_all(
        f"""
        SELECT lane, COALESCE(SUM(txn_count), 0)::bigint AS count
        FROM {MOP_DISTRIBUTION_PER_LANE_TABLE}
        WHERE plaza_identifier = %s AND date >= %s AND date <= %s
        GROUP BY lane
        ORDER BY lane ASC
        """,
        (plaza_identifier, win_start, win_end),
        conn=conn,
    )
    if not lane_rows:
        lane_rows = _fetch_all(
            f"""
            SELECT lane, COALESCE(SUM(txn_count), 0)::bigint AS count
            FROM {CLASS_DISTRIBUTION_PER_LANE_TABLE}
            WHERE plaza_identifier = %s AND date >= %s AND date <= %s
            GROUP BY lane
            ORDER BY lane ASC
            """,
            (plaza_identifier, win_start, win_end),
            conn=conn,
        )
    lane_throughput = [{"lane": r["lane"], "count": int(r["count"])} for r in lane_rows]

    span_days = (win_end - win_start).days + 1
    use_hourly = span_days <= 2
    trend_grain = "hour" if use_hourly else "day"

    if use_hourly:
        hourly_rows = _fetch_all(
            f"""
            SELECT date, hour, COALESCE(SUM(txn_count), 0)::bigint AS traffic
            FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
            WHERE plaza_identifier = %s AND date >= %s AND date <= %s
            GROUP BY date, hour
            ORDER BY date ASC, hour ASC
            """,
            (plaza_identifier, win_start, win_end),
            conn=conn,
        )
        hourly_ly_rows = _fetch_all(
            f"""
            SELECT date, hour, COALESCE(SUM(txn_count), 0)::bigint AS traffic
            FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
            WHERE plaza_identifier = %s AND date >= %s AND date <= %s
            GROUP BY date, hour
            ORDER BY date ASC, hour ASC
            """,
            (plaza_identifier, ly_start, ly_end),
            conn=conn,
        )
        ly_by_hour = {}
        for r in hourly_ly_rows:
            d = _as_date(r["date"])
            if d is None:
                continue
            ly_by_hour[(d.month, d.day, str(r["hour"]))] = int(r["traffic"])

        daily_trend = []
        for r in sorted(hourly_rows, key=_hour_row_sort_key):
            d = _as_date(r["date"])
            if d is None:
                continue
            hour = str(r["hour"])
            if span_days == 1:
                label = hour
            else:
                label = f"{d.day} {WEEKDAYS[d.weekday()]} {hour}"
            daily_trend.append(
                {
                    "date": d.isoformat(),
                    "hour": hour,
                    "weekday": WEEKDAYS[d.weekday()],
                    "label": label,
                    "traffic": int(r["traffic"]),
                    "traffic_ly": ly_by_hour.get((d.month, d.day, hour)),
                }
            )
    else:
        daily_rows = _fetch_all(
            f"""
            SELECT date, COALESCE(SUM(txn_count), 0)::bigint AS traffic
            FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
            WHERE plaza_identifier = %s AND date >= %s AND date <= %s
            GROUP BY date
            ORDER BY date ASC
            """,
            (plaza_identifier, win_start, win_end),
            conn=conn,
        )
        daily_ly_rows = _fetch_all(
            f"""
            SELECT date, COALESCE(SUM(txn_count), 0)::bigint AS traffic
            FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
            WHERE plaza_identifier = %s AND date >= %s AND date <= %s
            GROUP BY date
            ORDER BY date ASC
            """,
            (plaza_identifier, ly_start, ly_end),
            conn=conn,
        )
        ly_by_doy = {}
        for r in daily_ly_rows:
            d = _as_date(r["date"])
            if d is None:
                continue
            ly_by_doy[(d.month, d.day)] = int(r["traffic"])

        daily_trend = []
        for r in daily_rows:
            d = _as_date(r["date"])
            if d is None:
                continue
            daily_trend.append(
                {
                    "date": d.isoformat(),
                    "weekday": WEEKDAYS[d.weekday()],
                    "label": f"{d.day} {WEEKDAYS[d.weekday()]}",
                    "traffic": int(r["traffic"]),
                    "traffic_ly": ly_by_doy.get((d.month, d.day)),
                }
            )

    if win_start == win_end:
        range_label = (
            f"{win_start.day} {WEEKDAYS[win_start.weekday()]} "
            f"{win_start.strftime('%b %Y')}"
        )
    else:
        range_label = (
            f"{win_start.strftime('%d %b %Y')} → {win_end.strftime('%d %b %Y')}"
        )

    hourly_avg_profile, weekday_avg_profile = _build_avg_profiles(
        plaza_identifier,
        win_start,
        win_end,
        daily_trend,
        conn=conn,
    )

    revenue_daily, revenue_monthly = _build_revenue_series(
        plaza_identifier,
        win_start,
        win_end,
        conn=conn,
    )
    # Attach day-level revenue onto traffic trend points when grain is day.
    if not use_hourly and revenue_daily:
        rev_by_date = {r["date"]: r["revenue"] for r in revenue_daily}
        for point in daily_trend:
            point["revenue"] = rev_by_date.get(point.get("date"))

    gap = _build_gap_block(
        plaza_identifier,
        win_start,
        win_end,
        use_hourly=use_hourly,
        span_days=span_days,
        conn=conn,
    )
    class_distribution = _build_class_distribution_block(
        plaza_identifier,
        win_start,
        win_end,
        use_hourly=use_hourly,
        span_days=span_days,
        class_mix=class_mix,
        conn=conn,
    )
    mop_distribution = _build_mop_distribution_block(
        plaza_identifier,
        win_start,
        win_end,
        use_hourly=use_hourly,
        span_days=span_days,
        mop_mix=mop_mix,
        conn=conn,
    )
    summary = _build_summary_block(
        mop_mix,
        class_mix,
        lane_throughput,
        mop_distribution,
        class_distribution,
    )

    return {
        "period": period,
        "has_data": True,
        "used_fallback": used_default,
        "as_of_date": win_end.isoformat(),
        "latest_date": max_date.isoformat(),
        "start_date": win_start.isoformat(),
        "end_date": win_end.isoformat(),
        "range_label": range_label,
        "selection": _selection_echo(period, win_start, win_end),
        "availability": availability,
        "trend_grain": trend_grain,
        "kpis": {
            "traffic_period": traffic_period,
            "traffic_today": traffic_today,
            "traffic_mtd": traffic_mtd,
            "traffic_ytd": traffic_ytd,
            "revenue_period": _money_or_none(revenue_period),
            "revenue_today": _money_or_none(revenue_today),
            "revenue_mtd": _money_or_none(revenue_mtd),
            "revenue_ytd": _money_or_none(revenue_ytd),
            "arpt": arpt,
            "revenue_txn_period": revenue_txn_period,
            "revenue_avg_daily_year": revenue_avg_daily_year,
            "revenue_avg_monthly_year": revenue_avg_monthly_year,
            "revenue_avg_year": cal_year,
            "etc_share": _pct(etc, traffic_period),
            "exempt_share": _pct(exempt, traffic_period),
            "cash_share": _pct(cash, traffic_period),
            "upi_share": _pct(upi, traffic_period),
            "vs_ly_traffic_pct": _delta_pct(traffic_period, traffic_ly),
            "vs_ly_revenue_pct": _delta_pct(revenue_period, revenue_ly),
            "revenue_ly": _money_or_none(revenue_ly),
            "day_date": day_end.isoformat(),
            "mtd_start": mtd_start.isoformat(),
            "mtd_end": mtd_end.isoformat(),
            "ytd_start": ytd_start.isoformat(),
            "ytd_end": ytd_end.isoformat(),
        },
        "daily_trend": daily_trend,
        "hourly_avg_profile": hourly_avg_profile,
        "weekday_avg_profile": weekday_avg_profile,
        "revenue": {
            "daily": revenue_daily,
            "monthly": revenue_monthly,
        },
        "class_mix": class_mix,
        "class_revenue": class_revenue,
        "mop_mix": mop_mix,
        "lane_throughput": lane_throughput,
        "gap": gap,
        "class_distribution": class_distribution,
        "mop_distribution": mop_distribution,
        "summary": summary,
    }


def _plaza_ids_for_company(company_identifier: str) -> list[str]:
    rows = (
        Plaza.query.join(Spv, Plaza.spv_identifier == Spv.spv_identifier)
        .filter(Spv.company_identifier == company_identifier)
        .with_entities(Plaza.plaza_identifier)
        .all()
    )
    return [r[0] for r in rows]


def _metrics_by_plaza(
    plaza_ids: list[str],
    win_start: date,
    win_end: date,
    *,
    conn=None,
) -> tuple[dict[str, int], dict[str, float]]:
    """Return (traffic_by_plaza, revenue_by_plaza) for the window."""
    traffic_map: dict[str, int] = {}
    revenue_map: dict[str, float] = {}
    if not plaza_ids:
        return traffic_map, revenue_map

    placeholders = ",".join(["%s"] * len(plaza_ids))
    owns_connection = conn is None
    analytics_conn = conn or psycopg2.connect(**get_analytics_db_connection_kwargs())
    try:
        traffic_rows = _fetch_all(
            f"""
            SELECT plaza_identifier, COALESCE(SUM(txn_count), 0)::bigint AS traffic
            FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
            WHERE plaza_identifier IN ({placeholders})
              AND date >= %s AND date <= %s
            GROUP BY plaza_identifier
            """,
            (*plaza_ids, win_start, win_end),
            conn=analytics_conn,
        )
        for row in traffic_rows:
            traffic_map[str(row["plaza_identifier"])] = int(row["traffic"] or 0)

        has_class_revenue = _table_exists(
            analytics_conn, REVENUE_DISTRIBUTION_PER_CLASS_TABLE
        )
        has_daily_revenue = _table_exists(
            analytics_conn, PLAZA_DAILY_REVENUE_TABLE
        )

        if has_class_revenue and has_daily_revenue:
            # Prefer the ETC analytical revenue for each date. Keep the legacy
            # daily submission value only for dates without ETC revenue rows.
            revenue_query = f"""
                WITH class_daily AS (
                    SELECT plaza_identifier, date, SUM(revenue) AS revenue
                    FROM {REVENUE_DISTRIBUTION_PER_CLASS_TABLE}
                    WHERE plaza_identifier IN ({placeholders})
                      AND date >= %s AND date <= %s
                    GROUP BY plaza_identifier, date
                ), legacy_daily AS (
                    SELECT plaza_identifier, date, SUM(revenue) AS revenue
                    FROM {PLAZA_DAILY_REVENUE_TABLE}
                    WHERE plaza_identifier IN ({placeholders})
                      AND date >= %s AND date <= %s
                    GROUP BY plaza_identifier, date
                ), preferred_daily AS (
                    SELECT
                        COALESCE(c.plaza_identifier, l.plaza_identifier) AS plaza_identifier,
                        COALESCE(c.date, l.date) AS date,
                        CASE WHEN c.plaza_identifier IS NOT NULL
                             THEN c.revenue ELSE l.revenue END AS revenue
                    FROM class_daily c
                    FULL OUTER JOIN legacy_daily l
                      ON l.plaza_identifier = c.plaza_identifier
                     AND l.date = c.date
                )
                SELECT plaza_identifier,
                       COALESCE(SUM(revenue), 0)::float AS revenue
                FROM preferred_daily
                GROUP BY plaza_identifier
            """
            revenue_params = (
                *plaza_ids,
                win_start,
                win_end,
                *plaza_ids,
                win_start,
                win_end,
            )
        elif has_class_revenue:
            revenue_query = f"""
                SELECT plaza_identifier,
                       COALESCE(SUM(revenue), 0)::float AS revenue
                FROM {REVENUE_DISTRIBUTION_PER_CLASS_TABLE}
                WHERE plaza_identifier IN ({placeholders})
                  AND date >= %s AND date <= %s
                GROUP BY plaza_identifier
            """
            revenue_params = (*plaza_ids, win_start, win_end)
        elif has_daily_revenue:
            revenue_query = f"""
                SELECT plaza_identifier,
                       COALESCE(SUM(revenue), 0)::float AS revenue
                FROM {PLAZA_DAILY_REVENUE_TABLE}
                WHERE plaza_identifier IN ({placeholders})
                  AND date >= %s AND date <= %s
                GROUP BY plaza_identifier
            """
            revenue_params = (*plaza_ids, win_start, win_end)
        else:
            revenue_query = None
            revenue_params = ()

        if revenue_query:
            revenue_rows = _fetch_all(
                revenue_query,
                revenue_params,
                conn=analytics_conn,
            )
            for row in revenue_rows:
                revenue_map[str(row["plaza_identifier"])] = float(
                    row["revenue"] or 0
                )
    finally:
        if owns_connection:
            analytics_conn.close()

    return traffic_map, revenue_map


def build_portfolio_rollup(companies: list[dict]) -> dict:
    """
    Expandable portfolio tree for the latest calendar year with data
    (falls back to the current calendar year when empty).

    Returns company → SPV → plaza with year traffic + revenue totals.
    """
    today = date.today()
    # Prefer the latest year that has traffic; else current calendar year.
    year_rows = _fetch_all(
        f"""
        SELECT MAX(EXTRACT(YEAR FROM date)::int) AS year
        FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
        """,
        (),
    )
    year = int(year_rows[0]["year"]) if year_rows and year_rows[0].get("year") else today.year
    year_start = date(year, 1, 1)
    year_end = min(today, date(year, 12, 31)) if year == today.year else date(year, 12, 31)

    # Load hierarchy once.
    company_ids = [c["company_identifier"] for c in companies]
    company_name = {c["company_identifier"]: c.get("company_name") for c in companies}

    spv_rows = (
        Spv.query.filter(Spv.company_identifier.in_(company_ids))
        .order_by(Spv.spv_name.asc())
        .all()
        if company_ids
        else []
    )
    plaza_rows = (
        Plaza.query.filter(
            Plaza.spv_identifier.in_([s.spv_identifier for s in spv_rows] or ["__none__"])
        )
        .order_by(Plaza.plaza_name.asc())
        .all()
        if spv_rows
        else []
    )

    all_plaza_ids = [p.plaza_identifier for p in plaza_rows]
    traffic_map, revenue_map = _metrics_by_plaza(all_plaza_ids, year_start, year_end)

    plazas_by_spv: dict[str, list] = {}
    for plaza in plaza_rows:
        plazas_by_spv.setdefault(plaza.spv_identifier, []).append(plaza)

    spvs_by_company: dict[str, list] = {}
    for spv in spv_rows:
        spvs_by_company.setdefault(spv.company_identifier, []).append(spv)

    tree = []
    for company_id in company_ids:
        spv_payload = []
        company_traffic = 0
        company_revenue = 0.0
        plaza_count = 0
        for spv in spvs_by_company.get(company_id, []):
            plaza_payload = []
            spv_traffic = 0
            spv_revenue = 0.0
            for plaza in plazas_by_spv.get(spv.spv_identifier, []):
                t = int(traffic_map.get(plaza.plaza_identifier, 0))
                r = float(revenue_map.get(plaza.plaza_identifier, 0.0))
                plaza_payload.append(
                    {
                        "plaza_identifier": plaza.plaza_identifier,
                        "plaza_name": plaza.plaza_name,
                        "plaza_code": plaza.plaza_code,
                        "traffic": t,
                        "revenue": round(r, 2),
                    }
                )
                spv_traffic += t
                spv_revenue += r
                plaza_count += 1
            spv_payload.append(
                {
                    "spv_identifier": spv.spv_identifier,
                    "spv_name": spv.spv_name,
                    "traffic": spv_traffic,
                    "revenue": round(spv_revenue, 2),
                    "plaza_count": len(plaza_payload),
                    "plazas": plaza_payload,
                }
            )
            company_traffic += spv_traffic
            company_revenue += spv_revenue

        tree.append(
            {
                "company_identifier": company_id,
                "company_name": company_name.get(company_id) or company_id,
                "traffic": company_traffic,
                "revenue": round(company_revenue, 2),
                "spv_count": len(spv_payload),
                "plaza_count": plaza_count,
                "spvs": spv_payload,
            }
        )

    return {
        "year": year,
        "start_date": year_start.isoformat(),
        "end_date": year_end.isoformat(),
        "label": f"All figures are for Year {year}",
        "companies": tree,
    }


def build_portfolio_volume(companies: list[dict], *, years: int = 5) -> dict:
    """Monthly traffic per company across all its plazas, capped at `years`."""
    today = date.today()
    start = date(today.year - years + 1, 1, 1)
    payload = []

    for company in companies:
        company_id = company["company_identifier"]
        plaza_ids = _plaza_ids_for_company(company_id)
        series: list[dict] = []
        if plaza_ids:
            placeholders = ",".join(["%s"] * len(plaza_ids))
            rows = _fetch_all(
                f"""
                SELECT date_trunc('month', date)::date AS month_start,
                       COALESCE(SUM(txn_count), 0)::bigint AS traffic
                FROM {MOP_DISTRIBUTION_PER_CLASS_TABLE}
                WHERE plaza_identifier IN ({placeholders})
                  AND date >= %s AND date <= %s
                GROUP BY 1
                ORDER BY 1 ASC
                """,
                (*plaza_ids, start, today),
            )
            for r in rows:
                month_start = _as_date(r["month_start"])
                if month_start is None:
                    continue
                series.append(
                    {
                        "period": month_start.isoformat(),
                        "label": month_start.strftime("%b %Y"),
                        "traffic": int(r["traffic"]),
                    }
                )
        payload.append(
            {
                "company_identifier": company_id,
                "plaza_count": len(plaza_ids),
                "series": series,
            }
        )

    return {"start_date": start.isoformat(), "end_date": today.isoformat(), "companies": payload}
