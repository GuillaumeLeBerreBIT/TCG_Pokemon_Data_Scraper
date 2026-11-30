import random
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import pytest

from homelab import runs, scheduler, selector
from homelab.catalog import sync_catalog
from homelab.config import Settings
from homelab.pipeline import PipelineDeps, default_renderer
from homelab.tcg_client import RecordedTCGClient
from homelab.youtube_service import NoopUploader

pytestmark = pytest.mark.usefixtures('db')

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'tcg_api'
SLOTS = [time(11), time(14), time(17), time(20), time(22)]
UTC = timezone.utc


def _utc(*args):
    return datetime(*args, tzinfo=UTC)


def _deps(db, clock, tmp_path, dry_run=True):
    settings = Settings(database_url='', data_dir=tmp_path, dry_run=dry_run, tcg_key='k',
                        tcg_host='h', timezone='Europe/Brussels')
    return PipelineDeps(conn=db, clock=clock, settings=settings,
                        tcg=RecordedTCGClient(FIXTURES), uploader=NoopUploader(),
                        renderer=default_renderer(settings), rng=random.Random(1))


def test_slot_fires_once_when_crossed(clock):
    # 20:00 Brussels on 2026-11-22 (CET, UTC+1) is 19:00Z.
    assert scheduler.due_slot(_utc(2026, 11, 22, 19, 0, 30), _utc(2026, 11, 22, 18, 59), SLOTS) \
        == _utc(2026, 11, 22, 19, 0)
    assert scheduler.due_slot(_utc(2026, 11, 22, 19, 1), _utc(2026, 11, 22, 19, 0, 30), SLOTS) is None


def test_slot_across_dst_change_maps_to_the_right_instant():
    # Brussels switches to CEST on 2027-03-28: 20:00 local is 19:00Z before, 18:00Z after.
    before = scheduler.due_slot(_utc(2027, 3, 27, 19, 0, 30), _utc(2027, 3, 27, 18, 59), SLOTS)
    after = scheduler.due_slot(_utc(2027, 3, 28, 18, 0, 30), _utc(2027, 3, 28, 17, 59), SLOTS)
    assert before == _utc(2027, 3, 27, 19, 0)
    assert after == _utc(2027, 3, 28, 18, 0)


def test_missed_slots_fire_only_the_latest(clock):
    # Window (11:30 local, 18:00 local]: the 14:00 slot is missed, the 17:00 one is the latest due.
    due = scheduler.due_slot(_utc(2026, 11, 22, 17, 0), _utc(2026, 11, 22, 10, 30), SLOTS)
    assert due == _utc(2026, 11, 22, 16, 0)


def test_slot_while_run_active_is_skipped_not_queued(db, clock, tmp_path):
    run_id = runs.create_run(db, kind='set', subject_id=None, trigger='schedule', dry_run=True)
    runs.claim_next_run(db, clock)  # a run is now running
    before = db.execute("select count(*) as n from runs").fetchone()['n']

    scheduler.on_tick(_deps(db, clock, tmp_path), last_checked=_utc(2026, 11, 22, 18, 59),
                      now=_utc(2026, 11, 22, 19, 0, 30))

    assert db.execute("select count(*) as n from runs").fetchone()['n'] == before + 1
    new = db.execute("select status from runs order by id desc limit 1").fetchone()
    assert new['status'] == 'skipped'
    assert db.execute("select count(*) as n from runs where status = 'queued'").fetchone()['n'] == 0
    assert db.execute("select status from runs where id = %s", (run_id,)).fetchone()['status'] == 'running'


def _failed_scheduled_run(db, clock, attempt):
    """A failed scheduled run whose queue entry is still held (the retry policy's input)."""
    sync_catalog(db, RecordedTCGClient(FIXTURES), clock)
    entry = selector.pick_next(db, clock, random.Random(1))
    run_id = runs.create_run(db, kind='set', subject_id=None, trigger='schedule', dry_run=False,
                             attempt=attempt)
    runs.set_context(db, run_id, expansion_id=entry.subject_id, expansion_name='X',
                     queue_entry_id=entry.id)
    runs.claim_next_run(db, clock)
    runs.finish_run(db, run_id, 'failed', error='render: boom')
    return run_id, entry


