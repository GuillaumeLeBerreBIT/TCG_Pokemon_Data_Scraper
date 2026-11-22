from datetime import timedelta

import pytest

from homelab import attention, history_import, runs

pytestmark = pytest.mark.usefixtures('db')


def test_empty_database_needs_no_attention(db, clock):
    assert attention.attention_items(db, clock) == []


def test_failed_run_is_listed(db, clock):
    run_id = runs.create_run(db, kind='set', subject_id=None, trigger='schedule', dry_run=False)
    runs.finish_run(db, run_id, 'failed', error='render: boom')
    kinds = [item.kind for item in attention.attention_items(db, clock)]
    assert kinds == ['failed']


def test_failed_run_superseded_by_a_later_success_is_not_listed(db, clock):
    failed = runs.create_run(db, kind='set', subject_id=None, trigger='schedule', dry_run=False)
    runs.finish_run(db, failed, 'failed', error='x')
    ok = runs.create_run(db, kind='set', subject_id=None, trigger='schedule', dry_run=False)
    runs.finish_run(db, ok, 'succeeded')
    assert attention.attention_items(db, clock) == []


def test_uncertain_upload_is_listed_first(db, clock):
    run_id = runs.create_run(db, kind='set', subject_id=230, trigger='manual', dry_run=False)
    runs.finish_run(db, run_id, 'uncertain', error='youtube')
    items = attention.attention_items(db, clock)
    assert items[0].kind == 'uncertain'


def test_budget_wait_shows_reset_time(db, clock):
    run_id = runs.create_run(db, kind='set', subject_id=230, trigger='manual', dry_run=False)
    runs.claim_next_run(db, clock)
    runs.wait_for_budget(db, run_id, clock.now() + timedelta(hours=3))
    items = attention.attention_items(db, clock)
    assert [i.kind for i in items] == ['waiting']
    assert '15:00 UTC' in items[0].detail


def test_unresolved_history_name_is_listed(db, clock):
    db.execute("insert into import_unmapped (name) values ('Mystery Set')")
    assert [i.kind for i in attention.attention_items(db, clock)] == ['import']


def test_usage_at_warn_threshold_is_listed(db, clock):
    for _ in range(70):
        db.execute("insert into api_calls (ts, provider, endpoint) values (%s, 'tcg', 'x')",
                   (clock.now(),))
    assert [i.kind for i in attention.attention_items(db, clock)] == ['budget']
