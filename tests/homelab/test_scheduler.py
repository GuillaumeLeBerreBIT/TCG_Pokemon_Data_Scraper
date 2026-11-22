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
