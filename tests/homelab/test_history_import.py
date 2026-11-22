import json
import subprocess
from datetime import date
from pathlib import Path

import pytest

from homelab import history_import as hi
from homelab.catalog import sync_catalog
from homelab.tcg_client import RecordedTCGClient

pytestmark = pytest.mark.usefixtures('db')

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'tcg_api'


def _git(repo, *args):
    env = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't',
           'GIT_COMMITTER_EMAIL': 't@t', 'PATH': '/usr/bin:/bin:/usr/local/bin'}
    return subprocess.run(['git', *args], cwd=repo, check=True, capture_output=True, text=True,
                          env=env).stdout


def _state_repo(tmp_path, states):
    repo = tmp_path / 'repo'
    (repo / 'db').mkdir(parents=True)
    _git(repo, 'init', '-q')
    for state in states:
        (repo / 'db' / 'state.json').write_text(json.dumps(state))
        _git(repo, 'add', 'db/state.json')
        _git(repo, 'commit', '-q', '-m', 'state')
    return repo


def test_snapshots_are_taken_before_each_reset(tmp_path):
    repo = _state_repo(tmp_path, [
        {'last_run': '15-08-2026', 'used_expansions': ['A', 'B', 'C']},
        {'last_run': '20-08-2026', 'used_expansions': ['A', 'B', 'C', 'D']},
        {'last_run': '02-09-2026', 'used_expansions': ['E']},  # reset: the list shrank
    ])
    snapshots = hi.read_state_history(repo)
    assert snapshots == [
        hi.MonthSnapshot(month=date(2026, 8, 1), used_names=['A', 'B', 'C', 'D']),
        hi.MonthSnapshot(month=date(2026, 9, 1), used_names=['E']),
    ]


def test_names_map_through_slug_normalisation(db, clock):
    sync_catalog(db, RecordedTCGClient(FIXTURES), clock)
    result = hi.map_names(db, ['Play! Pokémon Prize Pack Series Nine', 'Mega Evolution', 'Nonexistent Set'])
    assert result.mapped['Play! Pokémon Prize Pack Series Nine'] == 743
    assert result.mapped['Mega Evolution'] == 230  # the set, not the series
    assert result.unmapped == ['Nonexistent Set']


def test_live_runs_blocked_until_unmapped_names_are_resolved(db, clock):
    sync_catalog(db, RecordedTCGClient(FIXTURES), clock)
    snapshots = [hi.MonthSnapshot(month=date(2026, 8, 1), used_names=['Mega Evolution', 'Unknown X'])]
    report = hi.import_history(db, snapshots)
    assert report.mapped == 1 and report.unmapped == 1
    assert hi.live_run_blockers(db) == ['Unknown X']

    hi.resolve_unmapped(db, 'Unknown X', 230)
    assert hi.live_run_blockers(db) == []
