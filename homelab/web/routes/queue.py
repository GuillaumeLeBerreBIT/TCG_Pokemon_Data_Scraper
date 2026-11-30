from datetime import date
from html import escape
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from homelab import runs, selector
from homelab.eligibility import ineligible_reason
from homelab.web.deps import get_conn

router = APIRouter()
BRUSSELS = ZoneInfo('Europe/Brussels')
REASON_LABELS = {
    'no_logo': 'no logo',
    'future_release': 'future release',
    'bad_release_date': 'bad release date',
}
PENDING_SYNC = ('queued', 'running', 'waiting_budget')


def _today(request: Request) -> date:
    return request.app.state.clock.now().astimezone(BRUSSELS).date()


def _catalog(conn, today: date, query: str) -> list:
    rows = conn.execute(
        "select id, name, released_at, series_name, raw from expansions "
        "order by released_at desc nulls last, id desc").fetchall()
    needle = query.casefold().strip()
    catalog = []
    for row in rows:
        if needle and needle not in (row['name'] or '').casefold():
            continue
        reason = ineligible_reason(row['raw'], today)
        catalog.append({'id': row['id'], 'name': row['name'], 'released_at': row['released_at'],
                        'series': row['series_name'],
                        'reason': REASON_LABELS.get(reason) if reason else None})
    return catalog


def _published_this_cycle(conn) -> set:
    rows = conn.execute(
        "select q.subject_id from queue_entries q join cycles c on c.id = q.cycle_id "
        "where c.closed_at is null and q.state = 'published'").fetchall()
    return {r['subject_id'] for r in rows}


def _queue_context(request: Request, conn, q: str = '') -> dict:
    return {
        'dry_run': request.app.state.settings.dry_run,
        'up_next': selector.queue_view(conn, limit=20),
        'catalog': _catalog(conn, _today(request), q),
        'published': _published_this_cycle(conn),
        'q': q,
    }


@router.get('/queue')
def queue_page(request: Request, q: str = '', conn=Depends(get_conn)):
    return request.app.state.templates.TemplateResponse(
        request, 'queue.html', _queue_context(request, conn, q))


def _up_next_partial(request: Request, conn) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(
        request, 'partials/queue_list.html', _queue_context(request, conn))


def _lock_queued(conn, entry_id):
    entry = conn.execute("select state from queue_entries where id=%s for update", (entry_id,)).fetchone()
    if not entry:
        raise HTTPException(404, 'Queue entry unavailable.')
    if entry['state'] != 'queued':
        raise HTTPException(409, 'Only queued sets can be reordered or skipped.')


@router.post('/queue/{entry_id}/skip')
def skip(entry_id: int, request: Request, conn=Depends(get_conn)):
    with conn.transaction():
        _lock_queued(conn, entry_id)
        selector.skip(conn, entry_id)
    return _up_next_partial(request, conn)


@router.post('/queue/{entry_id}/move-top')
def move_top(entry_id: int, request: Request, conn=Depends(get_conn)):
    with conn.transaction():
        _lock_queued(conn, entry_id)
        selector.move_to_top(conn, entry_id)
    return _up_next_partial(request, conn)


@router.post('/queue/run-next')
def run_next(request: Request, conn=Depends(get_conn)):
    run_id = runs.create_run(conn, kind='set', subject_id=None, trigger='manual',
                             dry_run=request.app.state.settings.dry_run)
    return RedirectResponse(f'/runs/{run_id}', status_code=303)


@router.post('/catalog/{expansion_id}/inspect')
@router.post('/catalog/{expansion_id}/create')
@router.post('/catalog/{expansion_id}/publish-now')
def publish_now(expansion_id: int, request: Request, conn=Depends(get_conn)):
    row = conn.execute("select raw from expansions where id = %s", (expansion_id,)).fetchone()
    if row is None:
        return HTMLResponse('Unknown set', status_code=404)
    reason = ineligible_reason(row['raw'], _today(request))
    if reason:
        label = REASON_LABELS.get(reason, reason)
        return HTMLResponse(f'Cannot publish: {escape(label)}', status_code=400)
    action = request.url.path.rsplit('/', 1)[1]
    kind = {'create': 'render', 'inspect': 'inspect', 'publish-now': 'set'}[action]
    run_id = runs.create_run(conn, kind=kind, subject_id=expansion_id, trigger='manual',
                             dry_run=request.app.state.settings.dry_run)
    return RedirectResponse(f'/runs/{run_id}', status_code=303)


@router.post('/catalog/sync')
def sync_catalog_now(request: Request, conn=Depends(get_conn)):
    pending = conn.execute(
        "select count(*) as n from runs where kind = 'catalog_sync' and status = any(%s)",
        (list(PENDING_SYNC),)).fetchone()['n']
    if pending:
        return HTMLResponse('A catalog sync is already queued or running.', status_code=409)
    runs.create_run(conn, kind='catalog_sync', subject_id=None, trigger='manual',
                    dry_run=request.app.state.settings.dry_run)
    return RedirectResponse('/runs', status_code=303)
