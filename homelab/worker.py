"""Worker process: ticks the scheduler, then runs queued runs one at a time.

    python -m homelab.worker                 # run the loop (live or dry-run per HOMELAB_DRY_RUN)
    python -m homelab.worker --seed-recorded # dry-run seeding: sync the catalog from fixtures
"""
import argparse
import logging
import random
import signal
import time as clock_time
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from homelab import history_import, runs
from homelab.budget import BudgetExceeded, BudgetGate
from homelab.catalog import SyncInterrupted, sync_catalog
from homelab.clock import SystemClock
from homelab.config import load_settings
from homelab.db import connect, migrate
from homelab.pipeline import PipelineDeps, default_renderer, execute_run
from homelab.retention import prune
from homelab.scheduler import on_tick
from homelab.tcg_client import DEFAULT_FIXTURES, RecordedTCGClient, make_client
from homelab.youtube_service import (NoopUploader, YouTubeUploader, mark_orphans_uncertain,
                                     reconcile_uncertain)

TICK_SECONDS = 15
log = logging.getLogger('homelab.worker')


def run_catalog_sync(deps: PipelineDeps, run: runs.Run) -> None:
    pages = {int(k): v for k, v in (run.context.get('pages') or {}).items()}
    try:
        sync_catalog(deps.conn, deps.tcg, deps.clock, run_id=run.id, resume_pages=pages)
    except SyncInterrupted as exc:
        if isinstance(exc.cause, BudgetExceeded):
            # Keep the pages already fetched; the resumed sync will skip them.
            runs.set_context(deps.conn, run.id,
                             pages={str(k): v for k, v in exc.pages.items()})
            runs.wait_for_budget(deps.conn, run.id, exc.cause.retry_at)
        else:
            runs.finish_run(deps.conn, run.id, 'failed', error=f'catalog sync: {exc.cause}')
        return
    runs.finish_run(deps.conn, run.id, 'succeeded')


def run_reconcile(deps: PipelineDeps, run: runs.Run) -> None:
    """Look for the upload of an uncertain video. Never re-uploads."""
    outcome = reconcile_uncertain(deps.conn, deps.uploader, deps.clock, run.context['video_id'])
    if outcome == 'confirmed':
        runs.finish_run(deps.conn, run.id, 'succeeded')
    else:
        runs.log(deps.conn, run.id, 'info', 'no matching upload found; the video stays uncertain')
        runs.finish_run(deps.conn, run.id, 'failed', error='no matching upload found')


def heartbeat(conn, clock) -> None:
    with conn.transaction():
        conn.execute(
            "insert into settings (key, value) values ('worker_heartbeat', %s) "
            "on conflict (key) do update set value = excluded.value",
            (Jsonb(clock.now().isoformat()),))


def maybe_prune(conn, clock, data_dir) -> None:
    """Retention once per Brussels day."""
    today = clock.now().astimezone(ZoneInfo('Europe/Brussels')).date().isoformat()
    row = conn.execute("select value from settings where key = 'prune_last_day'").fetchone()
    if row is not None and row['value'] == today:
        return
    report = prune(conn, clock, data_dir)
    log.info('retention: %s videos, %s payloads, %s image folders',
             report.videos_deleted, report.payloads_deleted, report.image_folders_deleted)
    with conn.transaction():
        conn.execute(
            "insert into settings (key, value) values ('prune_last_day', %s) "
            "on conflict (key) do update set value = excluded.value", (Jsonb(today),))


def seed_recorded(conn, clock) -> int:
    result = sync_catalog(conn, RecordedTCGClient(DEFAULT_FIXTURES), clock)
    print(f'seeded catalog from fixtures: {result.expansions} expansions')
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog='homelab.worker')
    parser.add_argument('--seed-recorded', action='store_true',
                        help='sync the catalog from recorded fixtures, then exit')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)

    settings = load_settings()
    clock = SystemClock()

    def connect_fn():
        return connect(settings.database_url)

    conn = connect_fn()
    migrate(conn)
    if args.seed_recorded:
        return seed_recorded(conn, clock)

    mark_orphans_uncertain(conn)
    gate = BudgetGate(connect_fn, clock)
    deps = PipelineDeps(
        conn=conn, clock=clock, settings=settings,
        tcg=make_client(settings, gate),
        uploader=NoopUploader() if settings.dry_run else YouTubeUploader(conn),
        renderer=default_renderer(settings), rng=random.Random(),
    )

    stop = {'requested': False}

    def request_stop(signum, frame):
        stop['requested'] = True
        log.info('stop requested; finishing the current run')

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    last_checked = clock.now()
    log.info('worker started (dry_run=%s)', settings.dry_run)
    while not stop['requested']:
        last_checked = on_tick(deps, last_checked)
        maybe_prune(conn, clock, settings.data_dir)
        heartbeat(conn, clock)
        run = runs.claim_next_run(conn, clock)
        if run is None:
            clock_time.sleep(TICK_SECONDS)
            continue
        try:
            if run.kind == 'catalog_sync':
                run_catalog_sync(deps, run)
            elif run.kind == 'reconcile':
                run_reconcile(deps, run)
            elif not settings.dry_run and history_import.live_run_blockers(conn):
                runs.finish_run(conn, run.id, 'skipped',
                                error='history import has unresolved names; see the dashboard')
            else:
                execute_run(deps, run)
        except Exception as exc:  # a bug must not kill the loop silently; record and continue
            log.exception('run %s crashed', run.id)
            # If an upload had started, the outcome is unknown: never report that as a plain failure.
            uploading = conn.execute(
                "select count(*) as n from videos where run_id = %s and state = 'uploading'",
                (run.id,)).fetchone()['n']
            status = 'uncertain' if uploading else 'failed'
            if uploading:
                conn.execute("update videos set state = 'uncertain' where run_id = %s "
                             "and state = 'uploading'", (run.id,))
            runs.finish_run(conn, run.id, status, error=f'unexpected: {exc}')
    log.info('worker stopped')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
