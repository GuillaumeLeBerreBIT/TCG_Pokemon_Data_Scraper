from pathlib import Path
from typing import Optional

import psycopg
from psycopg.rows import dict_row

MIGRATIONS_DIR = Path(__file__).parent / 'migrations'


def connect(url: str, schema: Optional[str] = None) -> psycopg.Connection:
    options = f'-c search_path={schema}' if schema else None
    return psycopg.connect(url, row_factory=dict_row, options=options)


def migrate(conn: psycopg.Connection) -> list[str]:
    """Apply unapplied migrations in filename order. Returns the names applied."""
    conn.execute(
        'create table if not exists schema_migrations ('
        ' name text primary key, applied_at timestamptz not null default now())'
    )
    done = {r['name'] for r in conn.execute('select name from schema_migrations').fetchall()}
    applied = []
    for path in sorted(MIGRATIONS_DIR.glob('*.sql')):
        if path.name in done:
            continue
        with conn.transaction():
            conn.execute(path.read_text())
            conn.execute('insert into schema_migrations (name) values (%s)', (path.name,))
        applied.append(path.name)
    return applied
