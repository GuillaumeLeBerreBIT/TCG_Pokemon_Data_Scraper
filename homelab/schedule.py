"""Brussels recurring rules and their individually editable calendar occurrences."""
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from homelab import runs

BRUSSELS = ZoneInfo('Europe/Brussels')
UTC = timezone.utc
DEFAULT_SLOTS = [time(11), time(14), time(17), time(20), time(22)]
DEFAULT_RULES = {
    'render_days': list(range(7)), 'upload_days': list(range(7)),
    'windows': [['00:00', '06:00']], 'upload_slots': ['12:00'], 'target': 1,
}
PAUSES = ('renders_paused', 'uploads_paused', 'worker_paused')


def setting(conn, key, default=None):
    row = conn.execute("select value from settings where key = %s", (key,)).fetchone()
    return row['value'] if row else default


def lock_publishing_controls(conn):
    conn.execute("select pg_advisory_xact_lock(982134)")


def save_setting(conn, key, value):
    if key in ('uploads_paused', 'approval_required', 'worker_paused', 'renders_paused'):
        lock_publishing_controls(conn)
    conn.execute("insert into settings (key, value) values (%s, %s) "
                 "on conflict (key) do update set value = excluded.value", (key, Jsonb(value)))


def requires_approval(conn):
    return setting(conn, 'approval_required', False)


def worker_paused(conn):
    return setting(conn, 'worker_paused', False)


def uploads_paused(conn):
    return setting(conn, 'uploads_paused', False)


def lock_calendar(conn):
    # Worker ticks, rule edits and occurrence edits must observe one another's decisions.
    conn.execute("select key from settings where key = 'schedule_mode' for update")


def local_instant(day, wall_time):
    local = datetime.combine(day, wall_time, tzinfo=BRUSSELS)
    instant = local.astimezone(UTC)
    # Skip a nonexistent spring-forward time. The first fall-back occurrence wins.
    return instant if instant.astimezone(BRUSSELS) == local else None


def occurrences_on(day, mode, rules, slots):
    if mode == 'pipeline':
        return [('pipeline', start, None) for slot in slots if (start := local_instant(day, slot))]
    items = []
    if day.weekday() in rules['upload_days']:
        for slot in rules['upload_slots']:
            start = local_instant(day, time.fromisoformat(slot))
            if start:
                items.append(('upload', start, None))
    if day.weekday() in rules['render_days']:
        for opening, closing in rules['windows']:
            start = local_instant(day, time.fromisoformat(opening))
            end_day = day + timedelta(days=closing <= opening)
            end = local_instant(end_day, time.fromisoformat(closing))
            if start and end:
                items.append(('render', start, end))
    return items


def pipeline_slots(conn):
    return [time.fromisoformat(t) for t in setting(conn, 'slots', [])] or list(DEFAULT_SLOTS)


def next_upload_slot(conn, now):
    mode = setting(conn, 'schedule_mode')
    rules = setting(conn, 'split_schedule', DEFAULT_RULES)
    slots = pipeline_slots(conn)
    today = now.astimezone(BRUSSELS).date()
    skipped = conn.execute("select starts_at from schedule_occurrences where kind=%s "
                           "and status='skipped' and starts_at>%s",
                           ('upload' if mode == 'split' else 'pipeline', now)).fetchall()
    excluded = {row['starts_at'] for row in skipped}
    day = today
    while True:
        for kind, start, _ in sorted(occurrences_on(day, mode, rules, slots),
                                     key=lambda item: item[1]):
            if kind != 'render' and start > now and start not in excluded:
                return start
        day += timedelta(days=1)


def eligible_versions(conn, dry_run, *, approved_only=None, current_only=False):
    if approved_only is None:
        approved_only = requires_approval(conn)
    rows = conn.execute(
        "select v.id,v.draft_id,v.title,v.video_path,d.current_version_id,e.name, "
        "exists(select 1 from queue_entries q join cycles c on c.id=q.cycle_id where c.closed_at is null "
        "and q.kind='set' and q.subject_id=d.expansion_id and q.state='published') as covered from drafts d "
        "join draft_versions v on v.draft_id=d.id join expansions e on e.id=d.expansion_id "
        "where d.dry_run=%s and d.state='ready' and not v.discarded "
        "and (not %s or v.approved) and (not %s or v.id=d.current_version_id) order by v.id",
        (dry_run, approved_only, current_only)).fetchall()
    return [r for r in rows if r['video_path'] and Path(r['video_path']).is_file()]


