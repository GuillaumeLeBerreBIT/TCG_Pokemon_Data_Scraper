from calendar import monthrange
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request

from homelab import runs, scheduler, selector
from homelab.attention import DAILY_LIMIT, attention_items
from homelab.web.deps import get_conn

router = APIRouter()
BRUSSELS = ZoneInfo('Europe/Brussels')


def next_slot(now: datetime, slots: list) -> datetime:
    """The first slot instant strictly after `now`."""
    local = now.astimezone(BRUSSELS)
    for offset in range(0, 3):
        day = local.date() + timedelta(days=offset)
        for slot in sorted(slots):
            instant = datetime.combine(day, slot, tzinfo=BRUSSELS).astimezone(timezone.utc)
            if instant > now:
                return instant
    raise RuntimeError('no slot found')


def _month_days(today: date) -> list:
    return [date(today.year, today.month, d) for d in range(1, monthrange(today.year, today.month)[1] + 1)]


@router.get('/', response_class=None)
def home(request: Request, conn=Depends(get_conn)):
    app = request.app
    now = app.state.clock.now()
    today = now.astimezone(BRUSSELS).date()
    month_start = datetime.combine(today.replace(day=1), time(0), tzinfo=BRUSSELS).astimezone(timezone.utc)

    slots = scheduler.get_slots(conn)
    with conn.transaction():
        last_upload = conn.execute(
            "select max(published_at) as at from videos where state = 'confirmed'").fetchone()['at']
        published_month = conn.execute(
            "select count(*) as n from videos where state = 'confirmed' and counts_toward_coverage "
            "and published_at >= %s", (month_start,)).fetchone()['n']
        daily = conn.execute(
            "select (published_at at time zone 'Europe/Brussels')::date as day, count(*) as n "
            "from videos where state = 'confirmed' and published_at >= %s group by day",
            (month_start,)).fetchall()
        used = conn.execute(
            "select count(*) as n from api_calls where provider = 'tcg' and ts > %s",
            (now - timedelta(hours=24),)).fetchone()['n']
        recent_videos = conn.execute(
            "select v.id, v.youtube_id, v.url, v.published_at, s.views, s.likes "
            "from videos v left join lateral (select views, likes from video_stats "
            "where video_id = v.id order by fetched_on desc limit 1) s on true "
            "where v.state = 'confirmed' order by v.published_at desc limit 6").fetchall()
    queued = selector.queue_view(conn, limit=5)
    open_queue = conn.execute(
        "select count(*) as n from queue_entries q join cycles c on c.id = q.cycle_id "
        "where c.closed_at is null and q.state = 'queued'").fetchone()['n']
    latest = runs.recent_runs(conn, limit=1)
    detail = runs.run_detail(conn, latest[0].id) if latest else None
    attention = attention_items(conn, app.state.clock)

    per_day = {row['day']: row['n'] for row in daily}
    heatmap = [(d, per_day.get(d, 0)) for d in _month_days(today)]
    days_left = round(open_queue / len(slots), 1) if slots else 0

    return app.state.templates.TemplateResponse(request, 'home.html', {
        'dry_run': app.state.settings.dry_run,
        'attention': attention,
        'last_upload': last_upload,
        'next_slot': next_slot(now, slots).astimezone(BRUSSELS),
        'published_month': published_month,
        'days_left': days_left,
        'detail': detail,
        'used': used,
        'limit': DAILY_LIMIT,
        'upcoming': queued,
        'heatmap': heatmap,
        'today': today,
        'recent_videos': recent_videos,
    })
