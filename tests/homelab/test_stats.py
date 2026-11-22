import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from homelab import runs, scheduler, youtube_service
from homelab.config import Settings
from homelab.pipeline import PipelineDeps, default_renderer
from homelab.tcg_client import RecordedTCGClient
from homelab.youtube_service import NoopUploader, VideoStats, YouTubeUploader, refresh_stats, youtube_units_today

pytestmark = pytest.mark.usefixtures('db')

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'tcg_api'
UTC = timezone.utc


class FakeUploader:
    def __init__(self):
        self.batches = []

    def video_stats(self, ids):
        self.batches.append(list(ids))
        return {i: VideoStats(views=100 + n, likes=5) for n, i in enumerate(ids)}


class FakeYouTubeService:
    def __init__(self, items):
        self.items = items
        self.list_calls = []

    def videos(self):
        return self

    def list(self, part, id):
        self.list_calls.append((part, id))
        return SimpleNamespace(execute=lambda: {'items': [
            {'id': vid, 'statistics': {'viewCount': '40', 'likeCount': '3'}}
            for vid in id.split(',')]})


def _confirmed_video(db, run_id, youtube_id):
    return db.execute(
        "insert into videos (run_id, kind, subject_id, state, youtube_id, counts_toward_coverage) "
        "values (%s, 'set', 230, 'confirmed', %s, true) returning id",
        (run_id, youtube_id)).fetchone()['id']


def _run(db):
    return runs.create_run(db, kind='set', subject_id=230, trigger='manual', dry_run=False)


def test_refresh_batches_one_call_and_writes_one_row_per_video(db, clock):
    run_id = _run(db)
    _confirmed_video(db, run_id, 'AAA')
    _confirmed_video(db, run_id, 'BBB')
    uploader = FakeUploader()

    assert refresh_stats(db, uploader, clock) == 2
    assert uploader.batches == [['AAA', 'BBB']]
    assert db.execute("select count(*) as n from video_stats").fetchone()['n'] == 2


def test_second_refresh_same_day_writes_no_duplicates(db, clock):
    run_id = _run(db)
    _confirmed_video(db, run_id, 'AAA')
    refresh_stats(db, FakeUploader(), clock)
    assert refresh_stats(db, FakeUploader(), clock) == 0
    assert db.execute("select count(*) as n from video_stats").fetchone()['n'] == 1


def test_stats_call_is_recorded_with_one_unit(db, connect, clock):
    run_id = _run(db)
    _confirmed_video(db, run_id, 'AAA')
    service = FakeYouTubeService([])
    uploader = YouTubeUploader(db, client_factory=lambda **kw: SimpleNamespace(
        authenticate_youtube=lambda: service))
    uploader.video_stats(['AAA'])
    row = db.execute("select endpoint, units, ok from api_calls where provider = 'youtube'").fetchone()
    assert (row['endpoint'], row['units'], row['ok']) == ('videos.list', 1, True)


def test_units_today_sums_only_todays_youtube_rows(db, clock):
    today = clock.now()
    for ts, units in [(today, 1600), (today, 1), (today - timedelta(days=2), 1600)]:
        db.execute("insert into api_calls (ts, provider, endpoint, units) values (%s, 'youtube', 'x', %s)",
                   (ts, units))
    db.execute("insert into api_calls (ts, provider, endpoint, units) values (%s, 'tcg', 'x', 1)",
               (today,))
    assert youtube_units_today(db, clock) == 1601


def test_dry_run_tick_never_refreshes_stats(db, clock, tmp_path):
    settings = Settings(database_url='', data_dir=tmp_path, dry_run=True, tcg_key='k',
                        tcg_host='h', timezone='Europe/Brussels')
    deps = PipelineDeps(conn=db, clock=clock, settings=settings,
                        tcg=RecordedTCGClient(FIXTURES), uploader=NoopUploader(),
                        renderer=default_renderer(settings), rng=random.Random(1))
    # 07:00 Brussels: after the 06:00 stats window, yet the NoopUploader would raise if called.
    scheduler.on_tick(deps, last_checked=datetime(2026, 11, 22, 5, 59, tzinfo=UTC),
                      now=datetime(2026, 11, 22, 6, 0, 30, tzinfo=UTC))


def test_live_tick_refreshes_once_per_brussels_day(db, clock, tmp_path):
    run_id = _run(db)
    _confirmed_video(db, run_id, 'AAA')
    settings = Settings(database_url='', data_dir=tmp_path, dry_run=False, tcg_key='k',
                        tcg_host='h', timezone='Europe/Brussels')
    uploader = FakeUploader()
    deps = PipelineDeps(conn=db, clock=clock, settings=settings, tcg=RecordedTCGClient(FIXTURES),
                        uploader=uploader, renderer=default_renderer(settings), rng=random.Random(1))
    scheduler.on_tick(deps, last_checked=datetime(2026, 11, 22, 5, 59, tzinfo=UTC),
                      now=datetime(2026, 11, 22, 6, 0, 30, tzinfo=UTC))
    scheduler.on_tick(deps, last_checked=datetime(2026, 11, 22, 6, 0, 30, tzinfo=UTC),
                      now=datetime(2026, 11, 22, 6, 5, tzinfo=UTC))
    assert len(uploader.batches) == 1
