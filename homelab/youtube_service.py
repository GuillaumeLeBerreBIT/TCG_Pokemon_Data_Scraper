"""YouTube side of the pipeline: upload, recent-upload lookup, reconcile and crash recovery.

The pipeline depends only on the Uploader protocol. The live uploader wraps the
existing app/UploadContent.UploadContentYouTube and records every YouTube call in
api_calls with its quota units. Dry runs never construct it.
"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable, Optional, Protocol
from zoneinfo import ZoneInfo

from homelab import runs, selector

BRUSSELS = ZoneInfo('Europe/Brussels')
RETENTION_DAYS = 7
UPLOAD_UNITS = 1600   # videos.insert
LIST_UNITS = 1        # channels.list, playlistItems.list
STATS_UNITS = 1       # videos.list (statistics)
STATS_BATCH = 50
YOUTUBE_DAILY_UNITS = 10_000


@dataclass(frozen=True)
class UploadedVideo:
    youtube_id: str
    title: str
    published_at: datetime


@dataclass(frozen=True)
class VideoStats:
    views: int
    likes: int


class Uploader(Protocol):
    def upload(self, *, video_path: str, full_name: str, song_name: str, card_count: int) -> str:
        """Upload and return the YouTube video id."""
        ...

    def recent_uploads(self, since: datetime) -> list:
        """Uploads on the channel published at or after `since` (list of UploadedVideo)."""
        ...

    def video_stats(self, ids: list) -> dict:
        """Statistics per YouTube id (dict of VideoStats), batched by the implementation."""
        ...


class NoopUploader:
    """Dry-run uploader. The pipeline must never call it outside live mode."""

    def upload(self, *, video_path: str, full_name: str, song_name: str, card_count: int) -> str:
        raise AssertionError('upload attempted in dry-run')

    def recent_uploads(self, since: datetime) -> list:
        raise AssertionError('YouTube listing attempted in dry-run')

    def video_stats(self, ids: list) -> dict:
        raise AssertionError('YouTube stats attempted in dry-run')


def _record_call(conn, endpoint: str, units: int, run_id: Optional[int]) -> int:
    with conn.transaction():
        row = conn.execute(
            "insert into api_calls (provider, endpoint, units, run_id) "
            "values ('youtube', %s, %s, %s) returning id", (endpoint, units, run_id)).fetchone()
    return row['id']


def _complete_call(conn, call_id: int, status_code: Optional[int], ok: bool) -> None:
    with conn.transaction():
        conn.execute("update api_calls set status_code = %s, ok = %s where id = %s",
                     (status_code, ok, call_id))


class YouTubeUploader:
    """Live uploader. `client_factory` builds the existing UploadContentYouTube; it is
    injected so the wrapper can be tested without Google credentials."""

    def __init__(self, conn, run_id: Optional[int] = None,
                 client_factory: Optional[Callable] = None):
        self._conn = conn
        self._run_id = run_id
        if client_factory is None:
            from app.UploadContent import UploadContentYouTube  # deferred: heavy Google deps
            client_factory = UploadContentYouTube
        self._factory = client_factory

    def upload(self, *, video_path: str, full_name: str, song_name: str, card_count: int) -> str:
        call = _record_call(self._conn, 'videos.insert', UPLOAD_UNITS, self._run_id)
        ok = False
        try:
            client = self._factory(video_path=video_path, set_expansion=full_name,
                                   artist_song=song_name, card_count=card_count)
            result = client.upload_to_yt()
            youtube_id = result['id']
            ok = True
            return youtube_id
        finally:
            _complete_call(self._conn, call, None, ok)

    def _service(self):
        return self._factory().authenticate_youtube()

    def video_stats(self, ids: list) -> dict:
        stats = {}
        for start in range(0, len(ids), STATS_BATCH):
            batch = ids[start:start + STATS_BATCH]
            call = _record_call(self._conn, 'videos.list', STATS_UNITS, self._run_id)
            ok = False
            try:
                response = self._service().videos().list(
                    part='statistics', id=','.join(batch)).execute()
                ok = True
            finally:
                _complete_call(self._conn, call, None, ok)
            for item in response.get('items', []):
                figures = item.get('statistics', {})
                stats[item['id']] = VideoStats(views=int(figures.get('viewCount', 0)),
                                               likes=int(figures.get('likeCount', 0)))
        return stats

    def recent_uploads(self, since: datetime) -> list:
        call = _record_call(self._conn, 'channels.list', LIST_UNITS, self._run_id)
        ok = False
        try:
            youtube = self._service()
            channels = youtube.channels().list(part='contentDetails', mine=True).execute()
            uploads_playlist = channels['items'][0]['contentDetails']['relatedPlaylists']['uploads']
            ok = True
        finally:
            _complete_call(self._conn, call, None, ok)

        call = _record_call(self._conn, 'playlistItems.list', LIST_UNITS, self._run_id)
        ok = False
        try:
            items = youtube.playlistItems().list(
                part='snippet,contentDetails', playlistId=uploads_playlist, maxResults=25
            ).execute().get('items', [])
            ok = True
        finally:
            _complete_call(self._conn, call, None, ok)

        found = []
        for item in items:
            published = datetime.fromisoformat(item['snippet']['publishedAt'].replace('Z', '+00:00'))
            if published >= since:
                found.append(UploadedVideo(youtube_id=item['contentDetails']['videoId'],
                                           title=item['snippet']['title'], published_at=published))
        return found


def title_matches(title: str, full_name: str, card_count: int, published_at: datetime) -> bool:
    """Match the title the existing uploader builds: 'Top N Most Expensive <set> Cards (Month YYYY)'."""
    month = published_at.astimezone(BRUSSELS).strftime('%B %Y')
    return (title.startswith(f'Top {card_count} Most Expensive ')
            and title.endswith(f' Cards ({month})')
            and full_name[:40] in title)


def mark_orphans_uncertain(conn) -> None:
    """Crash recovery at worker start: an upload that was in flight when the worker died
    is uncertain. Its run becomes uncertain too; nothing re-uploads it automatically."""
    with conn.transaction():
        conn.execute(
            "update videos v set state = 'uncertain' from runs r "
            "where v.run_id = r.id and v.state = 'uploading' and r.status = 'running'")
        conn.execute(
            "update runs set status = 'uncertain', finished_at = now(), "
            "error = 'worker stopped during upload' "
            "where status = 'running' and id in (select run_id from videos where state = 'uncertain')")


def reconcile_uncertain(conn, uploader: Uploader, clock, video_id: int) -> str:
    """Look for the upload of an uncertain video among recent channel uploads.
    Found: the video is confirmed. Not found: it stays uncertain for a human to decide."""
    video = conn.execute("select * from videos where id = %s", (video_id,)).fetchone()
    run = runs.run_detail(conn, video['run_id']).run
    ctx = run.context
    since = (run.started_at or clock.now()) - timedelta(hours=1)
    for upload in uploader.recent_uploads(since):
        if not title_matches(upload.title, ctx['full_name'], ctx['card_count'], upload.published_at):
            continue
        with conn.transaction():
            conn.execute(
                "update videos set state = 'confirmed', youtube_id = %s, url = %s, "
                "published_at = %s, counts_toward_coverage = %s, delete_after = %s where id = %s",
                (upload.youtube_id, f'https://youtu.be/{upload.youtube_id}', upload.published_at,
                 bool(ctx.get('counts_toward_coverage')),
                 retention_date(clock), video_id))
        if ctx.get('queue_entry_id') is not None:
            selector.mark_published(conn, ctx['queue_entry_id'])
        runs.finish_run(conn, run.id, 'succeeded')
        return 'confirmed'
    return 'not_found'


def retention_date(clock) -> date:
    return clock.now().astimezone(BRUSSELS).date() + timedelta(days=RETENTION_DAYS)


def refresh_stats(conn, uploader: Uploader, clock) -> int:
    """Write one stats row per confirmed video per Brussels day. Idempotent within a day."""
    rows = conn.execute(
        "select id, youtube_id from videos where state = 'confirmed' and youtube_id is not null "
        "order by id").fetchall()
    if not rows:
        return 0
    stats = uploader.video_stats([r['youtube_id'] for r in rows])
    today = clock.now().astimezone(BRUSSELS).date()
    written = 0
    with conn.transaction():
        for row in rows:
            figures = stats.get(row['youtube_id'])
            if figures is None:
                continue
            written += conn.execute(
                "insert into video_stats (video_id, fetched_on, views, likes) values (%s, %s, %s, %s) "
                "on conflict (video_id, fetched_on) do nothing",
                (row['id'], today, figures.views, figures.likes)).rowcount
    return written


def youtube_units_today(conn, clock) -> int:
    """YouTube quota units spent since Brussels midnight."""
    local_midnight = clock.now().astimezone(BRUSSELS).replace(hour=0, minute=0, second=0, microsecond=0)
    row = conn.execute(
        "select coalesce(sum(units), 0) as units from api_calls "
        "where provider = 'youtube' and ts >= %s", (local_midnight,)).fetchone()
    return int(row['units'])
