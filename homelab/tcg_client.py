"""TCG API access. Every API call is budget-gated; image downloads are not.

`make_client` is the single dry-run seam: with HOMELAB_DRY_RUN set it returns a
RecordedTCGClient that serves saved fixtures and never touches the network.
"""
import json
import time
from pathlib import Path
from typing import Optional, Protocol

import requests

from homelab.budget import BudgetExceeded, BudgetGate
from homelab.clock import Clock, SystemClock
from homelab.config import Settings

BASE_URL = 'https://pokemon-tcg-api.p.rapidapi.com/'
DEFAULT_FIXTURES = Path(__file__).resolve().parents[1] / 'tests' / 'fixtures' / 'tcg_api'
CARDS_PARAMS = {'page': '1', 'per_page': '30', 'sort': 'price_highest'}
_MAX_RATE_WAIT_SECONDS = 60
_TIMEOUT_SECONDS = 30


class TCGApiError(RuntimeError):
    """A TCG API call returned a non-2xx status."""


class TCGClient(Protocol):
    def list_expansions_page(self, page: int, run_id: Optional[int] = None) -> dict: ...
    def list_cards(self, expansion_id: int, run_id: Optional[int] = None) -> dict: ...
    def fetch_image(self, url: str) -> bytes: ...


class RapidApiTCGClient:
    def __init__(self, settings: Settings, gate: BudgetGate,
                 session: Optional[requests.Session] = None,
                 sleep=time.sleep, clock: Optional[Clock] = None,
                 base_url: str = BASE_URL):
        self._settings = settings
        self._gate = gate
        self._session = session or requests.Session()
        self._sleep = sleep
        self._clock = clock or SystemClock()
        self._base_url = base_url

    def list_expansions_page(self, page: int, run_id: Optional[int] = None) -> dict:
        return self._call('list_expansions_page', 'episodes/', {'page': page}, run_id)

    def list_cards(self, expansion_id: int, run_id: Optional[int] = None) -> dict:
        return self._call('list_cards', f'episodes/{expansion_id}/cards',
                          dict(CARDS_PARAMS), run_id)

    def fetch_image(self, url: str) -> bytes:
        # Plain download from the image host: not an API call, so not budget-gated.
        response = self._session.get(url, timeout=_TIMEOUT_SECONDS)
        if not 200 <= response.status_code < 300:
            raise TCGApiError(f'image download failed with HTTP {response.status_code}')
        return response.content

    def _call(self, endpoint: str, path: str, params: dict, run_id: Optional[int]) -> dict:
        call_id = self._reserve(endpoint, run_id)
        status = None
        ok = False
        try:
            response = self._session.get(
                self._base_url + path,
                headers={
                    'x-rapidapi-key': self._settings.tcg_key,
                    'x-rapidapi-host': self._settings.tcg_host,
                    'Content-Type': 'application/json',
                },
                params=params,
                timeout=_TIMEOUT_SECONDS,
            )
            status = response.status_code
            if not 200 <= status < 300:
                raise TCGApiError(f'{endpoint} failed with HTTP {status}')
            body = response.json()
            ok = True  # only a 2xx with a parseable body counts as a success
            return body
        finally:
            self._gate.complete(call_id, status, ok)

    def _reserve(self, endpoint: str, run_id: Optional[int]) -> int:
        try:
            return self._gate.reserve(endpoint=endpoint, run_id=run_id)
        except BudgetExceeded as exc:
            if exc.reason != 'rate':
                raise
            wait = (exc.retry_at - self._clock.now()).total_seconds()
            self._sleep(max(0.0, min(wait, _MAX_RATE_WAIT_SECONDS)))
            return self._gate.reserve(endpoint=endpoint, run_id=run_id)


class RecordedTCGClient:
    """Serves saved fixtures. Makes no network call and writes no api_calls rows."""

    def __init__(self, fixtures_dir: Path = DEFAULT_FIXTURES):
        self._dir = Path(fixtures_dir)

    def _load(self, name: str) -> dict:
        return json.loads((self._dir / name).read_text())

    def list_expansions_page(self, page: int, run_id: Optional[int] = None) -> dict:
        if page != 1:
            return {'data': [], 'paging': {'current': page, 'total': 1, 'per_page': 20}, 'results': 0}
        body = self._load('episodes_page1.json')
        # Clamp to one page so a dry-run sync does not walk empty pages.
        body['paging'] = dict(body.get('paging', {}), total=1)
        return body

    def list_cards(self, expansion_id: int, run_id: Optional[int] = None) -> dict:
        return self._load('episode_cards_crown_zenith_page1.json')

    def fetch_image(self, url: str) -> bytes:
        return (self._dir / 'images' / 'placeholder.png').read_bytes()


def make_client(settings: Settings, gate: BudgetGate,
                fixtures_dir: Path = DEFAULT_FIXTURES) -> TCGClient:
    if settings.dry_run:
        return RecordedTCGClient(fixtures_dir)
    return RapidApiTCGClient(settings, gate)
