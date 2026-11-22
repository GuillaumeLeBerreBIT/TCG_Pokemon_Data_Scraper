from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from homelab.budget import BudgetExceeded, BudgetGate
from homelab.config import Settings
from homelab.tcg_client import RapidApiTCGClient, RecordedTCGClient, TCGApiError, make_client

pytestmark = pytest.mark.usefixtures('db')

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'tcg_api'


def _settings(dry_run: bool) -> Settings:
    return Settings(
        database_url='', data_dir=Path('data'), dry_run=dry_run,
        tcg_key='KEY-123', tcg_host='pokemon.example', timezone='Europe/Brussels',
    )


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self.content = b'png'
        self._body = body if body is not None else {'data': [], 'paging': {'total': 1}}

    def json(self):
        return self._body


def _session(response=None, error=None):
    session = MagicMock(spec=requests.Session)
    if error is not None:
        session.get.side_effect = error
    else:
        session.get.return_value = response or FakeResponse()
    return session


def _rows(connect):
    return connect().execute(
        "select provider, endpoint, status_code, ok from api_calls order by id").fetchall()


def _client(connect, clock, session, sleep=None):
    gate = BudgetGate(connect, clock)
    return RapidApiTCGClient(_settings(dry_run=False), gate, session=session,
                             sleep=sleep or (lambda s: None), clock=clock), gate


def test_successful_list_cards_is_gated_and_sends_both_keys(connect, clock):
    session = _session(FakeResponse(200))
    client, _ = _client(connect, clock, session)

    client.list_cards(230)

    rows = _rows(connect)
    assert [(r['provider'], r['endpoint'], r['status_code'], r['ok']) for r in rows] == [
        ('tcg', 'list_cards', 200, True)]
    args, kwargs = session.get.call_args
    assert args[0].endswith('episodes/230/cards')
    assert kwargs['headers']['x-rapidapi-key'] == 'KEY-123'
    assert kwargs['headers']['x-rapidapi-host'] == 'pokemon.example'
    assert kwargs['params'] == {'page': '1', 'per_page': '30', 'sort': 'price_highest'}


def test_server_error_completes_row_as_failed_and_raises(connect, clock):
    client, _ = _client(connect, clock, _session(FakeResponse(500)))
    with pytest.raises(TCGApiError):
        client.list_cards(230)
    rows = _rows(connect)
    assert rows[0]['status_code'] == 500 and rows[0]['ok'] is False


def test_network_error_still_completes_row(connect, clock):
    client, _ = _client(connect, clock, _session(error=requests.ConnectionError('boom')))
    with pytest.raises(requests.ConnectionError):
        client.list_cards(230)
    rows = _rows(connect)
    assert len(rows) == 1 and rows[0]['ok'] is False and rows[0]['status_code'] is None


def test_list_expansions_page_uses_episodes_path_and_page_param(connect, clock):
    session = _session(FakeResponse(200))
    client, _ = _client(connect, clock, session)
    client.list_expansions_page(3)
    args, kwargs = session.get.call_args
    assert args[0].endswith('episodes/')
    assert kwargs['params'] == {'page': 3}


def test_budget_exhausted_never_calls_the_session(connect, clock):
    gate = BudgetGate(connect, clock)
    conn = connect()
    for _ in range(90):
        conn.execute("insert into api_calls (ts, provider, endpoint) values (%s, 'tcg', 'x')",
                     (clock.now(),))
    conn.commit()
    session = _session()
    client = RapidApiTCGClient(_settings(dry_run=False), gate, session=session,
                               sleep=lambda s: None, clock=clock)
    with pytest.raises(BudgetExceeded) as info:
        client.list_cards(230)
    assert info.value.reason == 'daily'
    session.get.assert_not_called()


def test_rate_limited_call_waits_then_retries_once(connect, clock):
    gate = BudgetGate(connect, clock)
    for _ in range(20):
        gate.reserve(endpoint='list_cards')
    slept = []

    def fake_sleep(seconds):
        slept.append(seconds)
        clock.advance(timedelta(seconds=seconds))

    session = _session(FakeResponse(200))
    client = RapidApiTCGClient(_settings(dry_run=False), gate, session=session,
                               sleep=fake_sleep, clock=clock)
    client.list_cards(230)
    assert slept == [60]
    session.get.assert_called_once()


def test_fetch_image_is_not_gated(connect, clock):
    session = _session(FakeResponse(200))
    client, _ = _client(connect, clock, session)
    assert client.fetch_image('https://images.example/card.png') == b'png'
    assert _rows(connect) == []


def test_recorded_client_serves_fixtures_without_api_rows(connect, clock):
    recorded = RecordedTCGClient(FIXTURES)
    page = recorded.list_expansions_page(1)
    assert len(page['data']) == 20
    assert page['paging']['total'] == 1
    assert recorded.list_expansions_page(2)['data'] == []
    cards = recorded.list_cards(230)['data']
    assert len(cards) >= 15
    assert recorded.fetch_image('https://images.example/x.png').startswith(b'\x89PNG')
    assert _rows(connect) == []


def test_make_client_selects_recorded_in_dry_run(connect, clock):
    gate = BudgetGate(connect, clock)
    assert isinstance(make_client(_settings(dry_run=True), gate, fixtures_dir=FIXTURES),
                      RecordedTCGClient)
    assert isinstance(make_client(_settings(dry_run=False), gate, fixtures_dir=FIXTURES),
                      RapidApiTCGClient)
