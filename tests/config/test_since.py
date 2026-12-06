from datetime import UTC, date, datetime

import pytest

from immich_icloud_sync.config.since import Age, parse_since, start_of

TODAY = date(2026, 12, 5)


@pytest.mark.parametrize(
    ("text", "start"),
    [
        ("1 day", date(2026, 12, 4)),
        ("90 days", date(2026, 9, 6)),
        ("2 weeks", date(2026, 11, 21)),
        ("1 month", date(2026, 11, 5)),
        ("6 months", date(2026, 6, 5)),
        ("1 year", date(2025, 12, 5)),
        ("10 years", date(2016, 12, 5)),
    ],
)
def test_an_age_counts_back_from_today(text: str, start: date) -> None:
    age = parse_since(text)

    assert isinstance(age, Age)
    assert age.start(TODAY) == start
    assert str(age) == text


@pytest.mark.parametrize(
    ("text", "today", "start"),
    [
        ("1 month", date(2026, 3, 31), date(2026, 2, 28)),
        ("1 month", date(2028, 3, 31), date(2028, 2, 29)),
        ("13 months", date(2027, 1, 31), date(2025, 12, 31)),
        ("1 year", date(2028, 2, 29), date(2027, 2, 28)),
    ],
)
def test_a_month_back_from_a_day_it_lacks_is_its_last_day(
    text: str, today: date, start: date
) -> None:
    age = parse_since(text)

    assert isinstance(age, Age)
    assert age.start(today) == start


def test_a_date_is_kept_as_it_is() -> None:
    assert parse_since(date(2026, 1, 1)) == date(2026, 1, 1)
    assert parse_since("2026-01-01") == date(2026, 1, 1)


def test_the_start_is_the_date_or_the_age_counted_back() -> None:
    assert start_of(date(2026, 1, 1), TODAY) == date(2026, 1, 1)
    assert start_of(Age(2, "week"), TODAY) == date(2026, 11, 21)


@pytest.mark.parametrize(
    "value",
    [
        "1y",
        "1 years ago",
        "0 days",
        "one year",
        "2026-1-1",
        "2026-02-30",
        "",
        3,
        datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
    ],
)
def test_anything_else_is_refused(value: object) -> None:
    with pytest.raises(ValueError, match=r'a date such as 2026-01-01, or an age such as "1 year"'):
        parse_since(value)
