"""Saved renders and editorial commands. Serialize decisions for one Short on its draft row."""
from pathlib import Path
from hashlib import sha256

from homelab import runs, selector
from app.upload_metadata import proposed_text


class DraftConflict(ValueError):
    """The requested action is no longer available in this state."""


def get_draft(conn, draft_id, *, lock=False):
    row = conn.execute("select * from drafts where id=%s" + (" for update" if lock else ""),
                       (draft_id,)).fetchone()
    if row is None:
        raise DraftConflict('Draft unavailable.')
    return row


def version_by_id(conn, version_id):
    row = conn.execute("select * from draft_versions where id=%s and not discarded",
                       (version_id,)).fetchone()
    if row is None:
        raise DraftConflict('Version unavailable.')
    return row


def editable(conn, version_id):
    version = version_by_id(conn, version_id)
    draft = get_draft(conn, version['draft_id'], lock=True)
    if draft['state'] != 'ready':
        raise DraftConflict('This draft already has work in progress or is closed.')
    return draft, version_by_id(conn, version_id)


def attach(conn, run):
    """Call after selection, in the same transaction as the queue reservation."""
    ctx = runs.run_detail(conn, run.id).run.context
    if 'draft_id' not in ctx:
        draft_id = conn.execute(
            "insert into drafts(expansion_id,queue_entry_id,dry_run,state) "
            "values (%s,%s,%s,'preparing') returning id",
            (ctx['expansion_id'], ctx.get('queue_entry_id'), run.dry_run)).fetchone()['id']
        runs.set_context(conn, run.id, draft_id=draft_id)


def save_version(conn, run, clock):
    ctx = run.context
    title, description = proposed_text(ctx['full_name'], ctx['song_name'], ctx['card_count'], clock.now())
    with conn.transaction():
        draft = get_draft(conn, ctx['draft_id'], lock=True)
        if draft['state'] == 'abandoned':
            raise DraftConflict('Draft was discarded.')
        version = conn.execute(
            "insert into draft_versions(draft_id,render_run_id,video_path,title,description) "
            "values (%s,%s,%s,%s,%s) returning id",
            (draft['id'], run.id, ctx['video_path'], title, description)).fetchone()['id']
        conn.execute("update drafts set current_version_id=%s,state='ready' where id=%s",
                     (version, draft['id']))
        runs.set_context(conn, run.id, version_id=version)


def bind_upload(conn, run_id, draft, version):
    source = runs.run_detail(conn, version['render_run_id']).run.context
    runs.set_context(conn, run_id, draft_id=draft['id'], version_id=version['id'],
                     expansion_id=draft['expansion_id'], expansion_name=source['expansion_name'],
                     queue_entry_id=draft['queue_entry_id'], video_path=version['video_path'],
                     full_name=source['full_name'], card_count=source['card_count'], song_name=source['song_name'],
                     title=version['title'], description=version['description'])
    conn.execute("update drafts set state='waiting',current_version_id=%s where id=%s",
                 (version['id'], draft['id']))


def text_revision(version):
    return sha256((version['title'] + '\0' + version['description']).encode()).hexdigest()


def check_revision(version, revision):
    if revision and text_revision(version) != revision:
        raise DraftConflict('The saved text changed. Reload and review this version.')


def claimed_upload(conn, draft, version_id):
    if draft['current_version_id'] != version_id or draft['state'] not in (
            'waiting', 'uploading', 'uncertain', 'published', 'rehearsed'):
        return None
    existing = conn.execute("select id from runs where context->>'version_id'=%s "
                            "and kind in ('upload','set') order by id desc limit 1",
                            (str(version_id),)).fetchone()
    return existing['id'] if existing else None


