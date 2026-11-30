import psycopg
import pytest

from homelab.db import MIGRATIONS_DIR, migrate

EXPECTED_TABLES = {
    'schema_migrations', 'expansions', 'catalog_syncs', 'cycles', 'queue_entries',
    'runs', 'run_stages', 'run_logs', 'api_calls', 'videos', 'video_stats',
    'run_card_payloads', 'settings', 'import_unmapped',
}


def _tables(conn):
    rows = conn.execute(
        "select table_name from information_schema.tables "
        "where table_schema = current_schema()"
    ).fetchall()
    return {r['table_name'] for r in rows}


def test_migrate_applies_once_and_is_idempotent(db):
    # The fixture already migrated, so a further run applies nothing.
    assert migrate(db) == []
    assert migrate(db) == []
    names = [r['name'] for r in db.execute('select name from schema_migrations').fetchall()]
    assert sorted(names) == sorted(path.name for path in MIGRATIONS_DIR.glob('*.sql'))


def test_all_expected_tables_exist(db):
    migrate(db)
    assert EXPECTED_TABLES <= _tables(db)


def test_queue_entry_unique_per_cycle_kind_subject(db):
    migrate(db)
    cycle = db.execute("insert into cycles (started_at) values (now()) returning id").fetchone()['id']
    db.execute(
        "insert into queue_entries (cycle_id, kind, subject_id, position, state) "
        "values (%s, 'set', 21, 1, 'queued')", (cycle,))
    with pytest.raises(psycopg.errors.UniqueViolation):
        db.execute(
            "insert into queue_entries (cycle_id, kind, subject_id, position, state) "
            "values (%s, 'set', 21, 2, 'queued')", (cycle,))


def test_runs_accepts_reconcile_kind(db):
    migrate(db)
    db.execute(
        "insert into runs (kind, trigger, status, dry_run) "
        "values ('reconcile', 'manual', 'queued', true)")


def test_two_services_can_migrate_an_empty_schema_together(connect):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    connections = [connect(), connect()]
    ready = Barrier(2)

    def start(conn):
        ready.wait(timeout=10)
        return migrate(conn)

    with ThreadPoolExecutor(2) as pool:
        applied = list(pool.map(start, connections))
    assert sorted(applied, key=len) == [[], sorted(p.name for p in MIGRATIONS_DIR.glob('*.sql'))]
