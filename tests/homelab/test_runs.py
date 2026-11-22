import threading
from datetime import timedelta

import pytest

from homelab import runs

pytestmark = pytest.mark.usefixtures('db')


def _create(conn, **overrides):
    args = dict(kind='set', subject_id=21, trigger='manual', dry_run=True)
    args.update(overrides)
    return runs.create_run(conn, **args)


def test_claim_hands_out_each_run_once(db, connect, clock):
    first = _create(db)
    second = _create(db)
    a = runs.claim_next_run(connect(), clock)
    b = runs.claim_next_run(connect(), clock)
    assert {a.id, b.id} == {first, second}
    assert a.status == 'running' and a.started_at is not None
    assert runs.claim_next_run(connect(), clock) is None


def test_concurrent_claims_never_return_the_same_run(db, connect, clock):
    ids = [_create(db) for _ in range(2)]
    barrier = threading.Barrier(2)
    got = []

    def claim():
        conn = connect()
        barrier.wait()
        got.append(runs.claim_next_run(conn, clock).id)

    threads = [threading.Thread(target=claim) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(got) == sorted(ids)


def test_waiting_budget_run_is_claimed_only_after_waiting_until(db, connect, clock):
    run_id = _create(db)
    runs.claim_next_run(db, clock)
    runs.wait_for_budget(db, run_id, retry_at=clock.now() + timedelta(minutes=5))
    assert runs.claim_next_run(connect(), clock) is None
    clock.advance(timedelta(minutes=6))
    claimed = runs.claim_next_run(connect(), clock)
    assert claimed is not None and claimed.id == run_id


def test_run_detail_returns_stages_and_logs_in_order(db, clock):
    run_id = _create(db)
    first = runs.start_stage(db, run_id, 'pick')
    runs.finish_stage(db, first, 'succeeded')
    second = runs.start_stage(db, run_id, 'fetch_cards')
    runs.finish_stage(db, second, 'failed', error_class='tcg_api')
    runs.log(db, run_id, 'info', 'first line', stage='pick')
    runs.log(db, run_id, 'error', 'second line', stage='fetch_cards')
    detail = runs.run_detail(db, run_id)
    assert [s['name'] for s in detail.stages] == ['pick', 'fetch_cards']
    assert detail.stages[1]['error_class'] == 'tcg_api'
    assert [entry['message'] for entry in detail.logs] == ['first line', 'second line']


def test_finish_run_sets_finished_at_and_active_run_clears(db, clock):
    run_id = _create(db)
    runs.claim_next_run(db, clock)
    assert runs.active_run(db).id == run_id
    runs.finish_run(db, run_id, 'succeeded')
    assert runs.run_detail(db, run_id).run.finished_at is not None
    assert runs.active_run(db) is None


def test_set_context_merges_keys(db):
    run_id = _create(db)
    runs.set_context(db, run_id, cycle_id=3)
    runs.set_context(db, run_id, set_name='Mega Evolution')
    assert runs.run_detail(db, run_id).run.context == {'cycle_id': 3, 'set_name': 'Mega Evolution'}


def test_recent_runs_filters_by_status(db):
    done = _create(db)
    runs.finish_run(db, done, 'failed', error='boom')
    _create(db)
    failed = runs.recent_runs(db, limit=10, status='failed')
    assert [r.id for r in failed] == [done]
