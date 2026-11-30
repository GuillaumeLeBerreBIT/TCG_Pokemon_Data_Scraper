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

from homelab import drafts, history_import, runs, schedule, selector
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
                                     mark_upload_uncertain, reconcile_uncertain)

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
    elif outcome == 'ambiguous':
        runs.finish_run(deps.conn, run.id, 'failed', error='Multiple possible uploads. Review the channel before reconciling again.')
    else:
        runs.log(deps.conn, run.id, 'info', 'no matching upload found; the video stays uncertain')
        runs.finish_run(deps.conn, run.id, 'failed', error='no matching upload found')


def recover_interrupted(conn):
    with conn.transaction():
        mark_orphans_uncertain(conn)
        # Older installations could commit a remote outcome before finishing its run.
        conn.execute("update queue_entries q set state='published' from videos v join runs r on r.id=v.run_id "
                     "where v.state='confirmed' and v.counts_toward_coverage and r.status='running' "
                     "and q.id=coalesce((r.context->>'queue_entry_id')::int,r.queue_entry_id) and q.state='held'")
        conn.execute("update run_stages s set status=case when v.state='confirmed' then 'succeeded' "
                     "else 'failed' end,finished_at=now() from videos v join runs r on r.id=v.run_id "
                     "where s.run_id=r.id and r.status='running' and s.status='running' "
                     "and s.name in ('upload','confirm') and v.state in ('confirmed','uncertain')")
        conn.execute("update runs r set status=case when v.state='confirmed' then 'succeeded' "
                     "else 'uncertain' end, finished_at=now() from videos v where v.run_id=r.id "
                     "and r.status='running' and v.state in ('confirmed','uncertain')")
        conn.execute("update run_stages set status='skipped',finished_at=now() where status='running' "
                     "and run_id in (select id from runs where status='running')")
        conn.execute("update runs set status='queued' where status='running'")


def process_run(deps, run):
    """Dispatch a claimed job through the same entry point in the worker and rehearsals."""
    conn = deps.conn
    try:
        if run.dry_run != deps.settings.dry_run:
            raise ValueError('Run mode differs from the worker. Restore its original mode before retrying.')
        if run.kind == 'catalog_sync':
            run_catalog_sync(deps, run)
        elif run.kind == 'reconcile':
            run_reconcile(deps, run)
        elif (run.kind == 'set' and 'draft_id' not in run.context and not run.dry_run
              and history_import.live_run_blockers(conn)):
            runs.finish_run(conn, run.id, 'skipped', error='Resolve the unmapped names in History first.')
            if entry_id := run.context.get('queue_entry_id'):
                selector.release(conn, entry_id, to_top=True)
        else:
            execute_run(deps, run)
    except Exception as exc:
        log.exception('run %s failed', run.id)
        with conn.transaction():
            delivery = conn.execute("select id,state from videos where run_id=%s", (run.id,)).fetchone()
            if delivery:
                if delivery['state'] == 'uploading':
                    mark_upload_uncertain(conn, delivery['id'], f'Interrupted upload: {exc}')
                return
            conn.execute("update run_stages set status='failed',finished_at=now(),error_class='unknown' "
                         "where run_id=%s and status='running'", (run.id,))
            runs.finish_run(conn, run.id, 'failed', error=str(exc))
    finally:
        attempt = runs.run_detail(conn, run.id).run
        if attempt.status in ('failed', 'skipped') and attempt.context.get('draft_id'):
            with conn.transaction():
                draft_id = attempt.context['draft_id']
                drafts.render_failed(conn, draft_id)
                conn.execute("update drafts set state='ready' where id=%s and state='waiting' "
                             "and current_version_id=%s", (draft_id, attempt.context.get('version_id')))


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

    recover_interrupted(conn)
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
        if schedule.worker_paused(conn):
            heartbeat(conn, clock)
            clock_time.sleep(TICK_SECONDS)
            continue
        maybe_prune(conn, clock, settings.data_dir)
        heartbeat(conn, clock)
        run = runs.claim_next_run(conn, clock)
        if run is None:
            clock_time.sleep(TICK_SECONDS)
            continue
        process_run(deps, run)
    log.info('worker stopped')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
