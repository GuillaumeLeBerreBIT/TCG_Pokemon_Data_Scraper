from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse

from homelab import drafts, retention, runs
from homelab.media import asset_choices, media_path
from homelab.web.deps import get_conn

router = APIRouter(prefix='/videos')


def _back(draft_id):
    return RedirectResponse(f'/videos/drafts/{draft_id}', status_code=303)


def _source(conn, run_id):
    if not conn.execute("select id from runs where id=%s and context ? 'cards' and context ? 'draft_id'",
                        (run_id,)).fetchone():
        raise HTTPException(404, 'Inputs unavailable.')
    return runs.run_detail(conn, run_id).run


@router.get('/drafts/{draft_id}')
def review(draft_id: int, request: Request, conn=Depends(get_conn)):
    draft = conn.execute("select d.*,e.name from drafts d join expansions e on e.id=d.expansion_id "
                         "where d.id=%s", (draft_id,)).fetchone()
    if not draft:
        raise HTTPException(404, 'Draft unavailable.')
    versions = conn.execute(
        "select v.*,r.context from draft_versions v "
        "join runs r on r.id=v.render_run_id "
        "where draft_id=%s and not discarded order by v.id desc", (draft_id,)).fetchall()
    for v in versions:
        v['revision'] = drafts.text_revision(v)
        try:
            path = media_path(v['video_path'], request.app.state.settings.data_dir / 'videos') if v['video_path'] else None
            v['size'] = path.stat().st_size if path else None
        except FileNotFoundError:  # another request may have discarded the MP4
            v['size'] = None
    attempts = conn.execute(
        "select id,kind,status,error,context ? 'cards' as has_inputs from runs "
        "where context->>'draft_id'=%s order by id desc", (str(draft_id),)).fetchall()
    video = conn.execute("select y.* from videos y join draft_versions v on v.id=y.version_id "
                         "where v.draft_id=%s", (draft_id,)).fetchone()
    return request.app.state.templates.TemplateResponse(request, 'draft.html', {
        'draft': draft, 'versions': versions, 'attempts': attempts, 'delivery': video})


@router.get('/versions/{version_id}/media')
def media(version_id: int, request: Request, download: bool = False, conn=Depends(get_conn)):
    version = drafts.version_by_id(conn, version_id)
    path = (media_path(version['video_path'], request.app.state.settings.data_dir / 'videos')
            if version['video_path'] else None)
    if not path:
        raise HTTPException(404, 'MP4 unavailable.')
    return FileResponse(path, media_type='video/mp4',
                        filename=f'short-{version_id}.mp4' if download else None)


@router.post('/versions/{version_id}/text')
def save_text(version_id: int, title: str = Form(...), description: str = Form(''),
              revision: str = Form(''), conn=Depends(get_conn)):
    drafts.edit_text(conn, version_id, title, description, revision)
    return _back(drafts.version_by_id(conn, version_id)['draft_id'])


@router.post('/versions/{version_id}/approve')
def approve(version_id: int, revision: str = Form(...), conn=Depends(get_conn)):
    drafts.approve(conn, version_id, revision)
    return _back(drafts.version_by_id(conn, version_id)['draft_id'])


@router.post('/versions/{version_id}/upload')
def upload(version_id: int, revision: str = Form(''), conn=Depends(get_conn)):
    run_id = drafts.enqueue_upload(conn, version_id, revision=revision)
    return RedirectResponse(f'/runs/{run_id}', status_code=303)


@router.post('/drafts/{draft_id}/pin')
def pin(draft_id: int, pinned: bool = Form(False), conn=Depends(get_conn)):
    with conn.transaction():
        draft = drafts.get_draft(conn, draft_id, lock=True)
        if draft['state'] == 'abandoned':
            raise drafts.DraftConflict('This draft has been discarded.')
        conn.execute("update drafts set pinned=%s where id=%s", (pinned, draft_id))
    return _back(draft_id)


@router.post('/drafts/{draft_id}/abandon')
def abandon(draft_id: int, request: Request, conn=Depends(get_conn)):
    with conn.transaction():
        drafts.abandon(conn, draft_id)
        versions = conn.execute("select id,video_path from draft_versions where draft_id=%s "
                                "and discarded and video_path is not null", (draft_id,)).fetchall()
        for version in versions:
            retention.remove_version_media(conn, version, request.app.state.settings.data_dir)
    return RedirectResponse('/videos', status_code=303)


@router.post('/versions/{version_id}/discard')
def discard(version_id: int, request: Request, conn=Depends(get_conn)):
    with conn.transaction():
        version = drafts.version_by_id(conn, version_id)
        draft = drafts.get_draft(conn, version['draft_id'], lock=True)
        version = drafts.version_by_id(conn, version_id)
        if draft['state'] not in ('ready', 'published', 'rehearsed') or version_id == draft['current_version_id']:
            raise drafts.DraftConflict('Select a different current version, or discard the whole draft.')
        assigned = conn.execute("select 1 from schedule_occurrences where version_id=%s "
                                "and status in ('planned','queued') limit 1", (version_id,)).fetchone()
        if assigned:
            raise drafts.DraftConflict('Replace or skip the assigned upload slot before discarding this version.')
        conn.execute("update draft_versions set discarded=true, approved=false where id=%s", (version_id,))
        if version['video_path']:
            retention.remove_version_media(conn, version, request.app.state.settings.data_dir)
    return _back(draft['id'])


@router.get('/inputs/{run_id}')
def inputs(run_id: int, request: Request, conn=Depends(get_conn)):
    source = _source(conn, run_id)
    cards = sorted(source.context['cards'].items(), key=lambda item: (item[1]['marketPrice'], item[0]), reverse=True)
    backgrounds, tracks = asset_choices(request.app.state.settings.data_dir)
    return request.app.state.templates.TemplateResponse(request, 'inputs.html', {
        'source': source, 'cards': cards, 'backgrounds': backgrounds, 'tracks': tracks,
        'draft': drafts.get_draft(conn, source.context['draft_id']),
        'missing': drafts.missing_inputs(source.context)})


@router.get('/inputs/{run_id}/art')
def artwork(run_id: int, card: str, request: Request, conn=Depends(get_conn)):
    item = _source(conn, run_id).context['cards'].get(card)
    path = media_path(item['imgPath'], request.app.state.settings.data_dir / 'images') if item else None
    if not path:
        raise HTTPException(404, 'Artwork unavailable.')
    return FileResponse(path)


@router.post('/inputs/{run_id}/render')
def render(run_id: int, request: Request, background: str = Form(''), music: str = Form(''),
           refetch: bool = Form(False), conn=Depends(get_conn)):
    _source(conn, run_id)
    backgrounds, tracks = asset_choices(request.app.state.settings.data_dir)
    if (background and background not in backgrounds) or (music and music not in tracks):
        raise drafts.DraftConflict('The selected asset is unavailable.')
    new_id = drafts.render_again(conn, run_id, background, music, refetch)
    return RedirectResponse(f'/runs/{new_id}', status_code=303)
