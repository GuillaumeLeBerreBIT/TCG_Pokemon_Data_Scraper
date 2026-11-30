"""Pick, fetch, render and publish through durable run checkpoints.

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
from homelab import drafts, history_import, runs, selector
from homelab.eligibility import ineligible_reason
from homelab.media import asset_choices
from homelab.retention import close_draft
from homelab.budget import BudgetExceeded
from homelab.clock import Clock
from homelab.config import Settings
from homelab.youtube_service import Uploader, confirm_video, mark_upload_uncertain

MIN_CARDS = 15


class DriveError(Exception):
    """Music or other Google Drive asset could not be used for rendering."""


@dataclass(frozen=True)
class RenderInput:
    expansion_name: str
    logo_path: str
    cards: dict
    background: str = ''
    music: str = ''
    dry_run: bool = False
    progress: Optional[Callable[[str], None]] = None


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


def default_renderer(settings: Settings) -> Callable[[RenderInput], RenderOutput]:
    """Production renderer: wraps app/VideoCreation.

    Imported lazily so the homelab web app and tests do not need the video stack.
    """
    def render(render_input: RenderInput) -> RenderOutput:
        from app.VideoCreation import VideoCreation  # heavy import, deferred on purpose
        backgrounds, tracks = asset_choices(settings.data_dir)
        creator = VideoCreation(expansion=render_input.expansion_name,
                                expansion_image_path=render_input.logo_path,
                                cards_dict=render_input.cards, dry_run=render_input.dry_run, progress=render_input.progress,
                                background_path=backgrounds[render_input.background] if render_input.background else None,
                                music_path=tracks[render_input.music] if render_input.music else None)
        video_path, full_name, song_name, card_count = creator.build_clip()
        return RenderOutput(video_path=video_path, full_name=full_name,
                            song_name=song_name, card_count=card_count)
    return render


def execute_run(deps: PipelineDeps, run: runs.Run) -> None:
    run = _reload(deps, run)  # act on stored state, never on a stale copy from claim time
    if run.status != 'running':
        return  # finished, waiting or uncertain runs are not resumed here
    if run.kind == 'upload' or 'title' in run.context and 'version_id' in run.context:
        _publish(deps, run)
        return
    if run.kind not in ('set', 'inspect', 'render'):
        runs.finish_run(deps.conn, run.id, 'failed', error=f'unsupported kind {run.kind}')
        return
    if 'expansion_id' not in run.context:
        with deps.conn.transaction():
            if not _pick(deps, run):
                return
    run = _reload(deps, run)
    if 'cards' not in run.context and not _fetch(deps, run):
        return
    with deps.conn.transaction():
        drafts.attach(deps.conn, _reload(deps, run))
        if run.kind == 'inspect':
            runs.finish_run(deps.conn, run.id, 'succeeded')
            return
    run = _reload(deps, run)
    if 'video_path' not in run.context and not _render(deps, run):
        return
    from homelab.schedule import requires_approval
    with deps.conn.transaction():
        run = _reload(deps, run)
        if 'version_id' not in run.context:
            drafts.save_version(deps.conn, run, deps.clock)
            run = _reload(deps, run)
        if run.kind == 'render' or requires_approval(deps.conn):
            runs.finish_run(deps.conn, run.id, 'succeeded')
            return
        draft = drafts.get_draft(deps.conn, run.context['draft_id'], lock=True)
        drafts.bind_upload(deps.conn, run.id, draft, drafts.version_by_id(deps.conn, run.context['version_id']))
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
        row = conn.execute("select raw from expansions where id=%s", (expansion_id,)).fetchone()
        reason = (ineligible_reason(row['raw'], deps.clock.now().astimezone(selector.BRUSSELS).date())
                  if row else 'unknown expansion')
        if reason:
            runs.finish_stage(conn, stage, 'skipped')
            runs.finish_run(conn, run.id, 'skipped', error=f'Selected set {expansion_id}: {reason}')
            return False
        selector.ensure_cycle(conn, deps.clock, deps.rng)
        held = conn.execute("select id from queue_entries where subject_id=%s and state='held' "
                            "and cycle_id in (select id from cycles where closed_at is null)", (expansion_id,)).fetchone()
        if held:
            runs.finish_stage(conn, stage, 'skipped')
            runs.finish_run(conn, run.id, 'skipped', error='Set is already reserved. Open its draft or existing run.')
            return False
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
        if run.subject_id is not None:
            if ctx.get('queue_entry_id') and 'draft_id' not in ctx:
                selector.skip(conn, ctx['queue_entry_id'])
            runs.finish_run(conn, run.id, 'skipped', error=f"Selected set {ctx['expansion_name']}: {reason}")
            return False
        runs.log(conn, run.id, 'info',
                 f"set {ctx['expansion_id']} unusable ({reason}); trying the next set", stage='fetch')
        if ctx.get('queue_entry_id') is not None:
            selector.skip(conn, ctx['queue_entry_id'])
        cycle = conn.execute("select cycle_id from queue_entries where id=%s",
                             (ctx['queue_entry_id'],)).fetchone()
        with conn.transaction():
            entry = selector.pick_next(conn, deps.clock, deps.rng, cycle_id=cycle['cycle_id'])
            if entry is None:
                runs.finish_run(conn, run.id, 'skipped', error='No usable sets remain in this cycle.')
                return False
            _set_expansion(deps, run, entry.subject_id, entry.id)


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
        cards = dict(sorted(ctx['cards'].items(), key=lambda item: (item[1]['marketPrice'], item[0])))
        output = deps.renderer(RenderInput(expansion_name=ctx['expansion_name'],
                                           logo_path=ctx['logo_path'], cards=cards,
                                           background=ctx.get('background', ''), music=ctx.get('music', ''),
                                           dry_run=run.dry_run or deps.settings.dry_run,
                                           progress=lambda msg: runs.log(conn, run.id, 'info', msg, stage='render')))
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
    if run.context.get('draft_id'):
        drafts.render_failed(conn, run.context['draft_id'])
    runs.finish_run(conn, run.id, 'failed', error=f'{error_class}: {exc}')
    return False


def _open_entry_for(conn, subject_id: int) -> Optional[int]:
    """A manual run counts toward coverage only when the set is still queued in the open cycle.
    Such an entry is held for this run."""
    row = conn.execute(
        "select q.id from queue_entries q join cycles c on c.id = q.cycle_id "
        "where c.closed_at is null and q.subject_id = %s and q.state = 'queued' "
        "order by q.position limit 1 for update of q", (subject_id,)).fetchone()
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

    from homelab.schedule import lock_publishing_controls, requires_approval, uploads_paused
    with conn.transaction():
        lock_publishing_controls(conn)
        draft = drafts.get_draft(conn, ctx['draft_id'], lock=True)
        version = drafts.version_by_id(conn, ctx['version_id'])
        if draft['state'] != 'waiting' or draft['current_version_id'] != version['id']:
            runs.finish_run(conn, run.id, 'skipped', error='This draft has moved on from the requested delivery.')
            return
        if (ctx.get('automatic_slot') or run.kind == 'set' and run.subject_id is None) and conn.execute(
                "select q.id from queue_entries q join cycles c on c.id=q.cycle_id "
                "where c.closed_at is null and q.kind='set' and q.subject_id=%s and q.state='published'",
                (draft['expansion_id'],)).fetchone():
            conn.execute("update drafts set state='ready' where id=%s", (draft['id'],))
            runs.finish_run(conn, run.id, 'skipped', error='Set already published in this cycle.')
            return
        if not run.dry_run and history_import.live_run_blockers(conn):
            conn.execute("update drafts set state='ready' where id=%s", (draft['id'],))
            runs.finish_run(conn, run.id, 'skipped', error='Resolve the unmapped names in History, then upload this draft.')
            return
        if uploads_paused(conn) or requires_approval(conn) and not version['approved']:
            conn.execute("update runs set status='waiting_upload' where id=%s", (run.id,))
            return
        if not Path(ctx['video_path']).is_file():
            conn.execute("update drafts set state='ready' where id=%s", (draft['id'],))
            runs.finish_run(conn, run.id, 'failed', error='MP4 is missing. Render a new version.')
            return
        if run.dry_run or deps.settings.dry_run:
            stage = runs.start_stage(conn, run.id, 'upload')
            runs.finish_stage(conn, stage, 'skipped')
            runs.log(conn, run.id, 'info', 'dry run: upload skipped', stage='upload')
            if entry_id is not None:
                selector.move_to_back(conn, entry_id)
            close_draft(conn, draft['id'], 'rehearsed', deps.clock)
            runs.finish_run(conn, run.id, 'succeeded')
            return
        counts = bool(entry_id and conn.execute("select 1 from queue_entries where id=%s "
                                                "and state='held' for update", (entry_id,)).fetchone())
        video_id = conn.execute(
            "insert into videos(run_id,subject_id,state,file_path,counts_toward_coverage,version_id) "
            "values (%s,%s,'uploading',%s,%s,%s) returning id",
            (run.id, ctx['expansion_id'], ctx['video_path'], counts, version['id'])).fetchone()['id']
        runs.set_context(conn, run.id, counts_toward_coverage=counts,
                         submitted_at=deps.clock.now().isoformat())
        conn.execute("update drafts set state='uploading' where id=%s", (draft['id'],))
        stage = runs.start_stage(conn, run.id, 'upload')
    try:
        youtube_id = deps.uploader.upload(video_path=ctx['video_path'], title=ctx['title'],
                                          description=ctx['description'])
    except Exception as exc:
        with conn.transaction():
            runs.finish_stage(conn, stage, 'failed', 'youtube')
            runs.log(conn, run.id, 'error', f'upload failed: {exc}', stage='upload')
            mark_upload_uncertain(conn, video_id, f'youtube: {exc}')
        return
    with conn.transaction():
        runs.finish_stage(conn, stage, 'succeeded')
        stage = runs.start_stage(conn, run.id, 'confirm')
        confirm_video(conn, video_id, youtube_id, deps.clock.now(), deps.clock)
        runs.finish_stage(conn, stage, 'succeeded')
