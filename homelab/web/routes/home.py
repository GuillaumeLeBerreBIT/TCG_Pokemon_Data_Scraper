from calendar import monthrange
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request

from homelab import runs, schedule, scheduler, selector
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
            "select v.id, v.youtube_id, v.url, v.published_at, e.name as set_name, s.views, s.likes "
            "from videos v left join expansions e on e.id = v.subject_id left join lateral (select views, likes from video_stats "
            "where video_id = v.id order by fetched_on desc limit 1) s on true "
            "where v.state = 'confirmed' order by v.published_at desc limit 6").fetchall()
    queued = selector.queue_view(conn, limit=5, upcoming_only=True)
    open_queue = conn.execute(
        "select count(*) as n from queue_entries q join cycles c on c.id = q.cycle_id "
        "where c.closed_at is null and q.state = 'queued'").fetchone()['n']
    latest = runs.recent_runs(conn, limit=1)
    active = runs.active_run(conn)
    current = active or (latest[0] if latest else None)
    detail = runs.run_detail(conn, current.id) if current else None
    elapsed = max(0, int((now - current.started_at).total_seconds())) if active and current.started_at else None
    next_job = runs.next_runnable(conn, now)
    attention = attention_items(conn, app.state.clock)

    per_day = {row['day']: row['n'] for row in daily}
    heatmap = [(d, per_day.get(d, 0)) for d in _month_days(today)]
    slots_per_week = len(slots) * 7
    if schedule.setting(conn, 'schedule_mode') == 'split':
        rules = schedule.setting(conn, 'split_schedule', schedule.DEFAULT_RULES)
        slots_per_week = len(rules['upload_slots']) * len(rules['upload_days'])
    days_left = round(7 * open_queue / slots_per_week, 1) if slots_per_week else '—'

    return app.state.templates.TemplateResponse(request, 'home.html', {
        'dry_run': app.state.settings.dry_run,
        'attention': attention,
        'last_upload': last_upload.astimezone(BRUSSELS) if last_upload else None,
        'next_slot': (schedule.next_upload_slot(conn, now) or next_slot(now, slots)).astimezone(BRUSSELS),
        'elapsed': elapsed, 'next_job': next_job, 'paused': schedule.uploads_paused(conn),
        'worker_paused': schedule.worker_paused(conn), 'renders_paused': schedule.setting(conn, 'renders_paused', False),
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


@router.get('/alerts.xml')
def notification_feed(request: Request, conn=Depends(get_conn)):
    """Private RSS feed for a phone reader, including when the desk is closed."""
    from xml.etree import ElementTree as ET
    from fastapi.responses import Response
    from homelab.schedule import next_empty_slot, requires_approval

    base = str(request.base_url).rstrip('/')
    channel = ET.Element('channel')
    ET.SubElement(channel, 'title').text = 'Pokémon Shorts · Review alerts'
    ET.SubElement(channel, 'link').text = base + '/'
    ET.SubElement(channel, 'description').text = 'Publishing desk items that need an operator.'

    def item(title, path, key):
        entry = ET.SubElement(channel, 'item')
        ET.SubElement(entry, 'title').text = title
        ET.SubElement(entry, 'link').text = base + path
        ET.SubElement(entry, 'guid', isPermaLink='false').text = key

    if requires_approval(conn):
        for row in conn.execute(
                "select d.id,v.id as version,e.name,md5(v.title||v.description) as revision from drafts d "
                "join draft_versions v on v.id=d.current_version_id join expansions e on e.id=d.expansion_id "
                "where d.state in ('ready','waiting') and not v.approved order by v.id desc").fetchall():
            item(f"Approval needed · {row['name']}", f"/videos/drafts/{row['id']}",
                 f"approval-{row['version']}-{row['revision']}")
    for alert in attention_items(conn, request.app.state.clock):
        if alert.kind == 'uncertain':
            item(alert.title, alert.link, 'uncertain-' + alert.link)
    now = request.app.state.clock.now()
    with conn.transaction():
        if schedule.setting(conn, 'schedule_mode') == 'split':
            schedule.lock_calendar(conn)
            schedule.refresh_calendar(conn, now, request.app.state.settings.dry_run)
        slot = next_empty_slot(conn, now)
    if slot:
        item(f"Unassigned upload · {slot['starts_at'].astimezone(BRUSSELS):%a %d %b %H:%M}",
             f"/schedule#occurrence-{slot['id']}", f"empty-{slot['id']}")
    feed = ET.Element('rss', version='2.0')
    feed.append(channel)
    return Response(ET.tostring(feed, encoding='utf-8', xml_declaration=True),
                    media_type='application/rss+xml')
