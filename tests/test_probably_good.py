from __future__ import annotations

from datetime import datetime, timezone

from src.sources.base import deadline_has_passed


NOW = datetime(2026, 7, 28, 12, tzinfo=timezone.utc)


def test_closed_listing_is_rejected():
    assert deadline_has_passed("2026-07-28T07:00:00+00:00", now=NOW)


def test_future_or_missing_close_is_kept():
    assert not deadline_has_passed("2026-08-09T07:00:00+00:00", now=NOW)
    assert not deadline_has_passed("", now=NOW)
