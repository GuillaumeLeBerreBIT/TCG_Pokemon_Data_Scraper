"""One set run: pick -> fetch -> render. Upload and confirm are added in Task 10.

A run's stage results live in `run.context`, so a retried run skips stages that
already produced their output and makes no new TCG calls for them.
"""
import random
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from psycopg.types.json import Jsonb

from app.cards import build_cards_dict
from homelab import runs, selector
from homelab.budget import BudgetExceeded
from homelab.clock import Clock
from homelab.config import Settings
from homelab.youtube_service import Uploader, retention_date

MIN_CARDS = 15


class DriveError(Exception):
    """Music or other Google Drive asset could not be used for rendering."""


@dataclass(frozen=True)
class RenderInput:
    expansion_name: str
    logo_path: str
    cards: dict


@dataclass(frozen=True)
class RenderOutput:
    video_path: str
    full_name: str
    song_name: str
    card_count: int


@dataclass
class PipelineDeps:
    conn: object
    clock: Clock
    settings: Settings
    tcg: object
    uploader: Uploader
    renderer: Callable[[RenderInput], RenderOutput]
    rng: random.Random


class _StageError(Exception):
    def __init__(self, error_class: str, message: str):
        super().__init__(message)
        self.error_class = error_class


def default_renderer(settings: Settings) -> Callable[[RenderInput], RenderOutput]:
    """Production renderer: wraps app/VideoCreation.

    Imported lazily so the homelab web app and tests do not need the video stack.
    """
    def render(render_input: RenderInput) -> RenderOutput:
        from app.VideoCreation import VideoCreation  # heavy import, deferred on purpose
        creator = VideoCreation(expansion=render_input.expansion_name,
                                expansion_image_path=render_input.logo_path,
                                cards_dict=render_input.cards)
        video_path, full_name, song_name, card_count = creator.build_clip()
        return RenderOutput(video_path=video_path, full_name=full_name,
                            song_name=song_name, card_count=card_count)
    return render


def execute_run(deps: PipelineDeps, run: runs.Run) -> None:
    run = _reload(deps, run)  # act on stored state, never on a stale copy from claim time
    if run.status != 'running':
        return  # finished, waiting or uncertain runs are not resumed here
    if run.kind != 'set':
        runs.finish_run(deps.conn, run.id, 'failed', error=f'unsupported kind {run.kind}')
        return
    if 'expansion_id' not in run.context and not _pick(deps, run):
        return
    run = _reload(deps, run)
    if 'cards' not in run.context and not _fetch(deps, run):
        return
    run = _reload(deps, run)
    if 'video_path' not in run.context and not _render(deps, run):
        return
    _publish(deps, _reload(deps, run))


def _reload(deps: PipelineDeps, run: runs.Run) -> runs.Run:
    return runs.run_detail(deps.conn, run.id).run


def _pick(deps: PipelineDeps, run: runs.Run) -> bool:
    conn = deps.conn
    stage = runs.start_stage(conn, run.id, 'pick')
    if run.queue_entry_id is not None:  # retry: inherit the held entry of the failed attempt
        row = conn.execute("select subject_id from queue_entries where id = %s",
                           (run.queue_entry_id,)).fetchone()
        expansion_id, queue_entry_id = row['subject_id'], run.queue_entry_id
    elif run.subject_id is not None:
        expansion_id = run.subject_id
        queue_entry_id = _open_entry_for(conn, expansion_id)
    else:
        entry = selector.pick_next(conn, deps.clock, deps.rng)
        if entry is None:
            runs.finish_stage(conn, stage, 'skipped')
            runs.log(conn, run.id, 'info', 'nothing to publish', stage='pick')
            runs.finish_run(conn, run.id, 'skipped')
            return False
        expansion_id, queue_entry_id = entry.subject_id, entry.id
    if not _set_expansion(deps, run, expansion_id, queue_entry_id):
        runs.finish_stage(conn, stage, 'failed', 'unknown')
        runs.finish_run(conn, run.id, 'failed', error=f'unknown expansion {expansion_id}')
        return False
    runs.finish_stage(conn, stage, 'succeeded')
    return True


