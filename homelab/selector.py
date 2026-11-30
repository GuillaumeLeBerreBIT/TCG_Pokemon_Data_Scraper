"""Rolling publish cycle and queue controls.

A cycle holds every currently eligible set once, in a weighted random order.
Sets published longest ago (or never) are favoured. When every entry of the open
cycle is published or skipped, the next call opens a new cycle.
"""
import random
from dataclasses import dataclass
from datetime import datetime, date
from typing import Optional
from zoneinfo import ZoneInfo

from homelab.eligibility import ineligible_reason

BRUSSELS = ZoneInfo('Europe/Brussels')
KIND = 'set'
NEVER_PUBLISHED_WEIGHT = 13
MAX_MONTHS_WEIGHT = 12


@dataclass(frozen=True)
class QueueEntry:
    id: int
    cycle_id: int
    subject_id: int
    position: int
    state: str


@dataclass(frozen=True)
class QueueRow:
    id: int
    position: int
    subject_id: int
    name: Optional[str]
    logo_url: Optional[str]
    released_at: Optional[date]
    state: str


def set_weight(months_since: Optional[int]) -> int:
    """Weight for the random order: 1 + months since last confirmed publish, capped at 12.
    Never published gets the maximum (13)."""
    if months_since is None:
        return NEVER_PUBLISHED_WEIGHT
    return 1 + min(max(months_since, 0), MAX_MONTHS_WEIGHT)


def _today(clock) -> date:
    return clock.now().astimezone(BRUSSELS).date()


def _open_cycle(conn):
    return conn.execute(
        "select id from cycles where closed_at is null order by id desc limit 1").fetchone()


def _eligible_subjects(conn, today: date) -> list:
    rows = conn.execute("select id, raw from expansions order by id").fetchall()
    return [r['id'] for r in rows if ineligible_reason(r['raw'], today) is None]


def _months_since_publish(conn, subject_id: int, now: datetime) -> Optional[int]:
    row = conn.execute(
        "select max(published_at) as at from videos "
        "where kind = %s and subject_id = %s and state = 'confirmed' and counts_toward_coverage",
        (KIND, subject_id)).fetchone()
    if row['at'] is None:
        return None
    last = row['at'].astimezone(BRUSSELS)
    current = now.astimezone(BRUSSELS)
    return (current.year - last.year) * 12 + (current.month - last.month)


def _weighted_order(conn, subjects: list, now: datetime, rng: random.Random) -> list:
    pool = [(s, set_weight(_months_since_publish(conn, s, now))) for s in subjects]
    order = []
    while pool:
        index = rng.choices(range(len(pool)), weights=[w for _, w in pool])[0]
        order.append(pool.pop(index)[0])
    return order


def ensure_cycle(conn, clock, rng: random.Random) -> Optional[int]:
    """Return the open cycle id, starting a new cycle when the open one is exhausted.
    Returns None when there are no eligible sets."""
    now = clock.now()
    with conn.transaction():
        cycle = _open_cycle(conn)
        if cycle is not None:
            live = conn.execute(
                "select count(*) as n from queue_entries "
                "where cycle_id = %s and state in ('queued', 'held')",
                (cycle['id'],)).fetchone()['n']
            if live:
                return cycle['id']
            conn.execute("update cycles set closed_at = %s where id = %s", (now, cycle['id']))
        eligible = _eligible_subjects(conn, _today(clock))
        if not eligible:
            return None
        ordered = _weighted_order(conn, eligible, now, rng)
        new_id = conn.execute(
            "insert into cycles (started_at) values (%s) returning id", (now,)).fetchone()['id']
        for position, subject_id in enumerate(ordered, start=1):
            conn.execute(
                "insert into queue_entries (cycle_id, kind, subject_id, position, state) "
                "values (%s, %s, %s, %s, 'queued')",
                (new_id, KIND, subject_id, position))
        return new_id


def _raw(conn, subject_id: int) -> Optional[dict]:
    row = conn.execute("select raw from expansions where id = %s", (subject_id,)).fetchone()
    return row['raw'] if row else None


def pick_next(conn, clock, rng: random.Random, *, cycle_id=None) -> Optional[QueueEntry]:
    """Hold and return the next queued set of the open cycle. Sets that became ineligible
    since the cycle started are skipped on the way."""
    if cycle_id is None:
        cycle_id = ensure_cycle(conn, clock, rng)
    if cycle_id is None:
        return None
    today = _today(clock)
    while True:
        with conn.transaction():
            row = conn.execute(
                "select id, cycle_id, subject_id, position, state from queue_entries "
                "where cycle_id = %s and state = 'queued' order by position, id limit 1 for update",
                (cycle_id,)).fetchone()
            if row is None:
                return None
            raw = _raw(conn, row['subject_id'])
            if raw is None or ineligible_reason(raw, today) is not None:
                conn.execute("update queue_entries set state = 'skipped' where id = %s",
                             (row['id'],))
                continue
            conn.execute("update queue_entries set state = 'held' where id = %s", (row['id'],))
            return QueueEntry(id=row['id'], cycle_id=row['cycle_id'],
                              subject_id=row['subject_id'], position=row['position'],
                              state='held')


def move_to_top(conn, entry_id: int) -> None:
    with conn.transaction():
        entry = conn.execute(
            "select cycle_id from queue_entries where id = %s", (entry_id,)).fetchone()
        top = conn.execute(
            "select min(position) as p from queue_entries where cycle_id = %s and state = 'queued'",
            (entry['cycle_id'],)).fetchone()['p']
        conn.execute("update queue_entries set position = %s where id = %s",
                     ((top if top is not None else 1) - 1, entry_id))


def move_to_back(conn, entry_id: int) -> None:
    """Requeue at the end of the open cycle. Used by dry runs so a rehearsal rotates through
    the queue instead of picking the same set again."""
    with conn.transaction():
        cycle = conn.execute(
            "select cycle_id from queue_entries where id = %s", (entry_id,)).fetchone()['cycle_id']
        bottom = conn.execute(
            "select coalesce(max(position), 0) as p from queue_entries where cycle_id = %s",
            (cycle,)).fetchone()['p']
        conn.execute("update queue_entries set state = 'queued', position = %s where id = %s and state='held'",
                     (bottom + 1, entry_id))


def skip(conn, entry_id: int) -> None:
    with conn.transaction():
        conn.execute("update queue_entries set state = 'skipped' where id = %s", (entry_id,))


def mark_published(conn, entry_id: int) -> None:
    with conn.transaction():
        conn.execute("update queue_entries set state = 'published' where id = %s", (entry_id,))


def release(conn, entry_id: int, to_top: bool) -> None:
    with conn.transaction():
        changed = conn.execute("update queue_entries set state = 'queued' where id = %s and state='held'",
                               (entry_id,)).rowcount
        if changed and to_top:
            move_to_top(conn, entry_id)


def queue_view(conn, limit: int, *, upcoming_only: bool = False) -> list:
    with conn.transaction():
        cycle = _open_cycle(conn)
        if cycle is None:
            return []
        rows = conn.execute(
            "select q.id, q.position, q.subject_id, q.state, e.name, e.logo_url, e.released_at "
            "from queue_entries q left join expansions e on e.id = q.subject_id "
            "where q.cycle_id = %s and (not %s or q.state in ('queued', 'held')) "
            "order by q.position, q.id limit %s",
            (cycle['id'], upcoming_only, limit)).fetchall()
    return [QueueRow(id=r['id'], position=r['position'], subject_id=r['subject_id'], name=r['name'],
                     logo_url=r['logo_url'], released_at=r['released_at'], state=r['state'])
            for r in rows]
