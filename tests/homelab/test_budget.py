import threading
from datetime import datetime, timedelta, timezone

import pytest

from homelab.budget import BudgetExceeded, BudgetGate

pytestmark = pytest.mark.usefixtures('db')  # every test runs against a migrated schema


def _spend(gate, clock, n):
    """Reserve n TCG calls, advancing the fake clock whenever the per-minute throttle is full."""
    for _ in range(n):
        if gate.usage().last_minute >= 20:
            clock.advance(timedelta(seconds=61))
        gate.reserve(endpoint='list_cards')


def test_ninety_calls_then_daily_block_with_retry_at(connect, clock):
    gate = BudgetGate(connect, clock)
    first = clock.now()
    _spend(gate, clock, 90)
    with pytest.raises(BudgetExceeded) as info:
        gate.reserve(endpoint='list_cards')
    assert info.value.reason == 'daily'
    assert info.value.retry_at == first + timedelta(hours=24)


def test_window_reopens_after_24h(connect, clock):
    gate = BudgetGate(connect, clock)
    _spend(gate, clock, 90)
    clock.advance(timedelta(hours=24, seconds=1))
    assert gate.reserve(endpoint='list_cards') > 0


def test_twenty_per_minute_then_rate_block(connect, clock):
    gate = BudgetGate(connect, clock)
    start = clock.now()
    for _ in range(20):
        gate.reserve(endpoint='list_cards')
    with pytest.raises(BudgetExceeded) as info:
        gate.reserve(endpoint='list_cards')
    assert info.value.reason == 'rate'
    assert info.value.retry_at == start + timedelta(seconds=60)
    clock.advance(timedelta(seconds=61))
    assert gate.reserve(endpoint='list_cards') > 0


def test_complete_does_not_lower_count(connect, clock):
    gate = BudgetGate(connect, clock)
    call_id = gate.reserve(endpoint='list_cards')
    gate.complete(call_id, 500, False)
    assert gate.usage().last_24h == 1


def test_reserved_but_never_completed_still_counts(connect, clock):
    gate = BudgetGate(connect, clock)
    gate.reserve(endpoint='list_cards')  # simulate a crash before complete()
    assert gate.usage().last_24h == 1


def test_warn_flips_at_seventy(connect, clock):
    gate = BudgetGate(connect, clock)
    _spend(gate, clock, 69)
    assert gate.usage().warn is False
    _spend(gate, clock, 1)
    assert gate.usage().warn is True


def test_youtube_rows_are_not_counted(connect, clock):
    gate = BudgetGate(connect, clock)
    conn = connect()
    for _ in range(90):
        conn.execute(
            "insert into api_calls (ts, provider, endpoint) values (%s, 'youtube', 'upload')",
            (clock.now(),))
    conn.commit()
    assert gate.usage().last_24h == 0
    assert gate.reserve(endpoint='list_cards') > 0


def test_usage_today_and_month_use_brussels_boundaries(connect, clock):
    # 2026-11-22T12:00Z is 13:00 in Brussels. Brussels midnight is 2026-11-22T23:00Z.
    gate = BudgetGate(connect, clock)
    gate.reserve(endpoint='list_cards')
    clock.advance(timedelta(hours=11, minutes=30))  # 2026-11-22T23:30Z, new Brussels day
    usage = gate.usage()
    assert usage.last_24h == 1
    assert usage.today == 0
    assert usage.month == 1


def test_concurrent_reservations_never_exceed_daily_limit(connect, clock):
    # Per-minute throttle is raised here so that only the daily cap is under test.
    gate = BudgetGate(connect, clock, per_minute_limit=1000)
    threads_count, attempts = 16, 20  # 240 attempts against a cap of 90
    barrier = threading.Barrier(threads_count)
    successes, failures, errors = [], [], []

    def worker():
        try:
            barrier.wait()
            for _ in range(attempts):
                try:
                    gate.reserve(endpoint='list_cards')
                    successes.append(1)
                except BudgetExceeded as exc:
                    failures.append(exc.reason)
        except Exception as exc:  # surface any unexpected error in the main thread
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(threads_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(successes) == 90
    assert len(failures) == threads_count * attempts - 90
    assert set(failures) == {'daily'}
    assert gate.usage().last_24h == 90