def _set_expansion(deps: PipelineDeps, run: runs.Run, expansion_id: int,
                   queue_entry_id: Optional[int]) -> bool:
    row = deps.conn.execute(
        "select raw from expansions where id = %s", (expansion_id,)).fetchone()
    if row is None:
        return False
    raw = row['raw']
    runs.set_context(deps.conn, run.id, expansion_id=expansion_id,
                     expansion_name=raw.get('name') or str(expansion_id),
                     logo_url=raw.get('logo'), queue_entry_id=queue_entry_id)
    return True


def _fetch(deps: PipelineDeps, run: runs.Run) -> bool:
    """Fetch the card list for the current set. An unusable set is skipped in the queue
    and the next pick is tried. Every attempt that reaches the TCG spends one gated call."""
    conn = deps.conn
    while True:
        run = _reload(deps, run)
        ctx = run.context
        stage = runs.start_stage(conn, run.id, 'fetch')
        try:
            payload = deps.tcg.list_cards(ctx['expansion_id'], run_id=run.id)
        except BudgetExceeded as exc:
            runs.finish_stage(conn, stage, 'waiting')
            runs.wait_for_budget(conn, run.id, exc.retry_at)
            return False
        except Exception as exc:
            runs.finish_stage(conn, stage, 'failed', 'tcg_api')
            runs.finish_run(conn, run.id, 'failed', error=f'card list failed: {exc}')
            return False

        _store_payload(conn, run.id, payload)
        images_dir = deps.settings.data_dir / 'images' / str(run.id)
        images_dir.mkdir(parents=True, exist_ok=True)
        cards = build_cards_dict(payload.get('data') or [], str(images_dir), deps.tcg.fetch_image)
        logo_path = str(images_dir / f"{ctx['expansion_id']}_LOGO.png")

        reason = None
        if not ctx.get('logo_url'):
            reason = 'no_logo'
        elif len(cards) < MIN_CARDS:
            reason = f'too_few_cards ({len(cards)})'
        if reason is None:
            Path(logo_path).write_bytes(deps.tcg.fetch_image(ctx['logo_url']))
            runs.set_context(conn, run.id, cards=cards, logo_path=logo_path, fetched=True)
            runs.finish_stage(conn, stage, 'succeeded')
            return True

        runs.finish_stage(conn, stage, 'skipped')
        runs.log(conn, run.id, 'info',
                 f"set {ctx['expansion_id']} unusable ({reason}); trying the next set", stage='fetch')
        if ctx.get('queue_entry_id') is not None:
            selector.skip(conn, ctx['queue_entry_id'])
        entry = selector.pick_next(conn, deps.clock, deps.rng)
        if entry is None:
            runs.log(conn, run.id, 'info', 'nothing to publish', stage='fetch')
            runs.finish_run(conn, run.id, 'skipped')
            return False
        if not _set_expansion(deps, run, entry.subject_id, entry.id):
            runs.finish_run(conn, run.id, 'failed', error=f'unknown expansion {entry.subject_id}')
            return False


def _store_payload(conn, run_id: int, payload: dict) -> None:
    with conn.transaction():
        conn.execute(
            "insert into run_card_payloads (run_id, payload) values (%s, %s) "
            "on conflict (run_id) do update set payload = excluded.payload, created_at = now()",
            (run_id, Jsonb(payload)))


def _render(deps: PipelineDeps, run: runs.Run) -> bool:
    conn = deps.conn
    ctx = run.context
    stage = runs.start_stage(conn, run.id, 'render')
    try:
        output = deps.renderer(RenderInput(expansion_name=ctx['expansion_name'],
                                           logo_path=ctx['logo_path'], cards=ctx['cards']))
    except DriveError as exc:
        return _fail_stage(conn, run, stage, 'drive', exc)
    except Exception as exc:
        return _fail_stage(conn, run, stage, 'render', exc)

    videos = deps.settings.data_dir / 'videos'
    videos.mkdir(parents=True, exist_ok=True)
    destination = videos / f'{run.id}.mp4'
    shutil.move(output.video_path, destination)
    runs.set_context(conn, run.id, video_path=str(destination), full_name=output.full_name,
                     song_name=output.song_name, card_count=output.card_count)
    runs.finish_stage(conn, stage, 'succeeded')
    return True


