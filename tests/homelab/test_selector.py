import random
from pathlib import Path

import pytest

from homelab import selector
from homelab.catalog import sync_catalog
from homelab.tcg_client import RecordedTCGClient

pytestmark = pytest.mark.usefixtures('db')

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'tcg_api'
FLOWING_FISTS = 747  # released 2027-02-05: not eligible on 2026-11-22


@pytest.fixture
def catalog(db, clock):
    sync_catalog(db, RecordedTCGClient(FIXTURES), clock)
    return db


def _queued_ids(conn, cycle_id):
    rows = conn.execute(
        "select subject_id from queue_entries where cycle_id = %s and state = 'queued' "
        "order by position", (cycle_id,)).fetchall()
    return [r['subject_id'] for r in rows]


def test_new_cycle_contains_exactly_the_eligible_sets(catalog, clock):
    cycle = selector.ensure_cycle(catalog, clock, random.Random(1))
    subjects = set(_queued_ids(catalog, cycle))
    assert len(subjects) == 19
    assert FLOWING_FISTS not in subjects


def test_pick_next_holds_and_returns_different_sets(catalog, clock):
    rng = random.Random(1)
    first = selector.pick_next(catalog, clock, rng)
    second = selector.pick_next(catalog, clock, rng)
    assert first.state == 'held' and second.state == 'held'
    assert first.subject_id != second.subject_id
    state = catalog.execute(
        "select state from queue_entries where id = %s", (first.id,)).fetchone()['state']
    assert state == 'held'


def test_move_to_top_makes_that_set_the_next_pick(catalog, clock):
    rng = random.Random(1)
    cycle = selector.ensure_cycle(catalog, clock, rng)
    target = _queued_ids(catalog, cycle)[-1]
    entry = catalog.execute(
        "select id from queue_entries where cycle_id = %s and subject_id = %s",
        (cycle, target)).fetchone()['id']
    selector.move_to_top(catalog, entry)
    assert selector.pick_next(catalog, clock, rng).subject_id == target


def test_skip_removes_set_from_picks(catalog, clock):
    rng = random.Random(1)
    cycle = selector.ensure_cycle(catalog, clock, rng)
    picked = selector.pick_next(catalog, clock, rng)
    selector.skip(catalog, picked.id)
    later = [selector.pick_next(catalog, clock, rng).subject_id for _ in range(5)]
    assert picked.subject_id not in later
    assert picked.subject_id not in _queued_ids(catalog, cycle)


def test_cycle_restarts_once_every_entry_is_published(catalog, clock):
    rng = random.Random(1)
    first_cycle = selector.ensure_cycle(catalog, clock, rng)
    for _ in range(19):  # one pass over every eligible set
        entry = selector.pick_next(catalog, clock, rng)
        selector.mark_published(catalog, entry.id)
    second_cycle = selector.ensure_cycle(catalog, clock, rng)
    assert second_cycle is not None and second_cycle != first_cycle


def test_zero_eligible_sets_returns_none_without_raising(db, clock):
    assert selector.ensure_cycle(db, clock, random.Random(1)) is None
    assert selector.pick_next(db, clock, random.Random(1)) is None


def test_release_to_top_makes_held_set_next_again(catalog, clock):
    rng = random.Random(1)
    held = selector.pick_next(catalog, clock, rng)
    selector.pick_next(catalog, clock, rng)  # another held set in between
    selector.release(catalog, held.id, to_top=True)
    assert selector.pick_next(catalog, clock, rng).subject_id == held.subject_id


def test_longest_ago_publication_has_higher_weight():
    assert selector.set_weight(None) == 13                 # never published
    assert selector.set_weight(0) < selector.set_weight(1) < selector.set_weight(6)
    assert selector.set_weight(40) == selector.set_weight(12) == 13  # capped at 12 months
