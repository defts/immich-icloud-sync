from datetime import UTC, datetime, timedelta

import pytest

from immich_icloud_sync.daemon.schedule import (
    Weekly,
    format_interval,
    parse_interval,
    parse_weekly,
)

MONDAY_NOON = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "interval"),
    [
        ("30s", timedelta(seconds=30)),
        ("15m", timedelta(minutes=15)),
        ("2h", timedelta(hours=2)),
        ("1d", timedelta(days=1)),
    ],
)
def test_an_interval_is_a_number_and_a_unit(text: str, interval: timedelta) -> None:
    assert parse_interval(text) == interval
    assert format_interval(interval) == text


def test_an_interval_is_written_in_its_largest_unit() -> None:
    assert format_interval(timedelta(minutes=120)) == "2h"
    assert format_interval(timedelta(seconds=90)) == "90s"


@pytest.mark.parametrize("text", ["15", "m", "0m", "1w", "-5m", "1.5h", ""])
def test_an_unclear_interval_is_refused(text: str) -> None:
    with pytest.raises(
        ValueError, match=r'a number and a unit, such as "30s", "15m", "2h" or "1d"'
    ):
        parse_interval(text)


def test_a_weekly_time_is_a_day_and_an_hour() -> None:
    assert parse_weekly("Sun 03:30") == Weekly(6, 3, 30)
    assert parse_weekly("mon 23:05") == Weekly(0, 23, 5)


@pytest.mark.parametrize("text", ["Sunday 03:30", "Sun 3:30", "Sun 24:00", "Sun", "03:30", ""])
def test_an_unclear_weekly_time_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match=r'a day and a time, such as "Sun 03:30", or "off"'):
        parse_weekly(text)


def test_the_next_weekly_time_is_later_this_week_or_next_week() -> None:
    assert Weekly(6, 3, 30).next_after(MONDAY_NOON) == datetime(2026, 12, 13, 3, 30, tzinfo=UTC)
    assert Weekly(0, 12, 0).next_after(MONDAY_NOON) == datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    assert Weekly(0, 13, 0).next_after(MONDAY_NOON) == datetime(2026, 12, 7, 13, 0, tzinfo=UTC)


def test_the_next_weekly_time_keeps_the_local_zone() -> None:
    paris = MONDAY_NOON.astimezone().tzinfo
    local_noon = datetime(2026, 12, 7, 12, 0, tzinfo=paris)

    assert Weekly(6, 3, 30).next_after(local_noon).tzinfo == paris
