from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from homelab import runs
from homelab.web.deps import get_conn

router = APIRouter()
GUIDANCE = {
    'drive': 'Google Drive music or credentials failed. Check the Drive folder and the token, then retry.',
    'tcg_api': 'The TCG API call failed. Check the budget page; the run can be retried.',
    'budget': 'The TCG budget ran out. The run resumes after the reset time shown above.',
    'render': 'Rendering failed. The log has details; a retry reuses the card data already fetched.',
    'youtube': 'The YouTube upload did not confirm. Reconcile it before any retry.',
    'unknown': 'Unexpected error. See the log for details.',
}


def _seconds(start: Optional[datetime], end: Optional[datetime]) -> Optional[float]:
    if start is None or end is None:
        return None
    return round((end - start).total_seconds(), 1)


@router.get('/runs')
def runs_list(request: Request, status: Optional[str] = None, trigger: Optional[str] = None,
              conn=Depends(get_conn)):
    rows = runs.recent_runs(conn, limit=50, status=status or None)
    if trigger:
        rows = [r for r in rows if r.trigger == trigger]
    return request.app.state.templates.TemplateResponse(
        request, 'runs.html', {'rows': rows, 'status': status or '', 'trigger': trigger or ''})


@router.get('/runs/{run_id}')
def run_detail_page(run_id: int, request: Request, conn=Depends(get_conn)):
    if conn.execute("select 1 from runs where id = %s", (run_id,)).fetchone() is None:
        return HTMLResponse('Run not found', status_code=404)
    detail = runs.run_detail(conn, run_id)
    stages = [{'name': s['name'], 'status': s['status'], 'error_class': s['error_class'],
               'seconds': _seconds(s['started_at'], s['finished_at'])} for s in detail.stages]
    error_classes = [s['error_class'] for s in stages if s['error_class']]
    guidance = [GUIDANCE.get(c, GUIDANCE['unknown']) for c in dict.fromkeys(error_classes)]
    video = conn.execute("select id, youtube_id, url, state from videos where run_id = %s",
                         (run_id,)).fetchone()
    return request.app.state.templates.TemplateResponse(request, 'run_detail.html', {
        'detail': detail, 'stages': stages, 'guidance': guidance, 'video': video,
    })


@router.post('/runs/{run_id}/retry')
def retry(run_id: int, request: Request, conn=Depends(get_conn)):
    run = runs.run_detail(conn, run_id).run if conn.execute(
        "select 1 from runs where id = %s", (run_id,)).fetchone() else None
    if run is None:
        return HTMLResponse('Run not found', status_code=404)
    if run.status != 'failed':
        return HTMLResponse('Only failed runs can be retried. Reconcile uncertain uploads first.',
                            status_code=409)
    new_id = runs.create_run(conn, kind=run.kind, subject_id=run.subject_id, trigger='manual',
                             dry_run=run.dry_run, queue_entry_id=run.context.get('queue_entry_id'),
                             parent_run_id=run.id, attempt=run.attempt + 1)
    runs.set_context(conn, new_id, **run.context)  # completed stages are skipped from this context
    return RedirectResponse(f'/runs/{new_id}', status_code=303)


@router.post('/runs/{run_id}/reconcile')
def reconcile(run_id: int, request: Request, conn=Depends(get_conn)):
    video = conn.execute(
        "select id from videos where run_id = %s and state = 'uncertain'", (run_id,)).fetchone()
    if video is None:
        return HTMLResponse('No uncertain upload for this run.', status_code=409)
    run = runs.run_detail(conn, run_id).run
    new_id = runs.create_run(conn, kind='reconcile', subject_id=None, trigger='manual',
                             dry_run=run.dry_run, parent_run_id=run_id)
    runs.set_context(conn, new_id, video_id=video['id'])
    return RedirectResponse(f'/runs/{new_id}', status_code=303)
