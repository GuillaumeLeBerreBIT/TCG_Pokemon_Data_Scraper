from pathlib import Path

import pytest

from homelab.budget import BudgetExceeded
from homelab.catalog import SyncInterrupted, last_complete_sync, sync_catalog
from homelab.tcg_client import RecordedTCGClient, TCGApiError

pytestmark = pytest.mark.usefixtures('db')

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'tcg_api'


def _page(number, total, names=None):
    names = names or [f'Set {number}-{k}' for k in range(2)]
    return {
        'data': [
            {'id': number * 10 + k, 'name': name, 'slug': name.lower().replace(' ', '-'),
             'logo': 'https://images.example/logo.png', 'released_at': '2025-01-01',
             'series': {'id': 17, 'name': 'Mega Evolution'}, 'cards_total': 10}
            for k, name in enumerate(names)
        ],
        'paging': {'current': number, 'total': total, 'per_page': 2},
        'results': 2,
    }


class PagedClient:
    """Fake TCG client with a fixed number of pages; can fail or raise on one page."""

    def __init__(self, total=10, fail_on=None, error=None, names_prefix='Set'):
        self.total = total
        self.fail_on = fail_on
        self.error = error or TCGApiError('upstream failed')
        self.names_prefix = names_prefix
        self.calls = []

    def list_expansions_page(self, page, run_id=None):
        self.calls.append(page)
        if page == self.fail_on:
            raise self.error
        names = [f'{self.names_prefix} {page}-{k}' for k in range(2)]
        return _page(page, self.total, names)

    def list_cards(self, expansion_id, run_id=None):
        raise AssertionError('catalog sync must not fetch cards')

    def fetch_image(self, url):
        raise AssertionError('catalog sync must not fetch images')


def _names(conn):
    return {r['name'] for r in conn.execute('select name from expansions').fetchall()}


def test_recorded_sync_stores_fixture_sets_keyed_by_id(db, clock):
    result = sync_catalog(db, RecordedTCGClient(FIXTURES), clock)
    assert result.expansions == 20
    row = db.execute("select name, series_name from expansions where id = 230").fetchone()
    assert row['name'] == 'Mega Evolution' and row['series_name'] == 'Mega Evolution'
    # Series id 17 is not an expansion and must not appear as one.
    assert db.execute("select count(*) as n from expansions where id = 17").fetchone()['n'] == 0


def test_sync_twice_upserts_without_duplicates(db, clock):
    client = PagedClient(total=3)
    sync_catalog(db, client, clock)
    sync_catalog(db, client, clock)
    assert db.execute('select count(*) as n from expansions').fetchone()['n'] == 6
    assert db.execute("select status from catalog_syncs order by id desc limit 1").fetchone()['status'] == 'complete'


def test_failure_mid_sync_keeps_old_rows_and_writes_failed_row(db, clock):
    sync_catalog(db, PagedClient(total=10), clock)
    before = _names(db)

    failing = PagedClient(total=10, fail_on=4, names_prefix='Changed')
    with pytest.raises(SyncInterrupted) as info:
        sync_catalog(db, failing, clock)

    assert isinstance(info.value.cause, TCGApiError)
    assert set(info.value.pages) == {1, 2, 3}
    assert _names(db) == before                      # nothing from the failed sync was written
    failed = db.execute("select count(*) as n from catalog_syncs where status = 'failed'").fetchone()['n']
    assert failed == 1


def test_resume_fetches_only_the_missing_pages(db, clock):
    failing = PagedClient(total=10, fail_on=4)
    with pytest.raises(SyncInterrupted) as info:
        sync_catalog(db, failing, clock)

    resumed = PagedClient(total=10)
    result = sync_catalog(db, resumed, clock, resume_pages=info.value.pages)
    assert sorted(resumed.calls) == list(range(4, 11))
    assert result.pages == 10 and result.expansions == 20


def test_budget_exhaustion_is_wrapped_with_pages(db, clock):
    class BudgetClient(PagedClient):
        def list_expansions_page(self, page, run_id=None):
            if page == 2:
                raise BudgetExceeded('daily', clock.now())
            return super().list_expansions_page(page, run_id)

    with pytest.raises(SyncInterrupted) as info:
        sync_catalog(db, BudgetClient(total=5), clock)
    assert isinstance(info.value.cause, BudgetExceeded)
    assert set(info.value.pages) == {1}


def test_last_complete_sync(db, clock):
    assert last_complete_sync(db) is None
    sync_catalog(db, PagedClient(total=1), clock)
    assert last_complete_sync(db) is not None


def test_sync_is_committed_and_visible_to_other_connections(db, connect, clock):
    sync_catalog(db, PagedClient(total=2), clock)
    assert connect().execute('select count(*) as n from expansions').fetchone()['n'] == 4
    assert connect().execute(
        "select count(*) as n from catalog_syncs where status = 'complete'").fetchone()['n'] == 1
