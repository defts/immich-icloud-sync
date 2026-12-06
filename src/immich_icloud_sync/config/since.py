"""How far back photos are imported: from a date, or for an age such as "1 year"."""

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal, cast

AGE = re.compile(r"(?P<count>[1-9][0-9]{0,3}) (?P<unit>day|week|month|year)s?")
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
HELP = 'write a date such as 2026-01-01, or an age such as "1 year", "6 months" or "90 days"'

type Unit = Literal["day", "week", "month", "year"]

DAYS: dict[Unit, int] = {"day": 1, "week": 7}
MONTHS: dict[Unit, int] = {"month": 1, "year": 12}


@dataclass(frozen=True)
class Age:
    count: int
    unit: Unit

    def start(self, today: date) -> date:
        """The first day of the age, counted back from `today`."""
        if self.unit in DAYS:
            return today - timedelta(days=DAYS[self.unit] * self.count)
        return _months_back(today, MONTHS[self.unit] * self.count)

    def __str__(self) -> str:
        return f"{self.count} {self.unit}{'s' if self.count > 1 else ''}"


type Since = date | Age


def parse_since(value: object) -> Since:
    """A date (TOML date or "YYYY-MM-DD") or an age ("<n> days|weeks|months|years")."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str) and (found := AGE.fullmatch(value)):
        return Age(int(found["count"]), cast(Unit, found["unit"]))
    if isinstance(value, str) and DAY.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError(HELP)


def start_of(since: Since, today: date) -> date:
    """The first day whose photos are imported."""
    return since.start(today) if isinstance(since, Age) else since


def _months_back(day: date, months: int) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 - months, 12)
    last = calendar.monthrange(year, month + 1)[1]
    return date(year, month + 1, min(day.day, last))
