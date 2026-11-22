"""End-to-end dry run: catalog, history, two slots, web views. No TCG, YouTube or Drive calls."""
import random
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from homelab import history_import, runs, scheduler
from homelab.catalog import sync_catalog
from homelab.config import Settings
from homelab.pipeline import PipelineDeps, RenderOutput, execute_run
from homelab.tcg_client import RecordedTCGClient
from homelab.web.app import create_app
from homelab.youtube_service import NoopUploader

pytestmark = pytest.mark.usefixtures('db')
FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'tcg_api'
UTC = timezone.utc


def _renderer(render_input):
    path = Path(render_input.logo_path).parent / 'clip.mp4'
    path.write_bytes(b'mp4')
    return RenderOutput(video_path=str(path), full_name=render_input.expansion_name,
                        song_name='recorded song', card_count=len(render_input.cards))


def test_end_to_end_dry_run(db, connect, clock, tmp_path):
    settings = Settings(database_url='', data_dir=tmp_path, dry_run=True, tcg_key='k',
                        tcg_host='h', timezone='Europe/Brussels')
    deps = PipelineDeps(conn=db, clock=clock, settings=settings, tcg=RecordedTCGClient(FIXTURES),
                        uploader=NoopUploader(), renderer=_renderer, rng=random.Random(1))
    client = TestClient(create_app(settings=settings, connect=connect, clock=clock))

    # Catalog and history, with one name that cannot map yet.
    sync_catalog(db, deps.tcg, clock)
    history_import.import_history(db, [history_import.MonthSnapshot(
        month=date(2026, 11, 1), used_names=['Mega Evolution', 'Name Nobody Has'])])
    assert 'unmapped' in client.get('/').text
    history_import.resolve_unmapped(db, 'Name Nobody Has', 230)
    assert 'unmapped' not in client.get('/').text

    # First slot: 20:00 Brussels is 19:00Z.
    last = scheduler.on_tick(deps, datetime(2026, 11, 22, 18, 59, tzinfo=UTC),
                             now=datetime(2026, 11, 22, 19, 0, 30, tzinfo=UTC))
    first = runs.claim_next_run(db, clock)
    execute_run(deps, first)

    detail = runs.run_detail(db, first.id)
    assert detail.run.status == 'succeeded'
    stages = {s['name']: s['status'] for s in detail.stages}
    assert stages['pick'] == stages['fetch'] == stages['render'] == 'succeeded'
    assert stages['upload'] == 'skipped'
    assert db.execute("select count(*) as n from api_calls where provider in ('tcg', 'youtube')"
                      ).fetchone()['n'] == 0
    assert db.execute("select count(*) as n from videos").fetchone()['n'] == 0
    assert 'dry run: upload skipped' in client.get(f'/runs/{first.id}').text
    assert '0/90' in client.get('/budget').text

    # Second slot: 22:00 Brussels is 21:00Z. The rehearsal rotates to a different set.
    scheduler.on_tick(deps, last, now=datetime(2026, 11, 22, 21, 0, 30, tzinfo=UTC))
    second = runs.claim_next_run(db, clock)
    execute_run(deps, second)
    assert runs.run_detail(db, second.id).run.status == 'succeeded'
    assert (runs.run_detail(db, second.id).run.context['expansion_id']
            != detail.run.context['expansion_id'])
