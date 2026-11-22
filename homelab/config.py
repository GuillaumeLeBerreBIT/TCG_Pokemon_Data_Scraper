import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional


@dataclass(frozen=True)
class Settings:
    database_url: str
    data_dir: Path
    dry_run: bool
    tcg_key: Optional[str]
    tcg_host: Optional[str]
    timezone: str


def load_settings(env: Mapping[str, str] = os.environ) -> Settings:
    return Settings(
        database_url=env.get('DATABASE_URL', ''),
        data_dir=Path(env.get('HOMELAB_DATA_DIR', '/srv/pokemon-tcg')),
        dry_run=env.get('HOMELAB_DRY_RUN', '1') != '0',
        tcg_key=env.get('TCG_BEARER') or None,
        tcg_host=env.get('TCG_HOST') or None,
        timezone=env.get('HOMELAB_TIMEZONE', 'Europe/Brussels'),
    )
