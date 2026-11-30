"""YouTube side of the pipeline: upload, recent-upload lookup, reconcile and crash recovery.

The pipeline depends only on the Uploader protocol. The live uploader wraps the
existing app/UploadContent.UploadContentYouTube and records every YouTube call in
api_calls with its quota units. Dry runs never construct it.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional, Protocol

from app.upload_metadata import proposed_text
from homelab import runs
from homelab.retention import BRUSSELS, close_draft, retention_date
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
    description: Optional[str] = None


@dataclass(frozen=True)
class VideoStats:
    views: int
    likes: int


class Uploader(Protocol):
    def upload(self, *, video_path: str, title: str, description: str) -> str:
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

    def upload(self, *, video_path: str, title: str, description: str) -> str:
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

    def upload(self, *, video_path: str, title: str | None = None, description: str | None = None,
               full_name: str = '', song_name: str = '', card_count: int = 15) -> str:
        call = _record_call(self._conn, 'videos.insert', UPLOAD_UNITS, self._run_id)
        ok = False
        try:
            text = {} if title is None and description is None else dict(title=title, description=description)
            client = self._factory(video_path=video_path, set_expansion=full_name,
                                   artist_song=song_name, card_count=card_count, **text)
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

        found = []
        page_token = None
        while True:
            call = _record_call(self._conn, 'playlistItems.list', LIST_UNITS, self._run_id)
            ok = False
            try:
                page = youtube.playlistItems().list(
                    part='snippet,contentDetails', playlistId=uploads_playlist,
                    maxResults=50, pageToken=page_token).execute()
                ok = True
            finally:
                _complete_call(self._conn, call, None, ok)
            for item in page.get('items', []):
                snippet = item['snippet']
                added = datetime.fromisoformat(snippet['publishedAt'].replace('Z', '+00:00'))
                if added < since:
                    return found  # the channel uploads playlist is newest first by addition
                details = item['contentDetails']
                published = datetime.fromisoformat(
                    details.get('videoPublishedAt', snippet['publishedAt']).replace('Z', '+00:00'))
                if published >= since:
                    found.append(UploadedVideo(youtube_id=details['videoId'], title=snippet['title'],
                                               description=snippet.get('description', ''),
                                               published_at=published))
            page_token = page.get('nextPageToken')
            if not page_token:
                return found


def title_matches(title: str, full_name: str, card_count: int, published_at: datetime) -> bool:
    """Compare exact legacy titles, including the older hashtag suffix and long-name truncation."""
    for zone in (BRUSSELS, timezone.utc):
        local = published_at.astimezone(zone).replace(tzinfo=None)
        bounded, _ = proposed_text(full_name, '', card_count, local)
        original = f'Top {card_count} Most Expensive {full_name} Cards ({local:%B %Y}) #pokemon #tcg #shorts'
        if title in (bounded, original):
            return True
    return False


def mark_upload_uncertain(conn, video_id: int, reason: str) -> None:
    with conn.transaction():
        video = conn.execute(
            "update videos set state = 'uncertain' where id = %s and state = 'uploading' "
            "returning run_id, version_id", (video_id,)).fetchone()
        if video is None:
            return
        conn.execute("update drafts d set state='uncertain' from draft_versions v "
                     "where v.id=%s and d.id=v.draft_id", (video['version_id'],))
        conn.execute("update run_stages set status = 'failed', finished_at = now(), "
                     "error_class = 'youtube' where run_id = %s and status = 'running' "
                     "and name in ('upload', 'confirm')", (video['run_id'],))
        runs.finish_run(conn, video['run_id'], 'uncertain', error=reason)


def mark_orphans_uncertain(conn) -> None:
    """Any interrupted provider call requires reconciliation before delivery can be confirmed."""
    for video in conn.execute("select id from videos where state = 'uploading'").fetchall():
        mark_upload_uncertain(conn, video['id'], 'worker stopped during upload')


def confirm_video(conn, video_id: int, youtube_id: str, published_at: datetime, clock) -> None:
    """Commit delivery, cycle coverage, the draft and the run as one operation."""
    with conn.transaction():
        video = conn.execute(
            "select v.run_id, dv.draft_id, v.state, r.context from videos v "
            "join runs r on r.id = v.run_id left join draft_versions dv on dv.id = v.version_id "
            "where v.id = %s for update of v",
            (video_id,)).fetchone()
        if video['state'] == 'confirmed':
            return
        ctx = video['context']
        entry_id = ctx.get('queue_entry_id')
        counts = False
        if entry_id is not None and ctx.get('counts_toward_coverage', True):
            # History resolution can account for this set while YouTube is in flight.
            counts = bool(conn.execute(
                "update queue_entries q set state='published' from cycles c "
                "where q.id=%s and q.state='held' and c.id=q.cycle_id and c.closed_at is null "
                "returning q.id", (entry_id,)).fetchone())
        conn.execute(
            "update videos set state = 'confirmed', youtube_id = %s, url = %s, published_at = %s, "
            "counts_toward_coverage = %s, delete_after = %s where id = %s",
            (youtube_id, f'https://youtu.be/{youtube_id}', published_at, counts,
             retention_date(clock), video_id))
        if video['draft_id'] is not None:
            close_draft(conn, video['draft_id'], 'published', clock)
        runs.finish_run(conn, video['run_id'], 'succeeded')


def _submitted_since(attempt, clock):
    submitted = attempt['context'].get('submitted_at')
    if submitted:
        # YouTube timestamps have second resolution.
        return datetime.fromisoformat(submitted).replace(microsecond=0)
    return (attempt['started_at'] or clock.now()) - timedelta(hours=1)


def _matches_attempt(upload, ctx):
    if 'title' in ctx:
        return upload.title == ctx['title'] and upload.description == ctx.get('description')
    # Historical runs predate the immutable metadata snapshot.
    return bool(ctx.get('full_name') and ctx.get('card_count') and
                title_matches(upload.title, ctx['full_name'], ctx['card_count'], upload.published_at))


def reconcile_uncertain(conn, uploader: Uploader, clock, video_id: int) -> str:
    attempt_query = ("select v.id, v.state, r.context, r.started_at from videos v "
                     "join runs r on r.id = v.run_id ")
    video = conn.execute(attempt_query + "where v.id = %s", (video_id,)).fetchone()
    if video is None or video['state'] == 'uploading':
        raise ValueError('Only an uncertain delivery can be reconciled')
    if video['state'] == 'confirmed':
        return 'confirmed'
    since = _submitted_since(video, clock)
    candidates = {u.youtube_id: u for u in uploader.recent_uploads(since)
                  if u.published_at >= since and _matches_attempt(u, video['context'])}
    if not candidates:
        return 'not_found'
    with conn.transaction():
        claimed = conn.execute(
            "select youtube_id from videos where state = 'confirmed' and id <> %s "
            "and youtube_id = any(%s)", (video_id, list(candidates))).fetchall()
        for row in claimed:
            candidates.pop(row['youtube_id'], None)
        if not candidates:
            return 'not_found'
        if len(candidates) > 1:
            return 'ambiguous'
        upload = next(iter(candidates.values()))
        other_attempts = conn.execute(attempt_query + "where v.state in ('uploading','uncertain') "
                                      "and v.id <> %s", (video_id,)).fetchall()
        if any(upload.published_at >= _submitted_since(other, clock) and
               _matches_attempt(upload, other['context']) for other in other_attempts):
            return 'ambiguous'
        confirm_video(conn, video_id, upload.youtube_id, upload.published_at, clock)
    return 'confirmed'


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
