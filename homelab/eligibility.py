"""Which expansions may be published. Pure functions over API-shaped rows."""
from datetime import date, datetime
from typing import Mapping, Optional


def _parse_release(value) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    return datetime.strptime(value, '%Y-%m-%d').date()


def ineligible_reason(row: Mapping, today: date) -> Optional[str]:
    """Return why a set cannot be published yet, or None when it is eligible.

    `cards_total` is deliberately ignored: released sets can report 0 cards, and
    the real check is the card count of the fetched list (see the selector).
    """
    if not row.get('logo'):
        return 'no_logo'
    try:
        released = _parse_release(row.get('released_at'))
    except ValueError:
        return 'bad_release_date'
    if released is not None and released > today:
        return 'future_release'
    return None
