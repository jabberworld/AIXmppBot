"""Five-field cron parsing."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from agent.scheduler.cron import parse_cron


def test_cron_matches_and_next_run() -> None:
    expr = parse_cron("*/15 9-17 * * 1-5")
    monday = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)  # Monday
    assert expr.next_after(monday) == datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
    assert expr.matches(datetime(2026, 1, 5, 9, 15, tzinfo=UTC))
    assert not expr.matches(datetime(2026, 1, 4, 9, 0, tzinfo=UTC))  # Sunday


def test_cron_day_of_month_or_day_of_week() -> None:
    expr = parse_cron("0 0 1 * 0")
    # 2026-02-01 is a Sunday AND the first of the month.
    assert expr.matches(datetime(2026, 2, 1, 0, 0, tzinfo=UTC))
    # 2026-03-01 is a Sunday but not the first of the month? It is the first.
    assert expr.matches(datetime(2026, 3, 1, 0, 0, tzinfo=UTC))
    # 2026-02-08 is a Sunday but not the first -> OR semantics matches.
    assert expr.matches(datetime(2026, 2, 8, 0, 0, tzinfo=UTC))
    # A non-Sunday that is not the first does not match.
    assert not expr.matches(datetime(2026, 2, 3, 0, 0, tzinfo=UTC))


@pytest.mark.parametrize("expression", ["* * * *", "* * * * * *", "60 * * * *", "*/0 * * * *"])
def test_invalid_cron_rejected(expression: str) -> None:
    with pytest.raises(ValueError):
        parse_cron(expression)
