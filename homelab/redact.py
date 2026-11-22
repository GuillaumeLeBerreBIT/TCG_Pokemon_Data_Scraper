"""Mask secrets in anything written to run logs or shown in the dashboard."""
from typing import Mapping

MIN_LENGTH = 6  # shorter values are too likely to match ordinary text
MASK = '***'
_SECRET_SUFFIXES = ('_REFRESH_TOKEN', '_CLIENT_SECRET', '_API_KEY', '_TOKEN', '_BEARER')
_secrets: set = set()


def register_secret(value: str) -> None:
    if value and len(value) >= MIN_LENGTH:
        _secrets.add(value)


def register_from_env(env: Mapping[str, str]) -> None:
    for key, value in env.items():
        if key.endswith(_SECRET_SUFFIXES) or key == 'DATABASE_URL':
            register_secret(value)


def clear() -> None:
    _secrets.clear()


def redact(text: str) -> str:
    for secret in sorted(_secrets, key=len, reverse=True):
        text = text.replace(secret, MASK)
    return text
