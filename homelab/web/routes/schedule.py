from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from homelab import schedule
from homelab.catalog import last_complete_sync
from homelab.scheduler import CATALOG_MAX_AGE
from homelab.web.deps import get_conn

router = APIRouter()
WEEKDAYS = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')


def _slots(text):
    parts = [p.strip() for p in text.split(',') if p.strip()]
    try:
        slots = sorted(datetime.strptime(p, '%H:%M').time() for p in parts)
    except ValueError:
        raise ValueError('Use HH:MM, comma separated.')
    if not 1 <= len(slots) <= 12 or len(set(slots)) != len(slots):
        raise ValueError('Use between 1 and 12 distinct slots.')
    return slots


def _windows(text):
    windows = []
    for item in text.split(','):
        parts = item.strip().split('-')
        if len(parts) != 2:
            raise ValueError('Use HH:MM-HH:MM for each render window.')
        opening, closing = (_slots(p)[0].strftime('%H:%M') for p in parts)
        if opening == closing or opening in [a for a,b in windows]:
            raise ValueError('Give each window a different start and end.')
        windows.append([opening, closing])
    return windows


def _redirect():
    return RedirectResponse('/schedule', status_code=303)


@router.get('/schedule')
def schedule_page(request: Request, conn=Depends(get_conn)):
    app = request.app
    now = app.state.clock.now()
    with conn.transaction():
        schedule.lock_calendar(conn)
        versions = schedule.refresh_calendar(conn, now, app.state.settings.dry_run)
        rows = schedule.calendar_rows(conn, now)
        rules = schedule.setting(conn, 'split_schedule', schedule.DEFAULT_RULES)
        mode = schedule.setting(conn, 'schedule_mode')
        pauses = {key: schedule.setting(conn, key, False) for key in schedule.PAUSES}
        approval = schedule.requires_approval(conn)
    today = now.astimezone(schedule.BRUSSELS).date()
    catalog_day = None
    if not app.state.settings.dry_run:
        synced = last_complete_sync(conn)
        catalog_day = max(today, (synced + CATALOG_MAX_AGE).astimezone(schedule.BRUSSELS).date()) if synced else today
    days = {today + timedelta(days=n): [] for n in range(7)}
    for row in rows:
        start = row['starts_at'].astimezone(schedule.BRUSSELS)
        row['start'] = start.strftime('%H:%M')
        row['end'] = row['ends_at'].astimezone(schedule.BRUSSELS).strftime('%H:%M') if row['ends_at'] else None
        row['editable'] = row['status'] == 'planned' and row['starts_at'] > now
        row['delay'] = max(0, int(((row['started_at'] or now) - row['starts_at']).total_seconds() // 60))
        days[max(start.date(), today)].append(row)
    return app.state.templates.TemplateResponse(request, 'schedule.html', {
        'days': days, 'weekdays': WEEKDAYS, 'rules': rules, 'mode': mode, 'pauses': pauses,
        'versions': versions, 'approval': approval, 'catalog_day': catalog_day,
        'slots': ', '.join(t.strftime('%H:%M') for t in schedule.pipeline_slots(conn)),
        'windows': ', '.join('-'.join(pair) for pair in rules['windows']),
    })


@router.post('/schedule/rules')
def save_rules(request: Request, mode: str = Form(), windows: str = Form(),
               render_days: list[int] = Form(default=[]), upload_days: list[int] = Form(default=[]),
               target: int = Form(ge=1), upload_slots: str = Form(), pipeline_slots: str = Form(),
               policy: str = Form(), conn=Depends(get_conn)):
    try:
        if mode not in ('split', 'pipeline') or policy not in ('automatic', 'review'):
            raise ValueError('Choose a schedule mode and publishing policy.')
        if any(not days or not set(days) <= set(range(7)) for days in (render_days, upload_days)):
            raise ValueError('Choose at least one weekday for each rule.')
        rules = {'windows': _windows(windows), 'render_days': sorted(set(render_days)),
                 'upload_days': sorted(set(upload_days)), 'target': target,
                 'upload_slots': [t.strftime('%H:%M') for t in _slots(upload_slots)]}
        slots = _slots(pipeline_slots)
    except ValueError as exc:
        return HTMLResponse(str(exc), status_code=422)
    schedule.save_rules(conn, request.app.state.clock.now(), mode, rules, policy == 'review', slots)
    return _redirect()


@router.post('/settings/slots')
def save_legacy_slots(request: Request, slots: str = Form(''), conn=Depends(get_conn)):
    try:
        times = _slots(slots)
    except ValueError as exc:
        return HTMLResponse(str(exc), status_code=422)
    with conn.transaction():
        schedule.lock_calendar(conn)
        schedule.save_rules(conn, request.app.state.clock.now(), schedule.setting(conn, 'schedule_mode'),
                            schedule.setting(conn, 'split_schedule', schedule.DEFAULT_RULES),
                            schedule.requires_approval(conn), times)
    return _redirect()


@router.post('/schedule/controls/{key}')
def pause(key: str, request: Request, paused: bool = Form(), conn=Depends(get_conn)):
    if key not in schedule.PAUSES:
        return HTMLResponse('Unknown control.', status_code=404)
    schedule.set_pause(conn, key, paused, request.app.state.clock.now())
    return _redirect()


@router.post('/schedule/occurrences/{occurrence_id}')
def edit_occurrence(request: Request, occurrence_id: int, action: str = Form(),
                    version_id: int | None = Form(None), conn=Depends(get_conn)):
    now = request.app.state.clock.now()
    with conn.transaction():
        schedule.lock_calendar(conn)
        slot = conn.execute("select * from schedule_occurrences where id=%s for update",
                            (occurrence_id,)).fetchone()
        if not slot:
            return HTMLResponse('Occurrence not found.', status_code=404)
        if slot['status'] != 'planned' or slot['starts_at'] <= now:
            return HTMLResponse('This occurrence has already started or was skipped.', status_code=409)
        if action == 'skip':
            schedule.skip(conn, slot, 'Skipped by operator')
        elif action == 'replace' and slot['kind'] == 'upload':
            versions = schedule.eligible_versions(conn, request.app.state.settings.dry_run)
            if version_id not in {v['id'] for v in versions}:
                return HTMLResponse('This version is unavailable or needs approval.', status_code=409)
            other = conn.execute(
                "select o.id from schedule_occurrences o join draft_versions v on v.id=o.version_id "
                "where o.kind='upload' and o.id<>%s and o.status='planned' and o.manual_assignment "
                "and v.draft_id=(select draft_id from draft_versions where id=%s)",
                (slot['id'], version_id)).fetchone()
            if other:
                return HTMLResponse('This draft is already assigned to another slot.', status_code=409)
            conn.execute("update schedule_occurrences set version_id=%s, manual_assignment=true "
                         "where id=%s", (version_id, slot['id']))
        else:
            return HTMLResponse('Unknown occurrence action.', status_code=422)
        schedule.refresh_calendar(conn, now, request.app.state.settings.dry_run)
    return _redirect()
