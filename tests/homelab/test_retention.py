from datetime import date, timedelta
from pathlib import Path

import pytest
from psycopg.types.json import Jsonb

from homelab import retention, runs

pytestmark = pytest.mark.usefixtures('db')


def _run(db, status='succeeded'):
    run_id = runs.create_run(db, kind='set', subject_id=230, trigger='manual', dry_run=False)
    db.execute("update runs set status = %s, finished_at = now() where id = %s", (status, run_id))
    return run_id


def _video(db, run_id, state, delete_after, file_path):
    return db.execute(
        "insert into videos (run_id, kind, subject_id, state, file_path, counts_toward_coverage, "
        "delete_after) values (%s, 'set', 230, %s, %s, true, %s) returning id",
        (run_id, state, str(file_path), delete_after)).fetchone()['id']


def test_video_file_is_removed_only_after_delete_after(db, clock, tmp_path):
    run_id = _run(db)
    today = clock.now().date()
    due = tmp_path / 'due.mp4'
    due.write_bytes(b'x')
    keep = tmp_path / 'keep.mp4'
    keep.write_bytes(b'x')
    due_id = _video(db, run_id, 'confirmed', today - timedelta(days=1), due)
    keep_id = _video(db, run_id, 'confirmed', today + timedelta(days=1), keep)

    report = retention.prune(db, clock, tmp_path)

    assert report.videos_deleted == 1
    assert not due.exists() and keep.exists()
    assert db.execute("select file_path from videos where id = %s", (due_id,)).fetchone()['file_path'] is None
    assert db.execute("select file_path from videos where id = %s", (keep_id,)).fetchone()['file_path'] == str(keep)


def test_uncertain_video_keeps_its_file_regardless_of_age(db, clock, tmp_path):
    run_id = _run(db, status='uncertain')
    kept = tmp_path / 'uncertain.mp4'
    kept.write_bytes(b'x')
    _video(db, run_id, 'uncertain', clock.now().date() - timedelta(days=400), kept)

    retention.prune(db, clock, tmp_path)

    assert kept.exists()


def test_payloads_older_than_thirty_days_are_deleted(db, clock, tmp_path):
    old_run = _run(db)
    new_run = _run(db)
    db.execute("insert into run_card_payloads (run_id, payload, created_at) values (%s, %s, %s)",
               (old_run, Jsonb({'data': []}), clock.now() - timedelta(days=31)))
    db.execute("insert into run_card_payloads (run_id, payload, created_at) values (%s, %s, %s)",
               (new_run, Jsonb({'data': []}), clock.now() - timedelta(days=29)))

    report = retention.prune(db, clock, tmp_path)

    assert report.payloads_deleted == 1
    remaining = db.execute("select run_id from run_card_payloads").fetchall()
    assert [r['run_id'] for r in remaining] == [new_run]


def test_images_of_old_finished_runs_are_removed(db, clock, tmp_path):
    old_run = _run(db)
    db.execute("update runs set finished_at = %s where id = %s",
               (clock.now() - timedelta(days=31), old_run))
    images = tmp_path / 'images' / str(old_run)
    images.mkdir(parents=True)
    (images / 'card.png').write_bytes(b'x')

    retention.prune(db, clock, tmp_path)

    assert not images.exists()