def test_failed_first_attempt_creates_retry_with_parent(db, clock, tmp_path):
    failed_id, entry = _failed_scheduled_run(db, clock, attempt=1)
    scheduler.on_tick(_deps(db, clock, tmp_path), last_checked=_utc(2026, 11, 22, 18, 59),
                      now=_utc(2026, 11, 22, 19, 0, 30))
    retry = db.execute("select * from runs where parent_run_id = %s", (failed_id,)).fetchone()
    assert retry is not None
    assert retry['attempt'] == 2 and retry['status'] == 'queued'
    assert retry['queue_entry_id'] == entry.id


def test_third_failure_releases_entry_to_head_of_queue(db, clock, tmp_path):
    failed_id, entry = _failed_scheduled_run(db, clock, attempt=3)
    scheduler.on_tick(_deps(db, clock, tmp_path), last_checked=_utc(2026, 11, 22, 18, 59),
                      now=_utc(2026, 11, 22, 19, 0, 30))
    state = db.execute("select state from queue_entries where id = %s", (entry.id,)).fetchone()
    assert state['state'] == 'queued'
    assert selector.pick_next(db, clock, random.Random(1)).id == entry.id


def test_stale_catalog_enqueues_exactly_one_sync(db, clock, tmp_path):
    deps = _deps(db, clock, tmp_path, dry_run=False)
    scheduler.on_tick(deps, last_checked=_utc(2026, 11, 22, 18, 59), now=_utc(2026, 11, 22, 19, 0, 30))
    scheduler.on_tick(deps, last_checked=_utc(2026, 11, 22, 19, 0, 30), now=_utc(2026, 11, 22, 19, 1))
    count = db.execute("select count(*) as n from runs where kind = 'catalog_sync'").fetchone()['n']
    assert count == 1


@pytest.fixture
def schedule_client(db, connect, clock, tmp_path):
    from fastapi.testclient import TestClient
    from homelab.web.app import create_app
    settings = _deps(db, clock, tmp_path).settings
    return TestClient(create_app(settings=settings, connect=connect, clock=clock))


def _split(client, **overrides):
    # The test clock starts at 13:00 Brussels on Sunday, 22 November.
    form = {'mode': 'split', 'policy': 'review', 'windows': '22:00-06:00',
            'render_days': [6], 'upload_days': [6], 'target': 2, 'upload_slots': '13:05, 13:10',
            'pipeline_slots': '11:00'}
    response = client.post('/schedule/rules', data={**form, **overrides})
    assert response.status_code == 200, response.text
    return response.text


def _ready_version(db, tmp_path, expansion_id, name, *, approved=True):
    db.execute("insert into expansions(id,name) values (%s,%s)", (expansion_id, name))
    draft = db.execute("insert into drafts(expansion_id,dry_run,state) values (%s,true,'ready') "
                       "returning id", (expansion_id,)).fetchone()['id']
    run = runs.create_run(db, kind='render', subject_id=expansion_id, dry_run=True,
                          trigger='manual', status='succeeded')
    path = tmp_path / f'{run}.mp4'
    path.write_bytes(name.encode())
    runs.set_context(db, run, draft_id=draft, full_name=name, expansion_name=name,
                     card_count=7, song_name='test track')
    version = db.execute("insert into draft_versions(draft_id,render_run_id,video_path,title,"
                         "description,approved) values (%s,%s,%s,%s,'text',%s) returning id",
                         (draft, run, str(path), name, approved)).fetchone()['id']
    db.execute("update drafts set current_version_id=%s where id=%s", (version,draft))
    return version


