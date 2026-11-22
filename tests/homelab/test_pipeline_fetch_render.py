import random
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from homelab import runs
from homelab.budget import BudgetGate
from homelab.catalog import sync_catalog
from homelab.config import Settings
from homelab.pipeline import DriveError, PipelineDeps, RenderOutput, execute_run
from homelab.tcg_client import RapidApiTCGClient, RecordedTCGClient
from homelab.youtube_service import NoopUploader

pytestmark = pytest.mark.usefixtures('db')

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'tcg_api'


class CountingClient(RecordedTCGClient):
    def __init__(self, fixtures_dir, small_first=False):
        super().__init__(fixtures_dir)
        self.list_calls = []
        self.small_first = small_first

    def list_cards(self, expansion_id, run_id=None):
        self.list_calls.append(expansion_id)
        body = super().list_cards(expansion_id, run_id)
        if self.small_first and len(self.list_calls) == 1:
            body = dict(body, data=body['data'][:3])  # too few usable cards
        return body


def _settings(tmp_path, dry_run=True):
    return Settings(database_url='', data_dir=tmp_path, dry_run=dry_run,
                    tcg_key='k', tcg_host='h', timezone='Europe/Brussels')


def _renderer(error=None):
    def render(render_input):
        if error is not None:
            raise error
        path = Path(render_input.logo_path).parent / 'clip.mp4'
        path.write_bytes(b'mp4')
        return RenderOutput(video_path=str(path), full_name=render_input.expansion_name,
                            song_name='song', card_count=len(render_input.cards))
    return render


def _deps(db, clock, tcg, tmp_path, renderer=None):
    return PipelineDeps(conn=db, clock=clock, settings=_settings(tmp_path), tcg=tcg,
                        uploader=NoopUploader(), renderer=renderer or _renderer(),
                        rng=random.Random(1))


def _new_run(db, clock, subject_id=None, dry_run=True):
    run_id = runs.create_run(db, kind='set', subject_id=subject_id,
                             trigger='manual' if subject_id else 'schedule', dry_run=dry_run)
    return run_id, runs.claim_next_run(db, clock)


def _stage_statuses(conn, run_id):
    return {s['name']: (s['status'], s['error_class'])
            for s in runs.run_detail(conn, run_id).stages}


def test_manual_run_reaches_render_with_card_payload(db, clock, tmp_path):
    sync_catalog(db, RecordedTCGClient(FIXTURES), clock)
    run_id, run = _new_run(db, clock, subject_id=230)
    tcg = CountingClient(FIXTURES)

    execute_run(_deps(db, clock, tcg, tmp_path), run)

    statuses = _stage_statuses(db, run_id)
    assert statuses['pick'][0] == statuses['fetch'][0] == statuses['render'][0] == 'succeeded'
    assert db.execute('select count(*) as n from run_card_payloads where run_id = %s',
                      (run_id,)).fetchone()['n'] == 1
    video = runs.run_detail(db, run_id).run.context['video_path']
    assert Path(video).exists()


def test_too_few_cards_moves_on_to_next_set_and_skips_first(db, clock, tmp_path):
    sync_catalog(db, RecordedTCGClient(FIXTURES), clock)
    tcg = CountingClient(FIXTURES, small_first=True)
    run_id, run = _new_run(db, clock)

    execute_run(_deps(db, clock, tcg, tmp_path), run)

    assert len(tcg.list_calls) == 2
    skipped = db.execute(
        "select count(*) as n from queue_entries where state = 'skipped'").fetchone()['n']
    assert skipped == 1
    assert runs.run_detail(db, run_id).run.status == 'running'  # render succeeded; upload is Task 10


def test_budget_exhaustion_waits_instead_of_failing(db, connect, clock, tmp_path):
    sync_catalog(db, RecordedTCGClient(FIXTURES), clock)
    conn = connect()
    for _ in range(90):
        conn.execute("insert into api_calls (ts, provider, endpoint) values (%s, 'tcg', 'x')",
                     (clock.now(),))
    conn.commit()
    gate = BudgetGate(connect, clock)
    tcg = RapidApiTCGClient(_settings(tmp_path, dry_run=False), gate,
                            session=MagicMock(), sleep=lambda s: None, clock=clock)
    run_id, run = _new_run(db, clock, subject_id=230, dry_run=False)

    execute_run(_deps(db, clock, tcg, tmp_path), run)

    detail = runs.run_detail(db, run_id)
    assert detail.run.status == 'waiting_budget'
    assert detail.run.waiting_until == clock.now() + timedelta(hours=24)
    assert all(s['status'] != 'failed' for s in detail.stages)
    assert _stage_statuses(db, run_id)['waiting'] == ('waiting', None)


def test_render_drive_error_is_classified(db, clock, tmp_path):
    sync_catalog(db, RecordedTCGClient(FIXTURES), clock)
    run_id, run = _new_run(db, clock, subject_id=230)

    execute_run(_deps(db, clock, RecordedTCGClient(FIXTURES), tmp_path,
                      renderer=_renderer(error=DriveError('no cached music'))), run)

    assert _stage_statuses(db, run_id)['render'] == ('failed', 'drive')
    assert runs.run_detail(db, run_id).run.status == 'failed'


def test_resumed_run_makes_no_new_tcg_calls(db, clock, tmp_path):
    sync_catalog(db, RecordedTCGClient(FIXTURES), clock)
    run_id, run = _new_run(db, clock, subject_id=230)
    tcg = CountingClient(FIXTURES)
    execute_run(_deps(db, clock, tcg, tmp_path,
                      renderer=_renderer(error=DriveError('offline'))), run)
    assert len(tcg.list_calls) == 1

    # Retry after the failure: the fetch already succeeded, so the card list is not re-requested.
    db.execute("update runs set status = 'queued' where id = %s", (run_id,))  # requeue as a retry
    resumed = runs.claim_next_run(db, clock)
    execute_run(_deps(db, clock, tcg, tmp_path), resumed)

    assert len(tcg.list_calls) == 1
    assert _stage_statuses(db, run_id)['render'][0] == 'succeeded'


def test_empty_queue_skips_the_run(db, clock, tmp_path):
    run_id, run = _new_run(db, clock)  # no catalog synced: nothing eligible
    execute_run(_deps(db, clock, RecordedTCGClient(FIXTURES), tmp_path), run)
    assert runs.run_detail(db, run_id).run.status == 'skipped'