def enqueue_upload(conn, version_id, trigger='manual', revision=None):
    from homelab.schedule import requires_approval
    with conn.transaction():
        version = version_by_id(conn, version_id)
        draft = get_draft(conn, version['draft_id'], lock=True)
        version = version_by_id(conn, version_id)
        check_revision(version, revision)
        existing = claimed_upload(conn, draft, version_id)
        if existing:
            return existing
        if draft['state'] != 'ready':
            raise DraftConflict('Draft unavailable for upload.')
        if requires_approval(conn) and not version['approved']:
            raise DraftConflict('Approve this version and its text before uploading.')
        if not version['video_path'] or not Path(version['video_path']).is_file():
            raise DraftConflict('MP4 is missing. Render a new version.')
        run_id = runs.create_run(conn, kind='upload', subject_id=draft['expansion_id'], trigger=trigger,
                                 dry_run=draft['dry_run'], parent_run_id=version['render_run_id'])
        bind_upload(conn, run_id, draft, version)
        return run_id


def edit_text(conn, version_id, title, description, revision=None):
    title = title.strip()
    description = description.replace('\r\n', '\n')
    if not title or len(title) > 100 or len(description.encode('utf-8')) > 5000 or any(
            ch in title + description for ch in '<>'):
        raise DraftConflict('Use a title of 1–100 characters and a description of up to 5,000 bytes. Angle brackets are unavailable.')
    with conn.transaction():
        _, version = editable(conn, version_id)
        check_revision(version, revision)
        conn.execute("update draft_versions set title=%s, description=%s, approved=false "
                     "where id=%s and (title,description) is distinct from (%s,%s)",
                     (title, description, version_id, title, description))


def approve(conn, version_id, revision):
    with conn.transaction():
        version = version_by_id(conn, version_id)
        draft = get_draft(conn, version['draft_id'], lock=True)
        version = version_by_id(conn, version_id)
        if (draft['state'] not in ('ready', 'waiting') or revision != text_revision(version)
                or draft['state'] == 'waiting' and version_id != draft['current_version_id']):
            raise DraftConflict('The draft changed. Review its current text and version.')
        if not version['video_path'] or not Path(version['video_path']).is_file():
            raise DraftConflict('MP4 is missing. Render a new version.')
        conn.execute("update draft_versions set approved=true where id=%s", (version_id,))
        conn.execute("update drafts set current_version_id=%s where id=%s", (version_id, draft['id']))


def missing_inputs(ctx):
    files = [ctx['logo_path'], *(card['imgPath'] for card in ctx['cards'].values())]
    return [Path(p).name for p in files if not Path(p).is_file()]


def render_again(conn, source_id, background, music, refetch=False):
    with conn.transaction():
        source = runs.run_detail(conn, source_id).run
        ctx = source.context
        draft = get_draft(conn, ctx['draft_id'], lock=True)
        if draft['state'] not in ('ready', 'preparing') or source.status not in ('succeeded', 'failed'):
            raise DraftConflict('Wait for the current work to finish.')
        missing = missing_inputs(ctx)
        if missing and not refetch:
            raise DraftConflict('Source files expired. Review the missing files and request a fresh fetch.')
        run_id = runs.create_run(conn, kind='render', trigger='manual', subject_id=draft['expansion_id'],
                                 parent_run_id=source.id, dry_run=draft['dry_run'])
        keys = ['draft_id', 'expansion_id', 'expansion_name', 'queue_entry_id', 'logo_url']
        if not missing:
            keys.extend(['cards', 'logo_path'])
        runs.set_context(conn, run_id, **{k: ctx[k] for k in keys},
                         background=background, music=music)
        conn.execute("update drafts set state='rendering' where id=%s", (draft['id'],))
        return run_id


def abandon(conn, draft_id):
    with conn.transaction():
        draft = get_draft(conn, draft_id, lock=True)
        if draft['state'] not in ('ready','preparing'):
            raise DraftConflict('This draft is busy or closed.')
        active = conn.execute("select id from runs where context->>'draft_id'=%s "
                              "and status in ('running','queued','waiting_budget')", (str(draft_id),)).fetchone()
        if active:
            raise DraftConflict('Wait for the active run to finish.')
        conn.execute("update drafts set state='abandoned', pinned=false where id=%s", (draft_id,))
        conn.execute("update draft_versions set discarded=true where draft_id=%s", (draft_id,))
        if draft['queue_entry_id']:
            selector.release(conn, draft['queue_entry_id'], to_top=True)


def render_failed(conn, draft_id):
    conn.execute("update drafts set state=case when current_version_id is null then 'preparing' else 'ready' end "
                 "where id=%s and state='rendering'", (draft_id,))


