import random
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from homelab import selector
from homelab.catalog import sync_catalog
from homelab.config import Settings
from homelab.tcg_client import RecordedTCGClient
from homelab.web.app import create_app

pytestmark = pytest.mark.usefixtures('db')
FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'tcg_api'
FLOWING_FISTS = 747  # released 2027-02-05


@pytest.fixture
def client(db, connect, clock, tmp_path):
    sync_catalog(db, RecordedTCGClient(FIXTURES), clock)
    selector.ensure_cycle(db, clock, random.Random(1))
    settings = Settings(database_url='', data_dir=tmp_path, dry_run=True, tcg_key='k',
                        tcg_host='h', timezone='Europe/Brussels')
    return TestClient(create_app(settings=settings, connect=connect, clock=clock))


def _queued(db, position=None):
    sql = ("select q.id, q.subject_id, q.position from queue_entries q "
           "join cycles c on c.id = q.cycle_id where c.closed_at is null and q.state = 'queued' ")
    sql += "order by q.position desc limit 1" if position == 'last' else "order by q.position limit 1"
    return db.execute(sql).fetchone()


def test_move_to_top_then_skip_change_the_queue(db, client):
    last = _queued(db, 'last')
    assert client.post(f'/queue/{last["id"]}/move-top').status_code == 200
    assert _queued(db)['subject_id'] == last['subject_id']

    top = _queued(db)
    skip_url = f'/queue/{top["id"]}/skip'
    assert f'hx-post="{skip_url}"' in client.get('/queue').text
    assert client.post(skip_url).status_code == 200
    state = db.execute("select state from queue_entries where id = %s", (top['id'],)).fetchone()
    assert state['state'] == 'skipped'


def test_publish_now_creates_one_manual_run_and_redirects(db, client):
    response = client.post('/catalog/230/publish-now', follow_redirects=False)
    rows = db.execute("select id, subject_id, trigger, status, dry_run from runs").fetchall()
    assert response.status_code == 303
    assert len(rows) == 1
    assert rows[0]['subject_id'] == 230 and rows[0]['trigger'] == 'manual'
    assert rows[0]['status'] == 'queued' and rows[0]['dry_run'] is True
    assert response.headers['location'] == f"/runs/{rows[0]['id']}"


def test_publish_now_refuses_ineligible_set_with_reason(client):
    response = client.post(f'/catalog/{FLOWING_FISTS}/publish-now')
    assert response.status_code == 400
    assert 'future release' in response.text


def test_second_catalog_sync_while_one_is_pending_is_a_conflict(db, client):
    assert client.post('/catalog/sync', follow_redirects=False).status_code == 303
    assert client.post('/catalog/sync', follow_redirects=False).status_code == 409


def test_catalog_lists_the_reason_for_a_missing_logo(db, client):
    db.execute("insert into expansions (id, name, raw) values (999, 'No Art Set', %s)",
               ('{"id": 999, "name": "No Art Set", "logo": null}',))
    db.commit()
    assert 'no logo' in client.get('/queue').text.lower()