def refresh_calendar(conn, now, dry_run, *, since=None):
    """Materialize seven days and reserve candidates in chronological order. Caller holds the lock."""
    today = now.astimezone(BRUSSELS).date()
    rules = setting(conn, 'split_schedule', DEFAULT_RULES)
    mode = setting(conn, 'schedule_mode')
    slots = pipeline_slots(conn)
    effective = setting(conn, 'schedule_effective_at')
    effective = datetime.fromisoformat(effective) if effective else None
    day = today - timedelta(days=1)  # include overnight windows
    entries = []
    while day < today + timedelta(days=7):
        for kind, start, end in occurrences_on(day, mode, rules, slots):
            if (end or start) < (since or now) or effective and (end or start) < effective:
                continue
            entries.append((kind, start, end))
        day += timedelta(days=1)
    if entries:
        kinds, starts, ends = zip(*entries)
        conn.execute("insert into schedule_occurrences(kind, starts_at, ends_at) "
                     "select k,s,e from unnest(%s::text[],%s::timestamptz[],%s::timestamptz[]) "
                     "as dates(k,s,e) where not exists (select 1 from schedule_occurrences "
                     "where kind=k and starts_at=s) on conflict (kind,starts_at) do nothing",
                     (list(kinds), list(starts), list(ends)))
    if mode != 'split':
        return []
    versions = eligible_versions(conn, dry_run)
    available = {v['draft_id']: v['id'] for v in versions if v['current_version_id'] == v['id'] and not v['covered']}
    eligible_ids = {v['id'] for v in versions}
    upcoming = conn.execute(
        "select o.*, v.draft_id from schedule_occurrences o left join draft_versions v on v.id=o.version_id "
        "where o.kind='upload' and o.status='planned' and o.starts_at >= %s order by o.starts_at",
        (since or now,)).fetchall()
    for slot in upcoming:
        if slot['manual_assignment'] or (slot['starts_at'] <= now and slot['version_id']):
            available.pop(slot['draft_id'], None)
    for slot in upcoming:
        version = slot['version_id']
        if not slot['manual_assignment'] and (slot['starts_at'] > now or version is None):
            draft = next(iter(available), None)
            version = available.pop(draft) if draft else None
        reason = ('Assigned version needs review or replacement'
                  if version is not None and version not in eligible_ids else None)
        if (slot['version_id'], slot['reason']) != (version, reason):
            conn.execute("update schedule_occurrences set version_id=%s,reason=%s where id=%s",
                         (version, reason, slot['id']))
    return versions


def save_rules(conn, now, mode, rules, approval, slots):
    with conn.transaction():
        lock_calendar(conn)
        changed = (setting(conn, 'schedule_mode') != mode or
                   setting(conn, 'split_schedule', DEFAULT_RULES) != rules or
                   pipeline_slots(conn) != slots)
        if changed:
            # Keep overrides for dates that still occur under the edited recurrence.
            future = conn.execute("select * from schedule_occurrences where status='planned' "
                                  "and coalesce(ends_at,starts_at)>=%s", (now,)).fetchall()
            for item in future:
                day = item['starts_at'].astimezone(BRUSSELS).date()
                spec = (item['kind'], item['starts_at'], item['ends_at'])
                if spec not in occurrences_on(day, mode, rules, slots):
                    if item['run_id']:
                        expire_queued_render(conn, item['run_id'], now, 'Render window removed')
                        conn.execute("update schedule_occurrences set status='finished',reason=%s "
                                     "where id=%s", ('Recurring rule changed', item['id']))
                    else:
                        conn.execute("delete from schedule_occurrences where id=%s", (item['id'],))
            save_setting(conn, 'schedule_effective_at', now.isoformat())
        save_setting(conn, 'schedule_mode', mode)
        save_setting(conn, 'split_schedule', rules)
        save_setting(conn, 'slots', [t.strftime('%H:%M') for t in slots])
        save_setting(conn, 'approval_required', approval)


def set_pause(conn, key, paused, now):
    with conn.transaction():
        lock_calendar(conn)
        lock_publishing_controls(conn)
        if not paused and setting(conn, key, False):
            # A worker finishing a long job (or paused itself) may not have ticked.
            # Settle elapsed slots before lifting the control.
            kinds = {'worker_paused': ['upload', 'pipeline'], 'uploads_paused': ['upload'],
                     'renders_paused': ['pipeline']}[key]
            reason = {'worker_paused': 'Worker paused', 'uploads_paused': 'Uploads paused',
                      'renders_paused': 'Scheduled renders paused'}[key]
            conn.execute("update schedule_occurrences set status='skipped',reason=%s "
                         "where status='planned' and kind=any(%s) and starts_at<=%s",
                         (reason, kinds, now))
            if key in ('worker_paused', 'renders_paused'):
                conn.execute("update schedule_occurrences set status='skipped',reason=%s "
                             "where kind='render' and status='planned' and ends_at<=%s and run_id is null",
                             (reason, now))
        save_setting(conn, key, paused)


def skip(conn, occurrence, reason):
    conn.execute("update schedule_occurrences set status='skipped',reason=%s where id=%s",
                 (reason, occurrence['id']))


