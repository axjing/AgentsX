"""Zero-dependency 5-field cron expression parser and next-run calculator."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

_ALIASES: dict[str, str] = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}


def _parse_field(
    expr: str, min_val: int, max_val: int, *, is_dow: bool = False
) -> set[int]:
    """Parse a single cron field into a set of matching integer values."""
    values: set[int] = set()
    for part in expr.split(","):
        token = part.strip()
        if not token:
            raise ValueError(f"Empty token in cron field: {expr!r}")

        step = 1
        if "/" in token:
            base, _, step_str = token.partition("/")
            try:
                step = int(step_str)
            except ValueError as exc:
                raise ValueError(f"Invalid step {step_str!r} in {expr!r}") from exc
            if step <= 0:
                raise ValueError(f"Step must be positive in {expr!r}")
        else:
            base = token

        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            s_str, _, e_str = base.partition("-")
            try:
                start, end = int(s_str), int(e_str)
            except ValueError as exc:
                raise ValueError(f"Invalid range {base!r} in {expr!r}") from exc
            if start > end or start < min_val or end > max_val:
                raise ValueError(f"Range out of bounds {base!r} in {expr!r}")
        else:
            try:
                val = int(base)
            except ValueError as exc:
                raise ValueError(f"Invalid value {base!r} in {expr!r}") from exc
            if val < min_val or val > max_val:
                raise ValueError(f"Value out of bounds {val} in {expr!r}")
            start = val
            end = max_val if "/" in token else val

        for num in range(start, end + 1, step):
            if is_dow and num == 7:
                values.add(0)
            else:
                values.add(num)

    if not values:
        raise ValueError(f"Cron field produced empty match set: {expr!r}")
    return values


@dataclass(frozen=True)
class CronSchedule:
    """Parsed 5-field cron expression."""

    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]
    dom_wildcard: bool
    dow_wildcard: bool

    def matches(self, dt: datetime) -> bool:
        """Check whether *dt* matches this cron schedule."""
        if dt.minute not in self.minutes or dt.hour not in self.hours:
            return False
        if dt.month not in self.months:
            return False

        # Python weekday(): Monday=0..Sunday=6 -> Cron: Sunday=0, Monday=1..Saturday=6
        cron_dow = (dt.weekday() + 1) % 7
        dom_match = dt.day in self.days_of_month
        dow_match = cron_dow in self.days_of_week

        if not self.dom_wildcard and not self.dow_wildcard:
            return dom_match or dow_match
        return dom_match and dow_match


def parse_cron(expr: str) -> CronSchedule:
    """Parse a 5-field cron expression (or @hourly/@daily/@weekly/@monthly)."""
    cleaned = expr.strip()
    cleaned = _ALIASES.get(cleaned.lower(), cleaned)
    fields = cleaned.split()
    if len(fields) != 5:
        raise ValueError(
            f"Invalid cron expression {expr!r}: expected 5 fields, got {len(fields)}"
        )

    minutes = _parse_field(fields[0], 0, 59)
    hours = _parse_field(fields[1], 0, 23)
    days_of_month = _parse_field(fields[2], 1, 31)
    months = _parse_field(fields[3], 1, 12)
    days_of_week = _parse_field(fields[4], 0, 7, is_dow=True)

    return CronSchedule(
        minutes=frozenset(minutes),
        hours=frozenset(hours),
        days_of_month=frozenset(days_of_month),
        months=frozenset(months),
        days_of_week=frozenset(days_of_week),
        dom_wildcard=fields[2].strip() == "*",
        dow_wildcard=fields[4].strip() == "*",
    )


def next_run_after(expr: str, after: datetime | None = None) -> datetime:
    """Compute the next UTC trigger datetime strictly after *after*."""
    schedule = parse_cron(expr)
    base = after or datetime.now(timezone.utc)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    else:
        base = base.astimezone(timezone.utc)

    candidate = base.replace(second=0, microsecond=0) + timedelta(minutes=1)
    max_minutes = 366 * 24 * 60
    for _ in range(max_minutes):
        if schedule.matches(candidate):
            return candidate
        candidate += timedelta(minutes=1)
    raise ValueError(f"No matching run time within 366 days for {expr!r}")