def test_seven_day_assignment_replace_skip_and_worker_handoff(db, schedule_client, clock, tmp_path):
    from homelab import drafts
    from homelab.pipeline import execute_run

    first = _ready_version(db, tmp_path, 230, 'First')
    second = _ready_version(db, tmp_path, 231, 'Second')
    _ready_version(db, tmp_path, 232, 'Needs review', approved=False)
    page = _split(schedule_client)
    assert 'Retention' in page and 'Sunday 22 November' in page and 'Saturday 28 November' in page
    assert 'Needs review' not in page
    slots = db.execute("select * from schedule_occurrences where kind='upload' order by starts_at").fetchall()
    assert [s['version_id'] for s in slots] == [first, second]
    replaced = schedule_client.post(f"/schedule/occurrences/{slots[0]['id']}",
                                    data={'action':'replace','version_id':second})
    assert replaced.status_code == 200
    schedule_client.post(f"/schedule/occurrences/{slots[1]['id']}", data={'action':'skip'})
    since = clock.now()
    clock.advance(timedelta(minutes=5,seconds=10))
    deps = _deps(db, clock, tmp_path)
    scheduler.on_tick(deps, since)
    upload = runs.claim_next_run(db, clock)
    assert upload.kind == 'upload' and upload.context['version_id'] == second
    assert Path(upload.context['video_path']).read_bytes() == b'Second'
    assert drafts.enqueue_upload(db, second) == upload.id
    execute_run(deps, upload)
    assert runs.run_detail(db, upload.id).run.status == 'succeeded'
    clock.advance(timedelta(minutes=5))
    scheduler.on_tick(deps, since)
    assert db.execute("select count(*) n from runs where kind='upload'").fetchone()['n'] == 1
    assert 'Skipped by operator' in schedule_client.get('/schedule').text


def test_unapproved_empty_paused_and_missed_slots_are_explained(db, schedule_client, clock, tmp_path):
    _ready_version(db, tmp_path, 230, 'Hold', approved=False)
    _split(schedule_client, upload_slots='13:01,13:02,13:03,13:04')
    deps = _deps(db, clock, tmp_path)
    since = clock.now()
    clock.advance(timedelta(minutes=1))
    scheduler.on_tick(deps, since)
    assert 'No approved draft ready' in schedule_client.get('/schedule').text
    schedule_client.post('/schedule/controls/uploads_paused', data={'paused':'true'})
    clock.advance(timedelta(minutes=1))
    scheduler.on_tick(deps, since)
    assert "Uploads paused" in schedule_client.get('/schedule').text
    schedule_client.post('/schedule/controls/uploads_paused', data={'paused':'false'})
    run = runs.create_run(db, kind='render', subject_id=None, dry_run=True, trigger='manual')
    assert runs.claim_next_run(db, clock).id == run
    clock.advance(timedelta(minutes=3))
    scheduler.on_tick(deps, since)
    assert 'Missed while worker was busy' in schedule_client.get('/schedule').text
    assert db.execute("select count(*) n from runs where kind='upload'").fetchone()['n'] == 0


def test_overnight_target_counts_pending_jobs_across_ticks(db, schedule_client, clock, tmp_path):
    deps = _deps(db, clock, tmp_path)
    _split(schedule_client, target=1)
    before = clock.now()
    clock.advance(timedelta(hours=12))  # Monday 01:00, in Sunday's overnight window
    schedule_client.post('/schedule/controls/renders_paused', data={'paused':'true'})
    scheduler.on_tick(deps, before)
    assert 'Scheduled renders paused' in schedule_client.get('/schedule').text
    schedule_client.post('/schedule/controls/renders_paused', data={'paused':'false'})
    scheduler.on_tick(deps, before)
    scheduler.on_tick(deps, before)
    queued = db.execute("select id from runs where kind='render'").fetchall()
    assert len(queued) == 1
    assert runs.claim_next_run(db, clock).id == queued[0]['id']
    scheduler.on_tick(deps, before)
    assert db.execute("select count(*) n from runs where kind='render'").fetchone()['n'] == 1
    runs.finish_run(db, queued[0]['id'], 'succeeded')
    _ready_version(db, tmp_path, 230, 'Ready')
    scheduler.on_tick(deps, before)
    assert db.execute("select count(*) n from runs where trigger='schedule' and kind='render'").fetchone()['n'] == 1
    assert 'Draft target reserved or reached' in schedule_client.get('/schedule').text


