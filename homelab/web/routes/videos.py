from fastapi import APIRouter, Depends, Query, Request

from homelab.web.deps import get_conn

from homelab.web.routes.drafts import router as draft_router
from homelab.schedule import uploads_paused

router = APIRouter()
router.include_router(draft_router)


@router.get('/videos')
def videos_page(request: Request, published_page: int = Query(1, ge=1), conn=Depends(get_conn)):
    rows = conn.execute(
        "select v.id, v.youtube_id, v.url, v.published_at, e.name as set_name, dv.draft_id, "
        "(select views from video_stats s where s.video_id = v.id order by fetched_on desc limit 1) as views, "
        "(select views from video_stats s where s.video_id = v.id order by fetched_on desc "
        " limit 1 offset 1) as previous_views, "
        "(select likes from video_stats s where s.video_id = v.id order by fetched_on desc limit 1) as likes "
        "from videos v left join expansions e on e.id = v.subject_id "
        "left join draft_versions dv on dv.id=v.version_id "
        "where v.state = 'confirmed' order by v.published_at desc,v.id desc limit 51 offset %s",
        ((published_page - 1) * 50,)).fetchall()
    videos = []
    for row in rows[:50]:
        delta = None
        if row['views'] is not None and row['previous_views'] is not None:
            delta = row['views'] - row['previous_views']
        videos.append({**row, 'delta': delta})
    history = conn.execute(
        "select value from settings where key = 'history_totals'").fetchone()
    live = conn.execute(
        "select to_char(published_at at time zone 'Europe/Brussels', 'YYYY-MM') as month, count(*) as n "
        "from videos where state = 'confirmed' and counts_toward_coverage "
        "group by month order by month").fetchall()
    return request.app.state.templates.TemplateResponse(request, 'videos.html', {
        'videos': videos, 'published_page': published_page, 'more_published': len(rows) > 50,
        'paused': uploads_paused(conn),
        'drafts': conn.execute(
            "select d.*,e.name from drafts d join expansions e on e.id=d.expansion_id "
            "where d.state not in ('published','abandoned','rehearsed') order by d.id desc").fetchall(),
        'rehearsals': conn.execute(
            "select d.id,e.name from drafts d join expansions e on e.id=d.expansion_id "
            "where d.state='rehearsed' order by d.id desc").fetchall(),
        'history': history['value'] if history else [],
        'live': live,
    })
