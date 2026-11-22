"""Catalog sync: copy the TCG expansion list into the local `expansions` table.

All pages are fetched in memory first. Only when every page succeeded are the
rows written, in one transaction. A failed sync never touches `expansions`.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from psycopg.types.json import Jsonb


class SyncInterrupted(Exception):
    """A catalog sync stopped part-way. `pages` holds the pages already fetched,
    keyed by page number, so a resumed sync can skip those calls."""

    def __init__(self, cause: BaseException, pages: dict):
        super().__init__(f'catalog sync interrupted after {len(pages)} page(s): {cause}')
        self.cause = cause
        self.pages = pages


@dataclass(frozen=True)
class SyncResult:
    pages: int
    expansions: int


def sync_catalog(conn, client, clock, run_id: Optional[int] = None,
                 resume_pages: Optional[dict] = None) -> SyncResult:
    fetched = dict(resume_pages or {})
    try:
        if 1 not in fetched:
            fetched[1] = client.list_expansions_page(1, run_id=run_id)
        total = int(fetched[1].get('paging', {}).get('total') or 1)
        for page in range(2, total + 1):
            if page not in fetched:
                fetched[page] = client.list_expansions_page(page, run_id=run_id)
    except Exception as exc:
        with conn.transaction():
            conn.execute(
                "insert into catalog_syncs (started_at, finished_at, status, pages, error) "
                "values (%s, %s, 'failed', %s, %s)",
                (clock.now(), clock.now(), len(fetched), str(exc)))
        raise SyncInterrupted(exc, fetched) from exc

    rows = [row for page in sorted(fetched) for row in fetched[page].get('data', [])]
    now = clock.now()
    with conn.transaction():
        for row in rows:
            _upsert(conn, row, now)
        conn.execute(
            "insert into catalog_syncs (started_at, finished_at, status, pages) "
            "values (%s, %s, 'complete', %s)", (now, now, len(fetched)))
    return SyncResult(pages=len(fetched), expansions=len({row['id'] for row in rows}))


def _upsert(conn, row: dict, now: datetime) -> None:
    series = row.get('series') or {}
    conn.execute(
        "insert into expansions (id, name, slug, logo_url, released_at, series_name, "
        "cards_total, raw, synced_at) "
        "values (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "on conflict (id) do update set name = excluded.name, slug = excluded.slug, "
        "logo_url = excluded.logo_url, released_at = excluded.released_at, "
        "series_name = excluded.series_name, cards_total = excluded.cards_total, "
        "raw = excluded.raw, synced_at = excluded.synced_at",
        (row['id'], row.get('name') or str(row['id']), row.get('slug'), row.get('logo'),
         _date_or_none(row.get('released_at')), series.get('name'),
         row.get('cards_total'), Jsonb(row), now))


def _date_or_none(value):
    """Store a parseable release date; the raw string stays in `raw` for eligibility."""
    if not value:
        return None
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except ValueError:
        return None


def last_complete_sync(conn) -> Optional[datetime]:
    with conn.transaction():
        row = conn.execute(
            "select max(finished_at) as at from catalog_syncs where status = 'complete'"
        ).fetchone()
    return row['at']