def test_split_slot_handles_both_brussels_clock_changes(db, schedule_client, clock, tmp_path):
    _split(schedule_client, upload_slots='02:30', windows='08:00-09:00')
    deps = _deps(db, clock, tmp_path)
    # 02:30 never occurs on the spring transition date.
    clock.advance(_utc(2027,3,28,1,30) - clock.now())
    scheduler.on_tick(deps, clock.now() - timedelta(minutes=1))
    assert '02:30</strong> · Upload' not in schedule_client.get('/schedule').text
    # In autumn the first 02:30 occurrence is the requested start. A second tick
    # through the repeated hour must not publish the same wall-clock slot twice.
    clock.advance(_utc(2027,10,31,0,30) - clock.now())
    scheduler.on_tick(deps, clock.now() - timedelta(seconds=15))
    clock.advance(timedelta(hours=1))
    scheduler.on_tick(deps, clock.now() - timedelta(seconds=15))
    rows = db.execute("select starts_at,status from schedule_occurrences where kind='upload' "
                      "and (starts_at at time zone 'Europe/Brussels')::date='2027-10-31'").fetchall()
    assert rows == [{'starts_at': _utc(2027,10,31,0,30),'status':'skipped'}]


def test_scheduled_retry_preserves_draft_and_explicit_selection(db, clock, tmp_path, schedule_client):
    failed, entry = _failed_scheduled_run(db, clock, attempt=1)
    db.execute("update runs set subject_id=%s where id=%s", (entry.subject_id, failed))
    draft = db.execute("insert into drafts(expansion_id,queue_entry_id,dry_run,state) "
                       "values (%s,%s,false,'preparing') returning id",
                       (entry.subject_id, entry.id)).fetchone()['id']
    runs.set_context(db, failed, draft_id=draft, cards={'Recorded': {'marketPrice': 3}})
    scheduler.on_tick(_deps(db, clock, tmp_path), _utc(2026,11,22,18,59),
                      _utc(2026,11,22,19,0,30))
    retry = db.execute("select * from runs where parent_run_id=%s", (failed,)).fetchone()
    assert retry['subject_id'] == entry.subject_id and retry['context']['draft_id'] == draft
    assert retry['context']['cards'] == {'Recorded': {'marketPrice': 3}}
    assert db.execute("select state from drafts where id=%s", (draft,)).fetchone()['state'] == 'rendering'
    response = schedule_client.post(f'/runs/{failed}/retry', follow_redirects=False)
    assert response.status_code == 303 and response.headers['location'] == f"/runs/{retry['id']}"


def test_exhaustion_keeps_pending_drafts_reserved(db, clock, tmp_path):
    failed, entry = _failed_scheduled_run(db, clock, attempt=3)
    draft = db.execute("insert into drafts(expansion_id,queue_entry_id,dry_run,state) "
                       "values (%s,%s,false,'preparing') returning id",
                       (entry.subject_id, entry.id)).fetchone()['id']
    runs.set_context(db, failed, draft_id=draft)
    scheduler.on_tick(_deps(db, clock, tmp_path), _utc(2026,11,22,18,59),
                      _utc(2026,11,22,19,0,30))
    assert db.execute("select state from queue_entries where id=%s", (entry.id,)).fetchone()['state'] == 'held'
    assert not db.execute("select id from runs where parent_run_id=%s", (failed,)).fetchone()


def test_worker_resume_settles_elapsed_upload_without_a_tick(db, clock, tmp_path, schedule_client):
    _ready_version(db, tmp_path, 230, 'Reserved')
    _split(schedule_client)
    schedule_client.post('/schedule/controls/worker_paused', data={'paused':'true'})
    since = clock.now()
    clock.advance(timedelta(minutes=5,seconds=5))
    schedule_client.post('/schedule/controls/worker_paused', data={'paused':'false'})
    scheduler.on_tick(_deps(db, clock, tmp_path), since)
    assert 'Worker paused' in schedule_client.get('/schedule').text
    assert not db.execute("select id from runs where kind='upload'").fetchone()


def test_worker_pause_across_window_does_not_start_an_overnight_render_at_noon(db, clock, tmp_path, schedule_client):
    _split(schedule_client, windows='13:01-13:05')
    deps = _deps(db, clock, tmp_path)
    start = clock.now()
    clock.advance(timedelta(minutes=1))
    scheduler.on_tick(deps, start)
    render = db.execute("select id from runs where kind='render' and status='queued'").fetchone()
    assert render
    schedule_client.post('/schedule/controls/worker_paused', data={'paused':'true'})
    clock.advance(timedelta(hours=3))
    schedule_client.post('/schedule/controls/worker_paused', data={'paused':'false'})
    scheduler.on_tick(deps, start)
    assert runs.claim_next_run(db, clock) is None
    assert runs.run_detail(db, render['id']).run.error == 'Render window ended'


