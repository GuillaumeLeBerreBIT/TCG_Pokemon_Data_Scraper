import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from homelab import redact, runs
from homelab.config import Settings
from homelab.web.app import create_app

pytestmark = pytest.mark.usefixtures('db')


@pytest.fixture
def client(db, connect, clock, tmp_path):
    settings = Settings(database_url='', data_dir=tmp_path, dry_run=True, tcg_key='k',
                        tcg_host='h', timezone='Europe/Brussels')
    return TestClient(create_app(settings=settings, connect=connect, clock=clock))


def _run_with_stages(db, clock, stages, status='failed', context=None):
    run_id = runs.create_run(db, kind='set', subject_id=230, trigger='manual', dry_run=True)
    runs.claim_next_run(db, clock)
    for name, stage_status, error_class in stages:
        sid = runs.start_stage(db, run_id, name)
        runs.finish_stage(db, sid, stage_status, error_class)
    if context:
        runs.set_context(db, run_id, **context)
    runs.log(db, run_id, 'info', 'first log line', stage=stages[0][0])
    runs.log(db, run_id, 'error', 'second log line', stage=stages[-1][0])
    runs.finish_run(db, run_id, status, error='boom')
    return run_id


def test_detail_shows_stages_in_order_and_logs(db, clock, client):
    run_id = _run_with_stages(db, clock, [('pick', 'succeeded', None), ('fetch', 'succeeded', None),
                                          ('render', 'failed', 'render')])
    text = client.get(f'/runs/{run_id}').text
    steps = BeautifulSoup(text, 'html.parser').select('ol[aria-label="Run stages"] > li')
    assert [(step.strong.get_text(strip=True), step['data-state']) for step in steps] == [
        ('pick', 'succeeded'), ('fetch', 'succeeded'), ('render', 'failed'),
    ]
    assert 'first log line' in text and 'second log line' in text


def test_drive_failure_shows_guidance(db, clock, client):
    run_id = _run_with_stages(db, clock, [('render', 'failed', 'drive')])
    assert 'Google Drive' in client.get(f'/runs/{run_id}').text


def test_retry_of_failed_run_keeps_completed_output(db, clock, client):
    run_id = _run_with_stages(db, clock, [('render', 'failed', 'render')],
                              context={'expansion_id': 230, 'video_path': '/data/videos/x.mp4'})
    response = client.post(f'/runs/{run_id}/retry', follow_redirects=False)
    assert response.status_code == 303
    retry = db.execute("select * from runs where parent_run_id = %s", (run_id,)).fetchone()
    assert retry['status'] == 'queued' and retry['attempt'] == 2
    assert retry['context']['video_path'] == '/data/videos/x.mp4'


def test_retry_of_uncertain_run_is_refused(db, clock, client):
    run_id = _run_with_stages(db, clock, [('upload', 'failed', 'youtube')], status='uncertain')
    assert client.post(f'/runs/{run_id}/retry').status_code == 409


def test_logged_secret_is_redacted(db, clock, client):
    redact.register_secret('SECRET-KEY-123456')
    run_id = runs.create_run(db, kind='set', subject_id=230, trigger='manual', dry_run=True)
    runs.log(db, run_id, 'error', 'auth failed with SECRET-KEY-123456')
    text = client.get(f'/runs/{run_id}').text
    assert 'SECRET-KEY-123456' not in text
    assert '***' in text
    redact.clear()


def test_repeated_reconcile_links_one_lookup_to_the_draft(db, clock, client):
    failed = _run_with_stages(db, clock, [('upload', 'failed', 'youtube')], status='uncertain',
                              context={'draft_id': 12, 'version_id': 21})
    db.execute("insert into videos(run_id,subject_id,state) values (%s,230,'uncertain')", (failed,))
    attempts = [client.post(f'/runs/{failed}/reconcile', follow_redirects=False) for _ in range(2)]
    assert all(r.status_code == 303 for r in attempts)
    assert attempts[0].headers['location'] == attempts[1].headers['location']
    child = db.execute("select context from runs where parent_run_id=%s", (failed,)).fetchone()
    assert child['context']['draft_id'] == 12 and child['context']['version_id'] == 21
