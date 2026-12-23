"""The potato schedule: videos start only between From and Until when "Only at set times" is on."""
from datetime import datetime

import pytest

import settings


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 22, hour, minute)


@pytest.mark.parametrize("start, end, open_at, closed_at", [
    ("23:00", "07:00", [(23, 0), (2, 30), (6, 59)], [(7, 0), (12, 0), (22, 59)]),   # over midnight
    ("01:30", "05:00", [(1, 30), (4, 59)], [(1, 29), (5, 0), (23, 0)]),
    ("09:00", "09:00", [(0, 0), (9, 0), (18, 0)], []),                             # the whole day
])
def test_window(potato, monkeypatch, start, end, open_at, closed_at):
    monkeypatch.setenv("POTATO_SHRINK_SCHEDULE", "1")
    monkeypatch.setenv("POTATO_SHRINK_FROM", start)
    monkeypatch.setenv("POTATO_SHRINK_UNTIL", end)
    assert all(settings.shrink_window_open(at(*t)) for t in open_at)
    assert not any(settings.shrink_window_open(at(*t)) for t in closed_at)


def test_always_open_when_the_schedule_is_off(potato, monkeypatch):
    monkeypatch.setenv("POTATO_SHRINK_FROM", "23:00")
    monkeypatch.setenv("POTATO_SHRINK_UNTIL", "07:00")
    assert settings.shrink_window_open(at(12))


@pytest.mark.parametrize("raw, value", [("7:05", "07:05"), ("23:00", "23:00"), (" 0:00 ", "00:00")])
def test_times_are_tidied(raw, value):
    assert settings.parse(settings.BY_KEY["shrink_from"], raw) == value


@pytest.mark.parametrize("raw", ["24:00", "12:60", "7", "7:5", "noon", ""])
def test_bad_times_are_refused(raw):
    with pytest.raises(ValueError, match="use a time like 23:00"):
        settings.parse(settings.BY_KEY["shrink_from"], raw)
