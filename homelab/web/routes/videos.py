from fastapi import APIRouter, Depends, Request

from homelab.web.deps import get_conn

router = APIRouter()


@router.get('/videos')
def videos_page(request: Request, conn=Depends(get_conn)):
    rows = conn.execute(
        "select v.id, v.youtube_id, v.url, v.published_at, e.name as set_name, "
        "(select views from video_stats s where s.video_id = v.id order by fetched_on desc limit 1) as views, "
        "(select views from video_stats s where s.video_id = v.id order by fetched_on desc "
        " limit 1 offset 1) as previous_views, "
        "(select likes from video_stats s where s.video_id = v.id order by fetched_on desc limit 1) as likes "
        "from videos v left join expansions e on e.id = v.subject_id "
        "where v.state = 'confirmed' order by v.published_at desc limit 50").fetchall()
    videos = []
    for row in rows:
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
        'videos': videos,
        'history': history['value'] if history else [],
        'live': live,
    })
