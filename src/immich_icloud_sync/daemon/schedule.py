"""When passes run: every interval, and a full read once a week."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

INTERVAL = re.compile(r"(?P<count>[1-9][0-9]*)(?P<unit>[smhd])")
WEEKLY = re.compile(r"(?P<day>[a-z]{3}) (?P<hour>[01][0-9]|2[0-3]):(?P<minute>[0-5][0-9])")
UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@dataclass(frozen=True)
class Weekly:
    """A day of the week (0 for Monday) and a time of day."""

    day: int
    hour: int
    minute: int

    def next_after(self, moment: datetime) -> datetime:
        """The first time after `moment` that falls on this day and time, in its zone."""
        candidate = moment.replace(hour=self.hour, minute=self.minute, second=0, microsecond=0)
        candidate += timedelta(days=(self.day - moment.weekday()) % 7)
        return candidate if candidate > moment else candidate + timedelta(weeks=1)

    def __str__(self) -> str:
        return f"{DAYS[self.day].title()} {self.hour:02d}:{self.minute:02d}"


def format_interval(interval: timedelta) -> str:
    """The interval as it is written: 15m, 2h, 1d."""
    seconds = int(interval.total_seconds())
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def parse_interval(text: str) -> timedelta:
    found = INTERVAL.fullmatch(text)
    if found is None:
        raise ValueError('write a number and a unit, such as "30s", "15m", "2h" or "1d"')
    return timedelta(**{UNITS[found["unit"]]: int(found["count"])})


def parse_weekly(text: str) -> Weekly:
    found = WEEKLY.fullmatch(text.lower())
    if found is None or found["day"] not in DAYS:
        raise ValueError('write a day and a time, such as "Sun 03:30", or "off"')
    return Weekly(DAYS.index(found["day"]), int(found["hour"]), int(found["minute"]))