def enqueue_reconcile(conn, delivery_run_id):
    """Keep a single pending lookup for a submitted delivery, including historical runs."""
    with conn.transaction():
        video = conn.execute("select id,state from videos where run_id=%s for update",
                             (delivery_run_id,)).fetchone()
        if not video or video['state'] != 'uncertain':
            raise DraftConflict('No uncertain upload for this run.')
        pending = conn.execute("select id from runs where kind='reconcile' "
                               "and context->>'video_id'=%s and status in ('queued','running') "
                               "order by id limit 1", (str(video['id']),)).fetchone()
        if pending:
            return pending['id']
        delivery = runs.run_detail(conn, delivery_run_id).run
        new_id = runs.create_run(conn, kind='reconcile', subject_id=None, trigger='manual',
                                 dry_run=delivery.dry_run, parent_run_id=delivery_run_id)
        context = {k: delivery.context[k] for k in ('draft_id', 'version_id') if k in delivery.context}
        runs.set_context(conn, new_id, video_id=video['id'], **context)
        return new_id


def retry_run(conn, run_id, trigger='manual'):
    """Retry the failed attempt from its saved stages, keeping its reservation and draft."""
    with conn.transaction():
        parent = conn.execute("select * from runs where id=%s for update", (run_id,)).fetchone()
        if not parent or parent['status'] != 'failed':
            raise DraftConflict('Only failed runs can be retried. Reconcile uncertain uploads first.')
        ctx = parent['context']
        if parent['kind'] == 'reconcile':
            video = conn.execute("select run_id from videos where id=%s", (ctx.get('video_id'),)).fetchone()
            if not video:
                raise DraftConflict('Delivery unavailable.')
            return enqueue_reconcile(conn, video['run_id'])
        prior = conn.execute("select id from runs where parent_run_id=%s and kind=%s "
                             "and attempt>%s order by id limit 1",
                             (run_id, parent['kind'], parent['attempt'])).fetchone()
        if prior:
            return prior['id']
        if conn.execute("select id from videos where run_id=%s", (run_id,)).fetchone():
            raise DraftConflict('This attempt already submitted a delivery. Check its outcome.')
        entry_id = ctx.get('queue_entry_id') or parent['queue_entry_id']
        draft = get_draft(conn, ctx['draft_id'], lock=True) if ctx.get('draft_id') else None
        if entry_id:
            entry = conn.execute("select state from queue_entries where id=%s for update",
                                 (entry_id,)).fetchone()
            owner = conn.execute("select id from drafts where queue_entry_id=%s and state not in "
                                 "('published','abandoned','rehearsed') and id is distinct from %s "
                                 "limit 1", (entry_id, draft['id'] if draft else None)).fetchone()
            if not entry or entry['state'] != 'held' or owner:
                raise DraftConflict('The queue reservation changed. Review the set before retrying.')
        if draft:
            newer = conn.execute("select id from runs where context->>'draft_id'=%s and id>%s limit 1",
                                 (str(draft['id']), run_id)).fetchone()
            if newer or draft['state'] not in ('ready', 'preparing'):
                raise DraftConflict('There is a later draft decision. Review the current version.')
            if 'version_id' in ctx and 'title' in ctx:
                from homelab.schedule import requires_approval
                version = version_by_id(conn, ctx['version_id'])
                if (version['id'] != draft['current_version_id'] or version['title'] != ctx['title']
                        or version['description'] != ctx['description']
                        or requires_approval(conn) and not version['approved']
                        or not version['video_path'] or not Path(version['video_path']).is_file()):
                    raise DraftConflict('Review the current version, its file and its text before uploading.')
                conn.execute("update drafts set state='waiting' where id=%s", (draft['id'],))
            else:
                conn.execute("update drafts set state='rendering' where id=%s", (draft['id'],))
        retry = runs.create_run(conn, kind=parent['kind'], subject_id=parent['subject_id'],
                                trigger=trigger, dry_run=parent['dry_run'], queue_entry_id=entry_id,
                                parent_run_id=run_id, attempt=parent['attempt'] + 1)
        runs.set_context(conn, retry, **ctx)
        return retry