def _fail_stage(conn, run: runs.Run, stage: int, error_class: str, exc: Exception) -> bool:
    runs.finish_stage(conn, stage, 'failed', error_class)
    runs.log(conn, run.id, 'error', f'{error_class}: {exc}')
    runs.finish_run(conn, run.id, 'failed', error=f'{error_class}: {exc}')
    return False


def _open_entry_for(conn, subject_id: int) -> Optional[int]:
    """A manual run counts toward coverage only when the set is still queued in the open cycle.
    Such an entry is held for this run."""
    row = conn.execute(
        "select q.id from queue_entries q join cycles c on c.id = q.cycle_id "
        "where c.closed_at is null and q.subject_id = %s and q.state = 'queued' "
        "order by q.position limit 1", (subject_id,)).fetchone()
    if row is None:
        return None
    with conn.transaction():
        conn.execute("update queue_entries set state = 'held' where id = %s", (row['id'],))
    return row['id']


def _publish(deps: PipelineDeps, run: runs.Run) -> None:
    """Upload and confirm. The video row is committed as 'uploading' before the upload starts,
    so a crash leaves a visible marker instead of an invisible duplicate risk."""
    conn = deps.conn
    ctx = run.context
    entry_id = ctx.get('queue_entry_id')

    if run.dry_run:
        stage = runs.start_stage(conn, run.id, 'upload')
        runs.finish_stage(conn, stage, 'skipped')
        runs.log(conn, run.id, 'info', 'dry run: upload skipped', stage='upload')
        if entry_id is not None:
            selector.move_to_back(conn, entry_id)  # rehearsal rotates the queue; nothing is published
        runs.finish_run(conn, run.id, 'succeeded')
        return

    existing = conn.execute("select id, state from videos where run_id = %s", (run.id,)).fetchone()
    if existing is not None:
        # Never upload twice for one run. A confirmed video means the run is done.
        if existing['state'] == 'confirmed':
            runs.finish_run(conn, run.id, 'succeeded')
        else:
            runs.finish_run(conn, run.id, 'uncertain',
                            error='upload state unknown; reconcile before retrying')
        return

    counts = entry_id is not None
    with conn.transaction():
        video_id = conn.execute(
            "insert into videos (run_id, kind, subject_id, state, file_path, "
            "counts_toward_coverage) values (%s, 'set', %s, 'uploading', %s, %s) returning id",
            (run.id, ctx['expansion_id'], ctx['video_path'], counts)).fetchone()['id']
    runs.set_context(conn, run.id, counts_toward_coverage=counts)

    stage = runs.start_stage(conn, run.id, 'upload')
    try:
        youtube_id = deps.uploader.upload(video_path=ctx['video_path'], full_name=ctx['full_name'],
                                          song_name=ctx['song_name'], card_count=ctx['card_count'])
    except Exception as exc:
        with conn.transaction():
            conn.execute("update videos set state = 'uncertain' where id = %s", (video_id,))
        runs.finish_stage(conn, stage, 'failed', 'youtube')
        runs.log(conn, run.id, 'error', f'upload failed: {exc}', stage='upload')
        runs.finish_run(conn, run.id, 'uncertain', error=f'youtube: {exc}')
        return
    runs.finish_stage(conn, stage, 'succeeded')

    stage = runs.start_stage(conn, run.id, 'confirm')
    with conn.transaction():
        conn.execute(
            "update videos set state = 'confirmed', youtube_id = %s, url = %s, published_at = %s, "
            "delete_after = %s where id = %s",
            (youtube_id, f'https://youtu.be/{youtube_id}', deps.clock.now(),
             retention_date(deps.clock), video_id))
    if entry_id is not None:
        selector.mark_published(conn, entry_id)
    runs.finish_stage(conn, stage, 'succeeded')
    runs.finish_run(conn, run.id, 'succeeded')
