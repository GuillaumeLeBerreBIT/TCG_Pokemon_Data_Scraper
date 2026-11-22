from datetime import datetime, timedelta, timezone
from pathlib import Path

from homelab.clock import FakeClock, SystemClock
from homelab.config import load_settings


def test_defaults():
    s = load_settings({})
    assert s.dry_run is True
    assert s.data_dir == Path('/srv/pokemon-tcg')
    assert s.tcg_key is None and s.tcg_host is None


def test_dry_run_off_and_database_url():
    s = load_settings({'HOMELAB_DRY_RUN': '0', 'DATABASE_URL': 'x'})
    assert s.dry_run is False
    assert s.database_url == 'x'


def test_fake_clock_advance():
    start = datetime(2026, 11, 22, 12, tzinfo=timezone.utc)
    c = FakeClock(start)
    c.advance(timedelta(hours=1))
    assert c.now() == start + timedelta(hours=1)


def test_system_clock_is_tz_aware_utc():
    assert SystemClock().now().utcoffset() == timedelta(0)


def test_clock_fixture(clock):
    assert clock.now() == datetime(2026, 11, 22, 12, tzinfo=timezone.utc)