def process_upload(conn, slot, now, dry_run):
    from homelab.drafts import DraftConflict, claimed_upload, enqueue_upload

    if worker_paused(conn) or uploads_paused(conn):
        return skip(conn, slot, 'Worker paused' if worker_paused(conn) else 'Uploads paused')
    if now - slot['starts_at'] >= timedelta(minutes=1):
        busy = conn.execute("select id from runs where started_at<=%s and "
                            "coalesce(finished_at,%s)>%s limit 1",
                            (slot['starts_at'], now, slot['starts_at'])).fetchone()
        return skip(conn, slot, 'Missed while worker was busy' if busy else 'Missed upload slot')
    backlog = conn.execute("select r.id from schedule_occurrences o join runs r on r.id=o.run_id "
                           "where o.kind='upload' and o.starts_at<%s and r.status in "
                           "('queued','waiting_upload') limit 1", (slot['starts_at'],)).fetchone()
    if backlog:
        return skip(conn, slot, 'Worker delayed on a previous upload slot')
    if slot['version_id'] is None:
        reason = 'No approved draft ready' if requires_approval(conn) else 'No ready draft'
        return skip(conn, slot, reason)
    versions = {v['id']: v for v in eligible_versions(conn, dry_run)}
    assigned = versions.get(slot['version_id'])
    if assigned and assigned['covered'] and not slot['manual_assignment']:
        return skip(conn, slot, 'Set already published in this cycle')
    if not assigned:
        draft = conn.execute("select d.* from drafts d join draft_versions v on v.draft_id=d.id "
                             "where v.id=%s and d.dry_run=%s", (slot['version_id'], dry_run)).fetchone()
        claimed = claimed_upload(conn, draft, slot['version_id']) if draft else None
        if claimed:
            conn.execute("update schedule_occurrences set status='skipped',reason=%s,run_id=%s where id=%s",
                         ('Version already claimed by another upload', claimed, slot['id']))
            return
        return skip(conn, slot, 'Assigned version is no longer ready or approved')
    try:
        run_id = enqueue_upload(conn, slot['version_id'], trigger='schedule')
    except DraftConflict as exc:
        return skip(conn, slot, str(exc))
    if not slot['manual_assignment']:
        runs.set_context(conn, run_id, automatic_slot=True)
    conn.execute("update schedule_occurrences set status='queued',run_id=%s where id=%s",
                 (run_id, slot['id']))


def expire_queued_render(conn, run_id, now, reason):
    conn.execute("update runs set status='skipped',finished_at=%s,error=%s where id=%s "
                 "and kind='render' and trigger='schedule' and status='queued' and started_at is null",
                 (now, reason, run_id))


def process_render(conn, window, now, dry_run):
    reason = None
    if worker_paused(conn) or setting(conn, 'renders_paused', False):
        reason = 'Worker paused' if worker_paused(conn) else 'Scheduled renders paused'
    elif window['run_id']:
        last = conn.execute("select status,error from runs where id=%s", (window['run_id'],)).fetchone()
        if last['status'] in ('failed', 'skipped'):
            reason = last['error'] or 'Render could not finish'
            return skip(conn, window, reason)
    if window['ends_at'] <= now:
        if window['run_id']:
            expire_queued_render(conn, window['run_id'], now, 'Render window ended')
        status = 'finished' if window['run_id'] else 'skipped'
        conn.execute("update schedule_occurrences set status=%s,reason=%s where id=%s",
                     (status, reason or window['reason'] or 'Window ended', window['id']))
        return
    if not reason:
        ready = sum(not v['covered'] for v in eligible_versions(conn, dry_run, approved_only=False, current_only=True))
        reserved = conn.execute("select count(*) n from runs where dry_run=%s and kind='render' "
                                "and status in ('queued','running','waiting_budget')",
                                (dry_run,)).fetchone()['n']
        target = setting(conn, 'split_schedule', DEFAULT_RULES)['target']
        if ready + reserved >= target:
            reason = 'Draft target reserved or reached'
        elif conn.execute("select id from runs where status in ('queued','running') limit 1").fetchone():
            reason = 'Waiting for worker'
    if reason:
        conn.execute("update schedule_occurrences set reason=%s where id=%s", (reason, window['id']))
    else:
        run_id = runs.create_run(conn, kind='render', subject_id=None, trigger='schedule', dry_run=dry_run)
        conn.execute("update schedule_occurrences set reason=null,run_id=%s where id=%s",
                     (run_id, window['id']))


def calendar_rows(conn, now):
    today = now.astimezone(BRUSSELS).date()
    begin = local_instant(today, time.min)
    end = local_instant(today + timedelta(days=7), time.min)
    return conn.execute(
        "select o.*, v.title, v.draft_id, r.status as run_status, r.started_at, e.name as set_name "
        "from schedule_occurrences o left join draft_versions v on v.id=o.version_id "
        "left join drafts d on d.id=v.draft_id left join expansions e on e.id=d.expansion_id "
        "left join runs r on r.id=o.run_id where coalesce(o.ends_at,o.starts_at)>=%s "
        "and o.starts_at<%s order by o.starts_at,o.kind", (begin, end)).fetchall()


def next_empty_slot(conn, now):
    return conn.execute("select id, starts_at from schedule_occurrences where kind='upload' "
                        "and status='planned' and (version_id is null or reason is not null) and starts_at>%s "
                        "order by starts_at limit 1", (now,)).fetchone()
