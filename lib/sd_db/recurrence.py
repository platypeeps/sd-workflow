"""Recurrence rules: a stdlib subset of RFC 5545 RRULE.

The subset is `FREQ` (`DAILY`, `WEEKLY`, `MONTHLY`, `YEARLY`), `INTERVAL`,
`BYMONTH` and `BYMONTHDAY` (operator decision, sd:1099 note 3728), and
`BYDAY` with plain weekdays on `WEEKLY`, the shape the vault's tasks use
(sd:3453), or with an ordinal on `MONTHLY` and `YEARLY`, such as `2TH` for
the second Thursday or `-1FR` for the last Friday of the month (sd:13489).
A `YEARLY` ordinal counts within each `BYMONTH`, which it needs. There is
no `python-dateutil`: `sd_db` stays dependency-free. Every other part, and
every sub-day frequency, is refused with `RecurrenceError` naming it. A part
the engine ignored would produce dates the operator did not ask for.

Two rules follow RFC 5545 rather than intuition, on purpose, so a stored rule
means here what it means in TaskNotes:

- **Month end skips.** `BYMONTHDAY=31` produces nothing in a month without a
  31st, nor `BYDAY=5TH` in a month without a fifth Thursday. `BYMONTHDAY=-1` is the standard's spelling of the last day.
- **The start is `DTSTART`.** `INTERVAL` counts periods from it, and a
  `MONTHLY` or `YEARLY` rule without `BYMONTHDAY` takes its day from it; a
  `YEARLY` rule without `BYMONTH` takes its month from it, unless
  `BYMONTHDAY` is given, which expands over every month.
- **Weeks start on Monday**, RFC 5545's default `WKST`. A `WEEKLY` rule
  counts `INTERVAL` in weeks from the one that holds the start, and takes each
  `BYDAY` weekday in it; without `BYDAY` the weekday is the start's.

`docs/work/2026-09-19-tasks-that-recur/design.md` is the plan.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date

from .errors import SdDbError

FREQUENCIES = ("DAILY", "WEEKLY", "MONTHLY", "YEARLY")
PARTS = ("FREQ", "INTERVAL", "BYMONTH", "BYMONTHDAY", "BYDAY")
#: RFC 5545's weekday codes, in `date.weekday()` order.
WEEKDAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
ANCHORS = ("schedule", "completion")

#: How far `next_after` searches before it calls a rule empty. A rule with no
#: occurrence in a century, such as February 30th, has none at all.
HORIZON_YEARS = 100

#: The largest `item.recurrence_lead`, in days (pack sd:5648). Ten years: a
#: longer lead would open each occurrence the day it is created, as this one
#: already does for any shorter rule, and the bound keeps `due - lead` a date
#: SQLite and `datetime.date` both compute. `workflow` refuses a larger one
#: and `reads` treats one it meets as open.
MAX_LEAD_DAYS = 3660

_NUMBER = re.compile(r"^[+-]?[0-9]{1,9}$")
#: One `BYDAY` entry: an optional ordinal of one digit, then a weekday code.
_BYDAY = re.compile(r"([+-]?)([1-5]?)(MO|TU|WE|TH|FR|SA|SU)", re.ASCII)


class RecurrenceError(SdDbError, ValueError):
    """A recurrence rule outside the subset, malformed, or without a next date."""


@dataclass(frozen=True)
class Rule:
    freq: str
    interval: int = 1
    bymonth: tuple[int, ...] = ()
    bymonthday: tuple[int, ...] = ()
    #: `(ordinal, weekday)` pairs; ordinal 0 is a plain weekday (`WEEKLY`).
    byday: tuple[tuple[int, int], ...] = ()

    def text(self) -> str:
        """The canonical spelling: parts in `PARTS` order, `INTERVAL=1` dropped."""
        parts = [f"FREQ={self.freq}"]
        if self.interval != 1:
            parts.append(f"INTERVAL={self.interval}")
        if self.bymonth:
            parts.append("BYMONTH=" + ",".join(map(str, self.bymonth)))
        if self.bymonthday:
            parts.append("BYMONTHDAY=" + ",".join(map(str, self.bymonthday)))
        if self.byday:
            parts.append("BYDAY=" + ",".join(
                (str(n) if n else "") + WEEKDAYS[day] for n, day in self.byday))
        return ";".join(parts)


def _numbers(name: str, value: str, valid) -> tuple[int, ...]:
    found = set()
    for piece in value.split(","):
        piece = piece.strip()
        if not _NUMBER.match(piece) or not valid(int(piece)):
            raise RecurrenceError(f"{name}={value} is not valid; {name} takes {_RANGES[name]}")
        found.add(int(piece))
    return tuple(sorted(found))


_RANGES = {
    "INTERVAL": "one positive integer",
    "BYMONTH": "a comma-separated list of 1 to 12",
    "BYMONTHDAY": "a comma-separated list of 1 to 31 or -31 to -1",
    "BYDAY": (f"a comma-separated list of {', '.join(WEEKDAYS)}; on FREQ=WEEKLY without an "
              "ordinal, on FREQ=MONTHLY or YEARLY with one, 1 to 5 or -1 to -5, such as 2TH"),
}


def parse(text: object) -> Rule:
    """Validate one rule and return it; `Rule.text()` is what the store keeps."""
    if not isinstance(text, str) or not text.strip() or "\x00" in text:
        raise RecurrenceError("recurrence must be an RRULE string such as FREQ=WEEKLY")
    body = text.strip()
    if body.upper().startswith("RRULE:"):
        body = body[len("RRULE:"):]
    seen: dict[str, str] = {}
    for piece in body.split(";"):
        if not piece.strip():
            raise RecurrenceError(f"recurrence {text!r} has an empty part")
        name, sep, value = piece.partition("=")
        name, value = name.strip().upper(), value.strip().upper()
        if not sep or not name:
            raise RecurrenceError(f"recurrence part {piece!r} is not NAME=VALUE")
        if name not in PARTS:
            raise RecurrenceError(
                f"recurrence part {name} is not supported; the parts are "
                f"{', '.join(PARTS)}")
        if name in seen:
            raise RecurrenceError(f"recurrence part {name} is given twice")
        if not value:
            raise RecurrenceError(f"recurrence part {name} has no value")
        seen[name] = value
    if "FREQ" not in seen:
        raise RecurrenceError("recurrence needs FREQ")
    freq = seen["FREQ"]
    if freq not in FREQUENCIES:
        raise RecurrenceError(f"FREQ={freq} is not supported; FREQ is one of {', '.join(FREQUENCIES)}")
    interval = 1
    if "INTERVAL" in seen:
        value = seen["INTERVAL"]
        if not re.fullmatch(r"[0-9]{1,9}", value) or int(value) < 1:
            raise RecurrenceError(f"INTERVAL={value} is not valid; INTERVAL takes {_RANGES['INTERVAL']}")
        interval = int(value)
    bymonth = _numbers("BYMONTH", seen["BYMONTH"], lambda n: 1 <= n <= 12) if "BYMONTH" in seen else ()
    bymonthday = (_numbers("BYMONTHDAY", seen["BYMONTHDAY"], lambda n: 1 <= abs(n) <= 31)
                  if "BYMONTHDAY" in seen else ())
    if bymonthday and freq == "WEEKLY":
        raise RecurrenceError("BYMONTHDAY cannot be used with FREQ=WEEKLY; RFC 5545 forbids it")
    byday: tuple[tuple[int, int], ...] = ()
    if "BYDAY" in seen:
        if freq == "DAILY":
            raise RecurrenceError("BYDAY is supported with FREQ=WEEKLY, MONTHLY or YEARLY, not FREQ=DAILY")
        found = set()
        for piece in seen["BYDAY"].split(","):
            match = _BYDAY.fullmatch(piece.strip())
            # WEEKLY takes plain weekdays, MONTHLY and YEARLY ordinals only:
            # a plain weekday there is every one in the month, which
            # FREQ=WEEKLY already spells (sd:13489).
            if not match or bool(match.group(2)) != (freq != "WEEKLY"):
                raise RecurrenceError(
                    f"BYDAY={seen['BYDAY']} is not valid with FREQ={freq}; BYDAY takes {_RANGES['BYDAY']}")
            sign, n, day = match.groups()
            ordinal = -int(n) if sign == "-" else int(n or 0)
            found.add((ordinal, WEEKDAYS.index(day)))
        byday = tuple(sorted(found, key=lambda pair: (pair[1], pair[0])))
        if freq != "WEEKLY" and bymonthday:
            raise RecurrenceError("BYDAY with an ordinal cannot be combined with BYMONTHDAY")
        if freq == "YEARLY" and not bymonth:
            raise RecurrenceError("BYDAY with FREQ=YEARLY needs BYMONTH, the month its ordinal counts in")
    return Rule(freq, interval, bymonth, bymonthday, byday)


def _days(year: int, month: int, wanted: tuple[int, ...]) -> list[int]:
    """The days of `wanted` that exist in this month, ascending. Month end skips."""
    last = calendar.monthrange(year, month)[1]
    days = set()
    for day in wanted:
        actual = day if day > 0 else last + 1 + day
        if 1 <= actual <= last:
            days.add(actual)
    return sorted(days)


def _month_days(rule: Rule, start: date, year: int, month: int) -> list[int]:
    """This month's days of a `MONTHLY` or `YEARLY` rule, ascending."""
    if not rule.byday:
        return _days(year, month, rule.bymonthday or (start.day,))
    first, last = calendar.monthrange(year, month)
    days = set()
    for ordinal, weekday in rule.byday:
        matching = list(range(1 + (weekday - first) % 7, last + 1, 7))
        if ordinal <= len(matching) and -ordinal <= len(matching):
            days.add(matching[ordinal - 1 if ordinal > 0 else ordinal])
    return sorted(days)


