from pathlib import Path
from typing import Optional

import psycopg
from psycopg.rows import dict_row

MIGRATIONS_DIR = Path(__file__).parent / 'migrations'


def connect(url: str, schema: Optional[str] = None) -> psycopg.Connection:
    """Autocommit connection. Each statement commits by itself; `with conn.transaction()`
    marks a unit of work. Without autocommit, a plain read would open a transaction that
    later `transaction()` blocks silently join and never commit."""
    options = f'-c search_path={schema}' if schema else None
    return psycopg.connect(url, row_factory=dict_row, options=options, autocommit=True)


def migrate(conn: psycopg.Connection) -> list[str]:
    """Apply unapplied migrations in filename order. Returns the names applied."""
    # One outer transaction: it commits when the run succeeds, so other connections see
    # the schema, and any failure rolls everything back.
    applied = []
    with conn.transaction():
        # Web and worker can both start against an empty schema.
        conn.execute("select pg_advisory_xact_lock(hashtext('tcg-migrations'),hashtext(current_schema()))")
        conn.execute(
            'create table if not exists schema_migrations ('
            ' name text primary key, applied_at timestamptz not null default now())'
        )
        done = {r['name'] for r in conn.execute('select name from schema_migrations').fetchall()}
        for path in sorted(MIGRATIONS_DIR.glob('*.sql')):
            if path.name in done:
                continue
            with conn.transaction():  # savepoint: each migration is still atomic on its own
                conn.execute(path.read_text())
                conn.execute('insert into schema_migrations (name) values (%s)', (path.name,))
            applied.append(path.name)
    return applied