@pytest.mark.parametrize('mode,kind', [('split','upload'), ('pipeline','pipeline')])
def test_next_slot_excludes_operator_skip_in_both_modes(db, schedule_client, clock, mode, kind):
    from homelab.schedule import next_upload_slot
    _split(schedule_client, mode=mode, pipeline_slots='13:05,13:10')
    slot = db.execute("select id from schedule_occurrences where kind=%s order by starts_at limit 1",
                      (kind,)).fetchone()['id']
    schedule_client.post(f'/schedule/occurrences/{slot}', data={'action':'skip'})
    assert next_upload_slot(db, clock.now()) == clock.now() + timedelta(minutes=10)


def test_operator_can_schedule_an_earlier_version_without_double_booking_its_draft(db, clock, tmp_path, schedule_client):
    old = _ready_version(db, tmp_path, 230, 'First cut')
    source = db.execute("select * from draft_versions where id=%s", (old,)).fetchone()
    run = runs.create_run(db, kind='render', subject_id=230, dry_run=True, trigger='manual', status='succeeded')
    new = db.execute("insert into draft_versions(draft_id,render_run_id,video_path,title,description,approved) "
                     "values(%s,%s,%s,'Second cut','text',true) returning id",
                     (source['draft_id'],run,source['video_path'])).fetchone()['id']
    db.execute("update drafts set current_version_id=%s where id=%s", (new, source['draft_id']))
    _split(schedule_client)
    slots = db.execute("select * from schedule_occurrences where kind='upload' order by starts_at").fetchall()
    assert [s['version_id'] for s in slots] == [new, None]
    response = schedule_client.post(f"/schedule/occurrences/{slots[1]['id']}",
                                    data={'action':'replace','version_id':old})
    assert response.status_code == 200
    assert [s['version_id'] for s in db.execute("select version_id from schedule_occurrences "
                                                "where kind='upload' order by starts_at")] == [None, old]
    assert schedule_client.post(f"/schedule/occurrences/{slots[0]['id']}",
                                data={'action':'replace','version_id':new}).status_code == 409
    db.execute("update draft_versions set approved=false where id=%s", (old,))
    assert 'Assigned version needs review or replacement' in schedule_client.get('/schedule').text


def test_concurrent_manual_and_scheduled_claim_send_one_version(db, connect, schedule_client, clock, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    version = _ready_version(db, tmp_path, 230, 'Concurrent review')
    _split(schedule_client)
    before = clock.now()
    clock.advance(timedelta(minutes=5))
    start = Barrier(2)

    def manual():
        start.wait()
        return schedule_client.post(f'/videos/versions/{version}/upload', follow_redirects=False)

    def scheduled():
        with connect() as conn:
            start.wait()
            scheduler.on_tick(_deps(conn, clock, tmp_path), before)

    with ThreadPoolExecutor(2) as pool:
        response = pool.submit(manual)
        worker = pool.submit(scheduled)
        worker.result()
        assert response.result().status_code == 303
    uploads = db.execute("select id from runs where kind='upload'").fetchall()
    assert len(uploads) == 1
    assert db.execute("select run_id from schedule_occurrences where starts_at=%s and kind='upload'",
                      (clock.now(),)).fetchone()['run_id'] == uploads[0]['id']


def test_covered_set_needs_deliberate_assignment_and_does_not_fill_render_target(db, clock, tmp_path, schedule_client):
    version = _ready_version(db, tmp_path, 230, 'Covered')
    cycle = db.execute('insert into cycles default values returning id').fetchone()['id']
    db.execute("insert into queue_entries(cycle_id,subject_id,position,state) values (%s,230,1,'published')", (cycle,))
    _split(schedule_client, target=1)
    slots = db.execute("select * from schedule_occurrences where kind='upload' order by starts_at").fetchall()
    assert all(s['version_id'] is None for s in slots)
    assert schedule_client.post(f"/schedule/occurrences/{slots[0]['id']}",
                                data={'action':'replace','version_id':version}).status_code == 200
    before = clock.now()
    clock.advance(timedelta(hours=12))
    scheduler.on_tick(_deps(db, clock, tmp_path), before)
    assert db.execute("select id from runs where kind='render' and status='queued'").fetchone()
