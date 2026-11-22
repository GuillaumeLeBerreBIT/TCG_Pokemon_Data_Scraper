import ipaddress
import os
import socket
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

from homelab.clock import FakeClock
from homelab.db import migrate

_LOCAL_HOSTS = {'127.0.0.1', 'localhost', '::1'}
_real_connect = socket.socket.connect


def _is_local(address) -> bool:
    if isinstance(address, (str, bytes)):  # AF_UNIX path
        return True
    host = address[0]
    if host in _LOCAL_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _guarded_connect(self, address):
    if not _is_local(address):
        raise AssertionError(f'Network forbidden: {address!r}')
    return _real_connect(self, address)


@pytest.fixture(autouse=True)
def forbid_network():
    """Only loopback (local Postgres) is reachable; everything else is blocked."""
    with patch('socket.socket.connect', _guarded_connect), patch(
        'requests.sessions.Session.request',
        side_effect=AssertionError('Network forbidden'),
    ):
        yield


@pytest.fixture
def clock():
    return FakeClock(datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc))


@pytest.fixture
def db_schema():
    url = os.environ.get('TEST_DATABASE_URL')
    if not url:
        pytest.skip('TEST_DATABASE_URL is not set; start the dev database '
                    '(docker compose -f docker-compose.dev.yml up -d db) and '
                    'export TEST_DATABASE_URL=postgresql://tcg:tcg@localhost:5433/tcg')
    schema = f'test_{uuid.uuid4().hex[:12]}'
    admin = psycopg.connect(url, autocommit=True)
    admin.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
    try:
        yield url, schema
    finally:
        admin.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
        admin.close()


@pytest.fixture
def connect(db_schema):
    url, schema = db_schema
    opened = []

    def _connect():
        conn = psycopg.connect(
            url, row_factory=dict_row,
            options=f'-c search_path={schema}', autocommit=True,
        )
        opened.append(conn)
        return conn

    yield _connect
    for conn in opened:
        if not conn.closed:
            conn.close()


@pytest.fixture
def db(connect):
    conn = connect()
    migrate(conn)
    yield conn
