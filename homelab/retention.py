"""Remove expired local media while retaining the draft, attempts and delivery history."""
import shutil
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from zoneinfo import ZoneInfo

from homelab.media import media_path

BRUSSELS = ZoneInfo('Europe/Brussels')
RETENTION_DAYS = 7
PAYLOAD_DAYS = 30
IMAGE_DAYS = 30


@dataclass(frozen=True)
class PruneReport:
    videos_deleted: int
    payloads_deleted: int
    image_folders_deleted: int


def retention_date(clock) -> date:
    return clock.now().astimezone(BRUSSELS).date() + timedelta(days=RETENTION_DAYS)


def close_draft(conn, draft_id, state, clock):
    """Publish or finish rehearsing a draft and date all of its editions for cleanup."""
    if state not in ('published', 'rehearsed'):
        raise ValueError('A draft must be published or rehearsed to schedule media cleanup')
    conn.execute("update drafts set state=%s, media_delete_after=%s where id=%s",
                 (state, retention_date(clock), draft_id))


def _unlink_unused(conn, filename, root):
    # Older retries can share an MP4. Forgetting one reference must preserve other owners.
    used = conn.execute("select 1 from draft_versions where video_path=%s union all "
                        "select 1 from videos where file_path=%s limit 1",
                        (filename, filename)).fetchone()
    if not used and media_path(filename, root) and Path(filename).suffix.lower() == '.mp4':
        Path(filename).unlink(missing_ok=True)


def remove_version_media(conn, version, data_dir):
    conn.execute("update draft_versions set video_path=null where id=%s", (version['id'],))
    conn.execute("update videos set file_path=null where version_id=%s and state='confirmed'",
                 (version['id'],))
    _unlink_unused(conn, version['video_path'], data_dir / 'videos')


def prune(conn, clock, data_dir: Path) -> PruneReport:
    now = clock.now()
    today = now.astimezone(BRUSSELS).date()
    with conn.transaction():
        # Draft commands lock the same row before deciding which version can be submitted.
        due = conn.execute(
            "select v.id, v.video_path from draft_versions v join drafts d on d.id=v.draft_id "
            "where v.video_path is not null and (v.discarded or "
            "(d.state in ('published','rehearsed') and not d.pinned and d.media_delete_after < %s)) "
            "and not exists (select 1 from videos y where y.version_id=v.id "
            "and y.state in ('uploading','uncertain')) "
            "and not (v.id = d.current_version_id and d.state in ('waiting','uploading','uncertain')) "
            "order by d.id,v.id for update of d,v", (today,)).fetchall()
        for version in due:
            remove_version_media(conn, version, data_dir)
        legacy = conn.execute(
            "update videos set file_path=null from (select id,file_path as path from videos "
            "where version_id is null and state='confirmed' and file_path is not null "
            "and delete_after < %s for update) as due where videos.id=due.id returning due.path",
            (today,)).fetchall()
        for video in legacy:
            _unlink_unused(conn, video['path'], data_dir)

        payloads = conn.execute(
            "delete from run_card_payloads where created_at < %s",
            (now - timedelta(days=PAYLOAD_DAYS),)).rowcount

        old_runs = conn.execute(
            "select id from runs where finished_at is not null and finished_at < %s",
            (now - timedelta(days=IMAGE_DAYS),)).fetchall()
    folders = 0
    for row in old_runs:
        folder = Path(data_dir) / 'images' / str(row['id'])
        if folder.exists():
            shutil.rmtree(folder, ignore_errors=True)
            folders += 1
    return PruneReport(videos_deleted=len(due) + len(legacy), payloads_deleted=payloads,
                       image_folders_deleted=folders)
