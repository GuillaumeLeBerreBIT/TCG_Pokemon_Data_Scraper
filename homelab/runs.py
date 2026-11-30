"""Run persistence: the runs table is the job queue; stages and logs hang off it.

Each function runs in its own transaction on an idle connection.
"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from psycopg.types.json import Jsonb

from homelab import redact

ERROR_CLASSES = ('tcg_api', 'budget', 'render', 'drive', 'youtube', 'unknown')
ACTIVE_STATUSES = ('running', 'waiting_budget')


@dataclass(frozen=True)
class Run:
    id: int
    kind: str
    subject_id: Optional[int]
    trigger: str
    status: str
    dry_run: bool
    attempt: int
    parent_run_id: Optional[int]
    queue_entry_id: Optional[int]
    context: dict = field(default_factory=dict)
    error: Optional[str] = None
    waiting_until: Optional[datetime] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None


@dataclass(frozen=True)
class RunDetail:
    run: Run
    stages: list
    logs: list


def _run(row: dict) -> Run:
    return Run(
        id=row['id'], kind=row['kind'], subject_id=row['subject_id'], trigger=row['trigger'],
        status=row['status'], dry_run=row['dry_run'], attempt=row['attempt'],
        parent_run_id=row['parent_run_id'], queue_entry_id=row['queue_entry_id'],
        context=row['context'] or {}, error=row['error'], waiting_until=row['waiting_until'],
        started_at=row['started_at'], finished_at=row['finished_at'])


def create_run(conn, *, kind: str, subject_id: Optional[int], trigger: str, dry_run: bool,
               queue_entry_id: Optional[int] = None, parent_run_id: Optional[int] = None,
               attempt: int = 1, status: str = 'queued') -> int:
    with conn.transaction():
        row = conn.execute(
            "insert into runs (kind, subject_id, trigger, status, dry_run, attempt, "
            "parent_run_id, queue_entry_id) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s) returning id",
            (kind, subject_id, trigger, status, dry_run, attempt, parent_run_id,
             queue_entry_id)).fetchone()
    return row['id']


def next_runnable(conn, now, *, lock=False):
    from homelab.schedule import requires_approval, uploads_paused, worker_paused
    if worker_paused(conn):
        return None
    return conn.execute(
        "select r.id,r.kind,e.name from runs r left join expansions e on e.id=r.subject_id where "
        "(r.status='queued' or (r.status='waiting_budget' and waiting_until <= %s) "
        "or (r.status='waiting_upload' and not %s and (not %s or exists "
        "(select 1 from draft_versions v where v.id=(r.context->>'version_id')::int and v.approved)))) "
        "and not (r.kind in ('set','render') and not (r.context ? 'video_path') and r.trigger='schedule' and exists "
        "(select 1 from settings where key='renders_paused' and value='true'::jsonb)) "
        "order by r.id limit 1" + (" for update of r skip locked" if lock else ""),
        (now, uploads_paused(conn), requires_approval(conn))).fetchone()


def claim_next_run(conn, clock) -> Optional[Run]:
    """Claim the same next eligible job shown on Home, under the publishing controls lock."""
    from homelab.schedule import lock_publishing_controls
    now = clock.now()
    with conn.transaction():
        lock_publishing_controls(conn)
        job = next_runnable(conn, now, lock=True)
        if not job:
            return None
        row = conn.execute("update runs set status='running',started_at=coalesce(started_at,%s) "
                           "where id=%s returning *", (now, job['id'])).fetchone()
    return _run(row)


def set_context(conn, run_id: int, **updates) -> None:
    with conn.transaction():
        conn.execute("update runs set context = context || %s where id = %s",
                     (Jsonb(updates), run_id))


def start_stage(conn, run_id: int, name: str) -> int:
    with conn.transaction():
        row = conn.execute(
            "insert into run_stages (run_id, name, status, started_at) "
            "values (%s, %s, 'running', now()) returning id", (run_id, name)).fetchone()
    return row['id']


def finish_stage(conn, stage_id: int, status: str, error_class: Optional[str] = None) -> None:
    if error_class is not None and error_class not in ERROR_CLASSES:
        raise ValueError(f'unknown error class: {error_class}')
    with conn.transaction():
        conn.execute(
            "update run_stages set status = %s, error_class = %s, finished_at = now() "
            "where id = %s", (status, error_class, stage_id))


def log(conn, run_id: int, level: str, message: str, stage: Optional[str] = None) -> None:
    with conn.transaction():
        conn.execute(
            "insert into run_logs (run_id, stage, level, message) values (%s, %s, %s, %s)",
            (run_id, stage, level, redact.redact(message)))


def finish_run(conn, run_id: int, status: str, error: Optional[str] = None) -> None:
    if error is not None:
        error = redact.redact(error)
    with conn.transaction():
        conn.execute(
            "update runs set status = %s, error = %s, finished_at = now(), waiting_until = null "
            "where id = %s", (status, error, run_id))


def wait_for_budget(conn, run_id: int, retry_at: datetime) -> None:
    with conn.transaction():
        conn.execute(
            "update runs set status = 'waiting_budget', waiting_until = %s where id = %s",
            (retry_at, run_id))
        conn.execute(
            "insert into run_stages (run_id, name, status, started_at) "
            "values (%s, 'waiting', 'waiting', now())", (run_id,))


def active_run(conn) -> Optional[Run]:
    with conn.transaction():
        row = conn.execute(
            "select * from runs where status = any(%s) order by (status='running') desc,id desc limit 1",
            (list(ACTIVE_STATUSES),)).fetchone()
    return _run(row) if row else None


def run_detail(conn, run_id: int) -> RunDetail:
    with conn.transaction():
        row = conn.execute("select * from runs where id = %s", (run_id,)).fetchone()
        stages = conn.execute(
            "select * from run_stages where run_id = %s order by id", (run_id,)).fetchall()
        logs = conn.execute(
            "select * from run_logs where run_id = %s order by id", (run_id,)).fetchall()
    return RunDetail(run=_run(row), stages=stages, logs=logs)


def recent_runs(conn, limit: int, status: Optional[str] = None) -> list:
    with conn.transaction():
        if status is None:
            rows = conn.execute(
                "select * from runs order by id desc limit %s", (limit,)).fetchall()
        else:
            rows = conn.execute(
                "select * from runs where status = %s order by id desc limit %s",
                (status, limit)).fetchall()
    return [_run(r) for r in rows]
