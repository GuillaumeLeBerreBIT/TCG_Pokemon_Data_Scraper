from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from homelab import runs
from homelab.config import Settings
from homelab.web.app import create_app

pytestmark = pytest.mark.usefixtures('db')


def _settings(tmp_path, dry_run):
    return Settings(database_url='', data_dir=tmp_path, dry_run=dry_run, tcg_key='k',
                    tcg_host='h', timezone='Europe/Brussels')


def _client(connect, clock, tmp_path, dry_run=True):
    app = create_app(settings=_settings(tmp_path, dry_run), connect=connect, clock=clock)
    return TestClient(app)


def test_home_renders_on_an_empty_database(db, connect, clock, tmp_path):
    response = _client(connect, clock, tmp_path).get('/')
    assert response.status_code == 200
    assert 'No runs yet' in response.text


def test_home_shows_failed_run_budget_and_dry_run_badge(db, connect, clock, tmp_path):
    run_id = runs.create_run(db, kind='set', subject_id=230, trigger='manual', dry_run=True)
    runs.set_context(db, run_id, expansion_name='Mega Evolution')
    for stage in ('pick', 'fetch', 'render'):
        sid = runs.start_stage(db, run_id, stage)
        runs.finish_stage(db, sid, 'succeeded')
    runs.finish_run(db, run_id, 'failed', error='render: boom')
    for _ in range(74):
        db.execute("insert into api_calls (ts, provider, endpoint) values (%s, 'tcg', 'x')",
                   (clock.now(),))
    db.commit()  # the app reads through its own connection

    text = _client(connect, clock, tmp_path, dry_run=True).get('/').text
    assert 'Mega Evolution' in text
    assert '74' in text and '90' in text
    assert 'DRY RUN' in text


def test_dry_run_badge_is_absent_in_live_mode(db, connect, clock, tmp_path):
    text = _client(connect, clock, tmp_path, dry_run=False).get('/').text
    assert 'DRY RUN' not in text