def next_after(rule: Rule, start: date, after: date | None = None) -> date:
    """The first occurrence of the series that starts at `start`, strictly after
    `after` and after `start`.

    `start` is the series' `DTSTART`: `INTERVAL` counts periods from it, and
    the implied day and month come from it. `after` only moves the threshold,
    never the phase, so a threshold far from `start` still lands on the
    series. Starting each search from the date the previous one produced
    lands a chain of occurrences on the dates of one RFC 5545 series.
    """
    threshold = start if after is None or after < start else after
    limit = min(threshold.year + HORIZON_YEARS, date.max.year - 1)
    if rule.freq == "WEEKLY":
        # Weeks start on Monday; jump to the week that holds the threshold.
        step = 7 * rule.interval
        monday = start.toordinal() - start.weekday()
        k = (threshold.toordinal() - monday) // step
        while True:
            week = monday + k * step
            if week > date(limit, 12, 31).toordinal():
                break
            for day in [day for _, day in rule.byday] or [start.weekday()]:
                candidate = date.fromordinal(week + day)
                if candidate > threshold and (not rule.bymonth or candidate.month in rule.bymonth):
                    return candidate
            k += 1
    elif rule.freq == "DAILY":
        # Jump straight to the first step past the threshold; the filter below
        # walks on from there.
        k = (threshold.toordinal() - start.toordinal()) // rule.interval + 1
        while True:
            ordinal = start.toordinal() + k * rule.interval
            if ordinal > date(limit, 12, 31).toordinal():
                break
            candidate = date.fromordinal(ordinal)
            if ((not rule.bymonth or candidate.month in rule.bymonth)
                    and (not rule.bymonthday
                         or candidate.day in _days(candidate.year, candidate.month, rule.bymonthday))):
                return candidate
            k += 1
    elif rule.freq == "MONTHLY":
        base = start.year * 12 + start.month - 1
        k = (threshold.year * 12 + threshold.month - 1 - base) // rule.interval
        while True:
            year, index = divmod(base + k * rule.interval, 12)
            if year > limit:
                break
            month = index + 1
            if not rule.bymonth or month in rule.bymonth:
                for day in _month_days(rule, start, year, month):
                    candidate = date(year, month, day)
                    if candidate > threshold:
                        return candidate
            k += 1
    else:  # YEARLY
        if rule.bymonth:
            months: tuple[int, ...] = rule.bymonth
        elif rule.bymonthday:
            months = tuple(range(1, 13))
        else:
            months = (start.month,)
        k = (threshold.year - start.year) // rule.interval
        while True:
            year = start.year + k * rule.interval
            if year > limit:
                break
            for month in months:
                for day in _month_days(rule, start, year, month):
                    candidate = date(year, month, day)
                    if candidate > threshold:
                        return candidate
            k += 1
    raise RecurrenceError(
        f"recurrence {rule.text()} has no occurrence after {threshold.isoformat()} "
        f"within {HORIZON_YEARS} years")


#: One full leap cycle. A completion date's effect on a rule is its month,
#: its day and its place in the leap cycle, and these four years hold every
#: combination of the three.
LEAP_CYCLE = (date(2028, 1, 1), date(2031, 12, 31))


def first_barren_start(rule: Rule) -> date | None:
    """The first start date in `LEAP_CYCLE` from which `rule` never occurs.

    A completion-anchored rule restarts at the completion date and takes
    every part it omits from it: the day, the month, and the phase that
    `INTERVAL` counts from. So the rule is sound for that anchor only when
    every possible start finds an occurrence. `None` means it does; the
    sweep stops at the first start that does not.
    """
    first, last = (d.toordinal() for d in LEAP_CYCLE)
    for ordinal in range(first, last + 1):
        start = date.fromordinal(ordinal)
        try:
            next_after(rule, start)
        except RecurrenceError:
            return start
    return None
