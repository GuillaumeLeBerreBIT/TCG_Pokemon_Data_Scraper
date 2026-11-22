import json
from datetime import date
from pathlib import Path

import pytest

from homelab.eligibility import ineligible_reason

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'tcg_api' / 'episodes_page1.json'
TODAY = date(2026, 11, 22)


def _row(name):
    return next(e for e in json.loads(FIXTURE.read_text())['data'] if e['name'] == name)


@pytest.mark.parametrize('name, expected', [
    ('Flowing Fists', 'future_release'),   # released 2027-02-05
    ('Delta Reign', None),                 # cards_total=0 but released and has a logo: eligible
    ('Mega Evolution', None),
])
def test_fixture_rows(name, expected):
    assert ineligible_reason(_row(name), TODAY) == expected


def test_missing_logo_is_ineligible():
    assert ineligible_reason({'logo': None, 'released_at': '2025-01-01'}, TODAY) == 'no_logo'
    assert ineligible_reason({'released_at': '2025-01-01'}, TODAY) == 'no_logo'


def test_null_release_date_is_eligible():
    assert ineligible_reason({'logo': 'https://x/l.png', 'released_at': None}, TODAY) is None


def test_release_today_is_eligible_and_tomorrow_is_not():
    assert ineligible_reason({'logo': 'x', 'released_at': '2026-11-22'}, TODAY) is None
    assert ineligible_reason({'logo': 'x', 'released_at': '2026-11-23'}, TODAY) == 'future_release'


def test_unparseable_release_date():
    assert ineligible_reason({'logo': 'x', 'released_at': 'soon'}, TODAY) == 'bad_release_date'
