import random
from datetime import timedelta
from pathlib import Path

import pytest

from homelab import runs
from homelab.budget import BudgetExceeded
from homelab.config import Settings
from homelab.pipeline import PipelineDeps, default_renderer
from homelab.tcg_client import RecordedTCGClient
from homelab.worker import run_catalog_sync
from homelab.youtube_service import NoopUploader

pytestmark = pytest.mark.usefixtures('db')

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'tcg_api'


class PagedClient:
    def __init__(self, total=4, budget_on=None, retry_at=None):
        self.total, self.budget_on, self.retry_at = total, budget_on, retry_at
        self.calls = []

    def list_expansions_page(self, page, run_id=None):
        self.calls.append(page)
        if page == self.budget_on:
            raise BudgetExceeded('daily', self.retry_at)
        return {'data': [{'id': page, 'name': f'S{page}', 'logo': 'x', 'released_at': None}],
                'paging': {'current': page, 'total': self.total, 'per_page': 1}, 'results': 1}


def _deps(db, clock, tmp_path, tcg):
    settings = Settings(database_url='', data_dir=tmp_path, dry_run=False, tcg_key='k',
                        tcg_host='h', timezone='Europe/Brussels')
    return PipelineDeps(conn=db, clock=clock, settings=settings, tcg=tcg,
                        uploader=NoopUploader(), renderer=default_renderer(settings),
                        rng=random.Random(1))


def test_budget_interrupted_catalog_sync_resumes_without_refetching(db, clock, tmp_path):
    retry_at = clock.now() + timedelta(hours=24)
    run_id = runs.create_run(db, kind='catalog_sync', subject_id=None, trigger='schedule',
                             dry_run=False)
    run = runs.claim_next_run(db, clock)

    first = PagedClient(total=4, budget_on=3, retry_at=retry_at)
    run_catalog_sync(_deps(db, clock, tmp_path, first), run)
    detail = runs.run_detail(db, run_id)
    assert detail.run.status == 'waiting_budget'
    assert detail.run.waiting_until == retry_at
    assert set(detail.run.context['pages']) == {'1', '2'}

    clock.advance(timedelta(hours=24, seconds=1))
    resumed_run = runs.claim_next_run(db, clock)
    second = PagedClient(total=4)
    run_catalog_sync(_deps(db, clock, tmp_path, second), resumed_run)

    assert sorted(second.calls) == [3, 4]
    assert runs.run_detail(db, run_id).run.status == 'succeeded'
    assert db.execute("select count(*) as n from expansions").fetchone()['n'] == 4


def test_reconcile_run_without_a_match_leaves_video_uncertain(db, clock, tmp_path):
    from homelab.worker import run_reconcile

    class EmptyListing:
        def recent_uploads(self, since):
            return []

    source = runs.create_run(db, kind='set', subject_id=230, trigger='manual', dry_run=False)
    runs.set_context(db, source, expansion_id=230, full_name='Mega Evolution', card_count=20)
    video = db.execute(
        "insert into videos (run_id, kind, subject_id, state, counts_toward_coverage) "
        "values (%s, 'set', 230, 'uncertain', true) returning id", (source,)).fetchone()['id']
    runs.finish_run(db, source, 'uncertain', error='youtube')

    reconcile_run = runs.create_run(db, kind='reconcile', subject_id=None, trigger='manual',
                                    dry_run=False)
    runs.set_context(db, reconcile_run, video_id=video)
    settings = Settings(database_url='', data_dir=tmp_path, dry_run=False, tcg_key='k',
                        tcg_host='h', timezone='Europe/Brussels')
    deps = PipelineDeps(conn=db, clock=clock, settings=settings, tcg=None,
                        uploader=EmptyListing(), renderer=None, rng=random.Random(1))

    run_reconcile(deps, runs.claim_next_run(db, clock))

    assert runs.run_detail(db, reconcile_run).run.status == 'failed'
    assert db.execute("select state from videos where id = %s", (video,)).fetchone()['state'] == 'uncertain'
    assert runs.run_detail(db, source).run.status == 'uncertain'
