from datetime import date, datetime, time, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from homelab import history_import, runs, scheduler
from homelab.budget import BudgetGate
from homelab.catalog import sync_catalog
from homelab.config import Settings
from homelab.tcg_client import RecordedTCGClient
from homelab.web.app import create_app

pytestmark = pytest.mark.usefixtures('db')
FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'tcg_api'


@pytest.fixture
def client(db, connect, clock, tmp_path):
    settings = Settings(database_url='', data_dir=tmp_path, dry_run=True, tcg_key='k',
                        tcg_host='h', timezone='Europe/Brussels')
    return TestClient(create_app(settings=settings, connect=connect, clock=clock))


def test_videos_page_shows_titles_latest_views_and_delta(db, clock, client):
    sync_catalog(db, RecordedTCGClient(FIXTURES), clock)
    run_id = runs.create_run(db, kind='set', subject_id=230, trigger='manual', dry_run=False)
    video = db.execute(
        "insert into videos (run_id, kind, subject_id, state, youtube_id, url, published_at, "
        "counts_toward_coverage) values (%s, 'set', 230, 'confirmed', 'YT-VID', "
        "'https://youtu.be/YT-VID', %s, true) returning id",
        (run_id, clock.now())).fetchone()['id']
    db.execute("insert into video_stats (video_id, fetched_on, views, likes) values (%s, %s, 10, 1)",
               (video, date(2026, 11, 21)))
    db.execute("insert into video_stats (video_id, fetched_on, views, likes) values (%s, %s, 25, 2)",
               (video, date(2026, 11, 22)))
    db.commit()
    text = client.get('/videos').text
    assert 'YT-VID' in text and 'Mega Evolution' in text
    assert '25' in text and '+15' in text


def test_coverage_lists_imported_history_months(db, clock, client):
    history_import.import_history(db, [
        history_import.MonthSnapshot(month=date(2026, 8, 1), used_names=['A'] * 177)])
    text = client.get('/videos').text
    assert '2026-08' in text and '177' in text


def test_budget_page_matches_gate_usage_and_states_the_account_note(db, connect, clock, client):
    for _ in range(74):
        db.execute("insert into api_calls (ts, provider, endpoint) values (%s, 'tcg', 'x')",
                   (clock.now(),))
    db.commit()
    gate_usage = BudgetGate(connect, clock).usage()
    assert gate_usage.last_24h == 74
    response = client.get('/budget')
    assert response.status_code == 200
    assert '74/90' in response.text
    assert 'RapidAPI dashboard' in response.text


def test_invalid_slots_are_rejected_and_stored_slots_are_unchanged(db, clock, client):
    before = scheduler.get_slots(db)
    response = client.post('/settings/slots', data={'slots': '11:00,25:99'})
    assert response.status_code == 422
    assert scheduler.get_slots(db) == before


def test_valid_slots_persist(db, clock, client):
    response = client.post('/settings/slots', data={'slots': '09:30, 21:00'}, follow_redirects=False)
    assert response.status_code == 303
    assert scheduler.get_slots(db) == [time(9, 30), time(21, 0)]
