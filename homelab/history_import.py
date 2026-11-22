"""Import the monthly publishing history from the old repo's db/state.json git history.

A reset is a commit whose used-names list is shorter than the one before it. The state
just before a reset is that month's total. Live runs are blocked while any name from the
history cannot be mapped to a catalog set.
"""
import json
import subprocess
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Optional

from psycopg.types.json import Jsonb


@dataclass(frozen=True)
class MonthSnapshot:
    month: date
    used_names: list


@dataclass(frozen=True)
class MapResult:
    mapped: dict
    unmapped: list


@dataclass(frozen=True)
class ImportReport:
    months: int
    mapped: int
    unmapped: int


def _normalise(text: str) -> str:
    return ''.join(ch for ch in text.casefold() if ch.isalnum())


def _snapshot(state: dict) -> Optional[MonthSnapshot]:
    try:
        last_run = datetime.strptime(state['last_run'], '%d-%m-%Y').date()
    except (KeyError, TypeError, ValueError):
        return None
    return MonthSnapshot(month=last_run.replace(day=1), used_names=list(state.get('used_expansions', [])))


def read_state_history(repo_path: Path) -> list:
    """One snapshot per monthly reset, plus the current month last."""
    shas = subprocess.run(
        ['git', '-C', str(repo_path), 'log', '--reverse', '--format=%H', '--', 'db/state.json'],
        check=True, capture_output=True, text=True).stdout.split()
    snapshots = []
    previous = None
    for sha in shas:
        content = subprocess.run(
            ['git', '-C', str(repo_path), 'show', f'{sha}:db/state.json'],
            check=True, capture_output=True, text=True).stdout
        state = json.loads(content)
        used = state.get('used_expansions', [])
        if previous is not None and len(used) < len(previous.get('used_expansions', [])):
            snapshot = _snapshot(previous)
            if snapshot is not None:
                snapshots.append(snapshot)
        previous = state
    if previous is not None:
        snapshot = _snapshot(previous)
        if snapshot is not None:
            snapshots.append(snapshot)
    return snapshots


def map_names(conn, names: list) -> MapResult:
    index = {}
    for row in conn.execute("select id, name, slug from expansions order by id").fetchall():
        for key in (row['name'], row['slug']):
            if key:
                index.setdefault(_normalise(key), row['id'])
    mapped, unmapped = {}, []
    for name in names:
        expansion_id = index.get(_normalise(name))
        if expansion_id is None:
            unmapped.append(name)
        else:
            mapped[name] = expansion_id
    return MapResult(mapped=mapped, unmapped=unmapped)


def _monthly_totals(snapshots: list) -> dict:
    """Several resets can fall in one month; the last total seen for a month wins."""
    totals = {}
    for snap in snapshots:
        totals[snap.month.isoformat()] = len(snap.used_names)
    return totals


def import_history(conn, snapshots: list) -> ImportReport:
    all_names = sorted({name for snap in snapshots for name in snap.used_names})
    result = map_names(conn, all_names)
    current = snapshots[-1] if snapshots else None
    with conn.transaction():
        conn.execute(
            "insert into settings (key, value) values ('history_totals', %s) "
            "on conflict (key) do update set value = excluded.value",
            (Jsonb([{'month': month, 'total': total}
                    for month, total in _monthly_totals(snapshots).items()]),))
        for name in result.unmapped:
            conn.execute(
                "insert into import_unmapped (name, month) values (%s, %s) "
                "on conflict (name) do nothing", (name, current.month if current else None))
        if current is not None:
            subjects = []
            for name in current.used_names:
                expansion_id = result.mapped.get(name)
                if expansion_id is not None and expansion_id not in subjects:
                    subjects.append(expansion_id)
            if subjects:
                cycle = conn.execute(
                    "insert into cycles (started_at) values (now()) returning id").fetchone()['id']
                for position, subject_id in enumerate(subjects, start=1):
                    conn.execute(
                        "insert into queue_entries (cycle_id, kind, subject_id, position, state) "
                        "values (%s, 'set', %s, %s, 'published')",
                        (cycle, subject_id, position))
    return ImportReport(months=len(snapshots), mapped=len(result.mapped),
                        unmapped=len(result.unmapped))


def live_run_blockers(conn) -> list:
    rows = conn.execute(
        "select name from import_unmapped where resolved_expansion_id is null order by name"
    ).fetchall()
    return [r['name'] for r in rows]


def resolve_unmapped(conn, name: str, expansion_id: int) -> None:
    with conn.transaction():
        conn.execute("update import_unmapped set resolved_expansion_id = %s where name = %s",
                     (expansion_id, name))
