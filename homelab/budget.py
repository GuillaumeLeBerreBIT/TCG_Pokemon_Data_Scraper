"""Rolling 24h TCG API budget gate with a per-minute throttle.

Every TCG call is reserved in its own committed transaction before it is sent.
A reserved call counts even if it never completes (crash, timeout), so the
budget can only be under-used, never overspent.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Literal, Optional
from zoneinfo import ZoneInfo

# Constant advisory-lock key serialising reservations across processes and threads.
_BUDGET_LOCK_KEY = 0x7C6B0D9E


class BudgetExceeded(Exception):
    def __init__(self, reason: Literal['daily', 'rate'], retry_at: datetime):
        super().__init__(f'TCG budget exceeded ({reason}); retry at {retry_at.isoformat()}')
        self.reason = reason
        self.retry_at = retry_at


@dataclass(frozen=True)
class Usage:
    last_24h: int
    last_minute: int
    today: int
    month: int
    daily_limit: int
    warn: bool
    window_resets_at: Optional[datetime]


class BudgetGate:
    def __init__(self, connect: Callable, clock, daily_limit: int = 90,
                 per_minute_limit: int = 20, warn_at: int = 70,
                 timezone_name: str = 'Europe/Brussels'):
        self._connect = connect
        self._clock = clock
        self._daily_limit = daily_limit
        self._per_minute_limit = per_minute_limit
        self._warn_at = warn_at
        self._tz = ZoneInfo(timezone_name)

    def reserve(self, *, endpoint: str, run_id: Optional[int] = None) -> int:
        now = self._clock.now()
        day_ago = now - timedelta(hours=24)
        minute_ago = now - timedelta(seconds=60)
        with self._connect() as conn, conn.transaction():
            # The lock lives until this transaction ends, so the count and the insert are atomic.
            conn.execute('select pg_advisory_xact_lock(%s)', (_BUDGET_LOCK_KEY,))
            day_rows = conn.execute(
                "select ts from api_calls where provider = 'tcg' and ts > %s order by ts",
                (day_ago,)).fetchall()
            if len(day_rows) >= self._daily_limit:
                oldest = day_rows[0]['ts']
                raise BudgetExceeded('daily', oldest + timedelta(hours=24))
            minute_rows = [r for r in day_rows if r['ts'] > minute_ago]
            if len(minute_rows) >= self._per_minute_limit:
                oldest = minute_rows[0]['ts']
                raise BudgetExceeded('rate', oldest + timedelta(seconds=60))
            row = conn.execute(
                "insert into api_calls (ts, provider, endpoint, run_id) "
                "values (%s, 'tcg', %s, %s) returning id",
                (now, endpoint, run_id)).fetchone()
            return row['id']

    def complete(self, call_id: int, status_code: Optional[int], ok: bool) -> None:
        with self._connect() as conn:
            conn.execute(
                'update api_calls set status_code = %s, ok = %s where id = %s',
                (status_code, ok, call_id))

    def usage(self) -> Usage:
        now = self._clock.now()
        local_now = now.astimezone(self._tz)
        local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        day_start = local_midnight.astimezone(timezone.utc)
        month_start = local_midnight.replace(day=1).astimezone(timezone.utc)
        day_ago = now - timedelta(hours=24)
        minute_ago = now - timedelta(seconds=60)
        with self._connect() as conn:
            rows = conn.execute(
                "select ts from api_calls where provider = 'tcg' and ts > %s order by ts",
                (min(day_ago, month_start),)).fetchall()
        last_24h = [r['ts'] for r in rows if r['ts'] > day_ago]
        last_24h_count = len(last_24h)
        return Usage(
            last_24h=last_24h_count,
            last_minute=sum(1 for ts in last_24h if ts > minute_ago),
            today=sum(1 for r in rows if r['ts'] >= day_start),
            month=sum(1 for r in rows if r['ts'] >= month_start),
            daily_limit=self._daily_limit,
            warn=last_24h_count >= self._warn_at,
            window_resets_at=(last_24h[0] + timedelta(hours=24)) if last_24h else None,
        )
