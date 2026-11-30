from datetime import date, timedelta
from pathlib import Path

import pytest
from psycopg.types.json import Jsonb

from homelab import retention, runs
from homelab.config import Settings
from homelab.web.app import create_app
from fastapi.testclient import TestClient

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


def _editorial_draft(db, tmp_path, state, versions=1, dry_run=False):
    db.execute("insert into expansions(id,name) values (230,'Sample expansion') on conflict do nothing")
    draft = db.execute("insert into drafts(expansion_id,dry_run,state) values (230,%s,%s) returning id",
                       (dry_run, state)).fetchone()['id']
    folder = tmp_path / 'videos'
    folder.mkdir(exist_ok=True)
    editions = []
    for index in range(versions):
        run = _run(db)
        path = folder / f'{run}.mp4'
        path.write_bytes(b'local review file')
        version = db.execute(
            "insert into draft_versions(draft_id,render_run_id,video_path,title,description) "
            "values (%s,%s,%s,%s,'description') returning id", (draft, run, str(path), f'Title {index}')
        ).fetchone()['id']
        runs.set_context(db, run, draft_id=draft, version_id=version, song_name='Local_Loop', card_count=20)
        editions.append((version, path))
    db.execute("update drafts set current_version_id=%s where id=%s", (editions[-1][0], draft))
    return draft, editions


def test_pin_holds_every_version_and_release_cleans_rehearsals_and_published_editions(db, clock, connect, tmp_path):
    settings = Settings(database_url='', data_dir=tmp_path, dry_run=True, tcg_key='', tcg_host='',
                        timezone='Europe/Brussels')
    client = TestClient(create_app(settings=settings, connect=connect, clock=clock))
    draft, editions = _editorial_draft(db, tmp_path, 'ready', versions=2)
    preview, preview_editions = _editorial_draft(db, tmp_path, 'ready', dry_run=True)
    retention.close_draft(db, draft, 'published', clock)
    retention.close_draft(db, preview, 'rehearsed', clock)
    current, path = editions[-1]
    video = _video(db, _run(db), 'confirmed', retention.retention_date(clock), path)
    db.execute("update videos set version_id=%s, published_at=%s, youtube_id='EXAMPLE', "
               "url='https://youtu.be/EXAMPLE' where id=%s", (current, clock.now(), video))
    page = client.get(f'/videos/drafts/{draft}')
    assert 'Cleanup after 2026-11-29' in page.text and 'Download MP4' in page.text
    assert client.post(f'/videos/drafts/{draft}/pin', data={'pinned': 'true'}).status_code == 200
    clock.advance(timedelta(days=8))
    retention.prune(db, clock, tmp_path)
    assert all(p.is_file() for _, p in editions)
    assert not preview_editions[0][1].exists()
    assert 'Pinned' in client.get(f'/videos/drafts/{draft}').text
    assert client.post(f'/videos/drafts/{draft}/pin', data={'pinned': 'false'}).status_code == 200
    retention.prune(db, clock, tmp_path)
    assert not any(p.exists() for _, p in editions)
    assert 'MP4 unavailable' in client.get(f'/videos/drafts/{draft}').text
    assert client.get(f'/videos/versions/{current}/media').status_code == 404
    page = client.get('/videos').text
    assert 'https://youtu.be/EXAMPLE' in page and 'Completed rehearsals' in page
    assert f'/videos/drafts/{draft}' not in page.split('<h2>Coverage by month</h2>')[0]
    assert retention.prune(db, clock, tmp_path).videos_deleted == 0


@pytest.mark.parametrize('state', ['ready', 'waiting', 'uploading', 'uncertain'])
def test_pending_version_survives_expiry_even_if_legacy_delivery_shares_its_file(db, clock, tmp_path, state):
    draft, editions = _editorial_draft(db, tmp_path, state)
    version, path = editions[0]
    past = clock.now().date() - timedelta(days=8)
    db.execute("update drafts set media_delete_after=%s where id=%s", (past, draft))
    _video(db, _run(db), 'confirmed', past, path)
    retention.prune(db, clock, tmp_path)
    assert path.read_bytes() == b'local review file'
    assert db.execute("select video_path from draft_versions where id=%s", (version,)).fetchone()['video_path']


def test_discarding_an_unused_edition_reclaims_only_its_file(db, clock, connect, tmp_path):
    settings = Settings(database_url='', data_dir=tmp_path, dry_run=True, tcg_key='', tcg_host='',
                        timezone='Europe/Brussels')
    client = TestClient(create_app(settings=settings, connect=connect, clock=clock))
    draft, ((old, old_file), (chosen, chosen_file)) = _editorial_draft(db, tmp_path, 'ready', 2)
    assert client.post(f'/videos/versions/{chosen}/discard').status_code == 409
    page = client.post(f'/videos/versions/{old}/discard')
    assert page.status_code == 200 and f'Version {old}</h2>' not in page.text
    assert not old_file.exists() and chosen_file.exists()
    assert client.post(f'/videos/drafts/{draft}/abandon').status_code == 200
    assert not chosen_file.exists()
