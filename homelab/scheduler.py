"""Slot scheduler: decides which runs to create when a publishing slot comes due.

Slots are wall-clock times in Europe/Brussels, so DST changes are handled by
converting each local slot to an instant instead of counting hours.
"""
from datetime import datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from homelab import runs, selector
from homelab.catalog import last_complete_sync
from homelab.pipeline import PipelineDeps
from homelab.youtube_service import (STATS_BATCH, STATS_UNITS, YOUTUBE_DAILY_UNITS,
                                     refresh_stats, youtube_units_today)

TZ = 'Europe/Brussels'
DEFAULT_SLOTS = [time(11), time(14), time(17), time(20), time(22)]
MAX_ATTEMPTS = 3
CATALOG_MAX_AGE = timedelta(days=30)
STATS_HOUR = 6  # local hour after which the daily stats refresh may run
UTC = timezone.utc


def due_slot(now: datetime, last_checked: datetime, slots: list, tz: str = TZ) -> Optional[datetime]:
    """Latest slot instant in (last_checked, now]. Older missed slots are ignored."""
    zone = ZoneInfo(tz)
    first_day = last_checked.astimezone(zone).date()
    last_day = now.astimezone(zone).date()
    due = []
    day = first_day
    while day <= last_day:
        for slot in slots:
            instant = datetime.combine(day, slot, tzinfo=zone).astimezone(UTC)
            if last_checked < instant <= now:
                due.append(instant)
        day += timedelta(days=1)
    return max(due) if due else None


def get_slots(conn) -> list:
    row = conn.execute("select value from settings where key = 'slots'").fetchone()
    if row is None:
        return list(DEFAULT_SLOTS)
    return [time.fromisoformat(value) for value in row['value']]


def set_slots(conn, slots: list) -> None:
    with conn.transaction():
        conn.execute(
            "insert into settings (key, value) values ('slots', %s) "
            "on conflict (key) do update set value = excluded.value",
            (Jsonb([s.strftime('%H:%M') for s in slots]),))


def on_tick(deps: PipelineDeps, last_checked: datetime, now: Optional[datetime] = None) -> datetime:
    """Create the runs a due slot calls for. Returns the new last-checked instant."""
    conn = deps.conn
    now = now or deps.clock.now()
    if not deps.settings.dry_run:
        _maybe_enqueue_catalog_sync(deps)
        _maybe_refresh_stats(deps, now)
    if due_slot(now, last_checked, get_slots(conn)) is None:
        return now

    if runs.active_run(conn) is not None:
        skipped = runs.create_run(conn, kind='set', subject_id=None, trigger='schedule',
                                  dry_run=deps.settings.dry_run, status='skipped')
        runs.log(conn, skipped, 'info', 'slot skipped: run in progress')
        return now

    failed = _latest_failed_set_run(conn)
    if failed is not None and failed['entry_id'] is not None:
        if failed['attempt'] < MAX_ATTEMPTS:
            runs.create_run(conn, kind='set', subject_id=None, trigger='schedule',
                            dry_run=failed['dry_run'], queue_entry_id=failed['entry_id'],
                            parent_run_id=failed['id'], attempt=failed['attempt'] + 1)
            return now
        selector.release(conn, failed['entry_id'], to_top=True)

    runs.create_run(conn, kind='set', subject_id=None, trigger='schedule',
                    dry_run=deps.settings.dry_run)
    return now


def _latest_failed_set_run(conn) -> Optional[dict]:
    """The most recent set run, if it failed while its queue entry is still held."""
    row = conn.execute(
        "select id, attempt, dry_run, status, context from runs where kind = 'set' "
        "order by id desc limit 1").fetchone()
    if row is None or row['status'] != 'failed':
        return None
    entry_id = (row['context'] or {}).get('queue_entry_id')
    if entry_id is None:
        return None
    state = conn.execute("select state from queue_entries where id = %s", (entry_id,)).fetchone()
    if state is None or state['state'] != 'held':
        return None
    return {'id': row['id'], 'attempt': row['attempt'], 'dry_run': row['dry_run'],
            'entry_id': entry_id}


def _maybe_enqueue_catalog_sync(deps: PipelineDeps) -> None:
    conn = deps.conn
    pending = conn.execute(
        "select count(*) as n from runs where kind = 'catalog_sync' "
        "and status in ('queued', 'running', 'waiting_budget')").fetchone()['n']
    if pending:
        return
    last = last_complete_sync(conn)
    if last is not None and deps.clock.now() - last < CATALOG_MAX_AGE:
        return
    runs.create_run(conn, kind='catalog_sync', subject_id=None, trigger='schedule', dry_run=False)


def _maybe_refresh_stats(deps: PipelineDeps, now: datetime) -> None:
    """Once per Brussels day after STATS_HOUR. Skipped (not failed) when the planned quota
    would take the day past YOUTUBE_DAILY_UNITS; it is retried on the next tick."""
    conn = deps.conn
    local = now.astimezone(ZoneInfo(TZ))
    if local.hour < STATS_HOUR:
        return
    today = local.date().isoformat()
    last = conn.execute("select value from settings where key = 'stats_last_day'").fetchone()
    if last is not None and last['value'] == today:
        return
    confirmed = conn.execute(
        "select count(*) as n from videos where state = 'confirmed' and youtube_id is not null"
    ).fetchone()['n']
    planned = -(-confirmed // STATS_BATCH) * STATS_UNITS  # ceiling division, one unit per batch
    if youtube_units_today(conn, deps.clock) + planned > YOUTUBE_DAILY_UNITS:
        return  # over budget for today: try again on a later tick
    refresh_stats(conn, deps.uploader, deps.clock)
    with conn.transaction():
        conn.execute(
            "insert into settings (key, value) values ('stats_last_day', %s) "
            "on conflict (key) do update set value = excluded.value", (Jsonb(today),))
