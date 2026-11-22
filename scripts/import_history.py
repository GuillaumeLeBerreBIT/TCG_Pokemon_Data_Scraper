"""Read the monthly publishing history from the old repo's git history.

    python scripts/import_history.py /path/to/TCG_Pokemon_Data_Scraper          # dry run: prints only
    python scripts/import_history.py /path/to/TCG_Pokemon_Data_Scraper --apply  # writes to DATABASE_URL

Run `python -m homelab.worker --seed-recorded` (or a live catalog sync) first so names can map.
"""
import argparse
from pathlib import Path

from homelab import history_import as hi
from homelab.config import load_settings
from homelab.db import connect, migrate


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('repo', type=Path)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)

    snapshots = hi.read_state_history(args.repo)
    for snap in snapshots:
        print(f'{snap.month.isoformat()}  {len(snap.used_names):>4} sets')
    if not args.apply:
        print('dry run: nothing written (pass --apply to import)')
        return 0

    conn = connect(load_settings().database_url)
    migrate(conn)
    report = hi.import_history(conn, snapshots)
    print(f'months={report.months} mapped={report.mapped} unmapped={report.unmapped}')
    blockers = hi.live_run_blockers(conn)
    if blockers:
        print('live runs stay blocked until these are resolved:')
        for name in blockers:
            print(f'  - {name}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
