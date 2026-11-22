"""Retention: delete delivered MP4s, old raw card payloads and old run image folders.

Only confirmed videos lose their file. Uploading and uncertain videos keep theirs, since
they may still need reconciling or a human decision.
"""
import shutil
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from homelab.youtube_service import BRUSSELS

PAYLOAD_DAYS = 30
IMAGE_DAYS = 30


@dataclass(frozen=True)
class PruneReport:
    videos_deleted: int
    payloads_deleted: int
    image_folders_deleted: int


def prune(conn, clock, data_dir: Path) -> PruneReport:
    now = clock.now()
    today = now.astimezone(BRUSSELS).date()
    with conn.transaction():
        due = conn.execute(
            "select id, file_path from videos where state = 'confirmed' "
            "and file_path is not null and delete_after < %s", (today,)).fetchall()
        for row in due:
            path = Path(row['file_path'])
            if path.exists():
                path.unlink()
            conn.execute("update videos set file_path = null where id = %s", (row['id'],))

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
    return PruneReport(videos_deleted=len(due), payloads_deleted=payloads,
                       image_folders_deleted=folders)
