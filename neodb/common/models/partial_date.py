"""
Partial ISO date support

A "partial date" is a string of "YYYY", "YYYY-MM" or "YYYY-MM-DD" (zero
padded). It is the canonical representation for catalog release dates,
where sources may only know the year or the month of a release.
"""

import calendar
import re
from collections.abc import Iterable
from datetime import date, datetime

_RE_PARTIAL_DATE = re.compile(
    r"^(\d{4})(?:[-/.](\d{1,2})(?:[-/.](\d{1,2})(?:[T ].*)?)?)?$"
)
# an ISO date at the start of free text, e.g. "2024-05-01 (preview)"; a
# date in another form, such as "2024年5月3日", must not read as a whole year
_RE_DATE_PREFIX = re.compile(
    r"^\s*(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?(?=$|[\s(),;~])"
)


def parse_partial_date(
    value: str | int | date | datetime | None,
) -> str | None:
    """Parse a value into canonical partial date form, or None.

    Accepts date/datetime objects, int years, and strings shaped like
    "YYYY", "YYYY-MM", "YYYY-MM-DD" (also with "/" or "." separators, or
    a trailing time part). Out-of-range month/day parts are truncated to
    the valid prefix rather than rejected.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, int):
        return str(value) if 1000 <= value <= 2999 else None
    if not isinstance(value, str):
        return None
    m = _RE_PARTIAL_DATE.match(value.strip())
    if not m:
        return None
    year, month, day = m.group(1), m.group(2), m.group(3)
    if not month or not 1 <= int(month) <= 12:
        return year
    if not day:
        return f"{year}-{int(month):02d}"
    try:
        date(int(year), int(month), int(day))
    except ValueError:
        return f"{year}-{int(month):02d}"
    return f"{year}-{int(month):02d}-{int(day):02d}"


def parse_english_partial_date(value: str | None) -> str | None:
    """Parse ISO or English publication dates without filling missing parts."""
    if not value:
        return None
    value = re.sub(r"\b([0-9]{1,2})(?:st|nd|rd|th)\b", r"\1", value.strip())
    for fmt, precision in (
        ("%d %B %Y", 10),
        ("%B %d, %Y", 10),
        ("%B %d %Y", 10),
        ("%B %Y", 7),
        ("%Y-%m-%d", 10),
        ("%Y-%m", 7),
        ("%Y", 4),
    ):
        try:
            return datetime.strptime(value, fmt).date().isoformat()[:precision]
        except ValueError:
            continue
    return None


def partial_date_from_parts(year, month=None, day=None) -> str | None:
    """Build a date from source components, keeping the longest valid prefix."""

    def number(value, maximum):
        if isinstance(value, (str, int)) and re.fullmatch(r"[0-9]{1,4}", str(value)):
            n = int(value)
            if 1 <= n <= maximum:
                return n
        return None

    y = number(year, 2999)
    if y is None:
        return None
    result = f"{y:04d}"
    m = number(month, 12)
    if m is None:
        return result
    result += f"-{m:02d}"
    d = number(day, 31)
    if d is not None:
        try:
            return date(y, m, d).isoformat()
        except ValueError:
            pass
    return result


def year_of_partial_date(value: str | None) -> int | None:
    """Return the year of a partial date string, or None."""
    d = parse_partial_date(value)
    return int(d[:4]) if d else None


def partial_date_to_int(value: str | None) -> int:
    """Return YYYYMMDD as int, with missing month/day as 00.

    Matches the catalog search index "date" facet convention, so a bare
    year "2010" (20100000) still falls in the year:2010 filter range
    20100000..20109999. Returns 0 for unparseable input.
    """
    d = parse_partial_date(value)
    if not d:
        return 0
    parts = d.split("-")
    year = int(parts[0])
    month = int(parts[1]) if len(parts) > 1 else 0
    day = int(parts[2]) if len(parts) > 2 else 0
    return year * 10000 + month * 100 + day


def _sort_key(d: str) -> tuple[int, int, int]:
    # missing parts sort high so a specific date beats a bare year of the
    # same year, while an earlier year always wins
    parts = d.split("-")
    year = int(parts[0])
    month = int(parts[1]) if len(parts) > 1 else 13
    day = int(parts[2]) if len(parts) > 2 else 32
    return year, month, day


def earliest_partial_date(
    values: Iterable[str | int | date | datetime | None],
) -> str | None:
    """Return the earliest of the given dates in canonical partial form."""
    parsed = [d for d in (parse_partial_date(v) for v in values) if d]
    return min(parsed, key=_sort_key) if parsed else None


def partial_date_span(value: str | date | None) -> tuple[date, date] | None:
    """First and last day that a date of free text can mean, or None.

    Only an ISO date at the start counts: YYYY, YYYY-MM or YYYY-MM-DD, so
    "2024" spans the whole year. Anything else is unknown.
    """
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value, value
    if not isinstance(value, str):
        return None
    m = _RE_DATE_PREFIX.match(value)
    if not m:
        return None
    year = int(m.group(1))
    month = int(m.group(2)) if m.group(2) else None
    day = int(m.group(3)) if m.group(3) else None
    try:
        if month is None:
            return date(year, 1, 1), date(year, 12, 31)
        if day is None:
            last = calendar.monthrange(year, month)[1]
            return date(year, month, 1), date(year, month, last)
        d = date(year, month, day)
    except ValueError:
        return None
    return d, d


def date_range(
    opening: str | date | None, closing: str | date | None
) -> tuple[date | None, date | None]:
    """The first day an opening date can mean, and the last day of a closing one."""
    start = partial_date_span(opening)
    end = partial_date_span(closing)
    return (start[0] if start else None), (end[1] if end else None)


def full_date(value: str | date | None) -> date | None:
    """A date only if the value names one exact day."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    d = parse_partial_date(value)
    return date.fromisoformat(d) if d and len(d) == 10 else None
