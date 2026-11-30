import random
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from homelab import runs, selector
from homelab.catalog import sync_catalog
from homelab.config import Settings
from homelab.pipeline import PipelineDeps, RenderOutput, execute_run
from homelab.tcg_client import RecordedTCGClient
from homelab.youtube_service import (UploadedVideo, YouTubeUploader, mark_orphans_uncertain,
                                     reconcile_uncertain, title_matches)

pytestmark = pytest.mark.usefixtures('db')

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'tcg_api'


class FakeUploader:
    def __init__(self, error=None, recent=None):
        self.error = error
        self.recent = recent or []
        self.uploads = []

    def upload(self, *, video_path, title, description):
        self.uploads.append(video_path)
        if self.error is not None:
            raise self.error
        return 'YT-NEW'

    def recent_uploads(self, since):
        return list(self.recent)


def _settings(tmp_path, dry_run):
    return Settings(database_url='', data_dir=tmp_path, dry_run=dry_run, tcg_key='k',
                    tcg_host='h', timezone='Europe/Brussels')


def _renderer(calls=None):
    def render(render_input):
        path = Path(render_input.logo_path).parent / 'clip.mp4'
        path.write_bytes(b'mp4')
        return RenderOutput(video_path=str(path), full_name=render_input.expansion_name,
                            song_name='song', card_count=len(render_input.cards))
    return render


def _deps(db, clock, tmp_path, uploader, dry_run=False):
    return PipelineDeps(conn=db, clock=clock, settings=_settings(tmp_path, dry_run),
                        tcg=RecordedTCGClient(FIXTURES), uploader=uploader,
                        renderer=_renderer(), rng=random.Random(1))


def _run(db, clock, subject_id=None, dry_run=False):
    run_id = runs.create_run(db, kind='set', subject_id=subject_id,
                             trigger='manual' if subject_id else 'schedule', dry_run=dry_run)
    return run_id, runs.claim_next_run(db, clock)


def _video(db, run_id):
    return db.execute("select * from videos where run_id = %s", (run_id,)).fetchone()


@pytest.fixture
def catalog(db, clock):
    sync_catalog(db, RecordedTCGClient(FIXTURES), clock)
    return db


def test_scheduled_live_run_confirms_video_and_publishes_queue_entry(catalog, clock, tmp_path):
    uploader = FakeUploader()
    run_id, run = _run(catalog, clock)

    execute_run(_deps(catalog, clock, tmp_path, uploader), run)

    video = _video(catalog, run_id)
    assert video['state'] == 'confirmed' and video['youtube_id'] == 'YT-NEW'
    assert video['counts_toward_coverage'] is True
    assert video['delete_after'] == (clock.now().date() + timedelta(days=7))
    assert runs.run_detail(catalog, run_id).run.status == 'succeeded'
    published = catalog.execute(
        "select count(*) as n from queue_entries where state = 'published'").fetchone()['n']
    assert published == 1
    assert len(uploader.uploads) == 1


def test_manual_repeat_of_published_set_does_not_count(catalog, clock, tmp_path):
    uploader = FakeUploader()
    _, first = _run(catalog, clock, subject_id=230)
    execute_run(_deps(catalog, clock, tmp_path, uploader), first)
    run_id, second = _run(catalog, clock, subject_id=230)

    execute_run(_deps(catalog, clock, tmp_path, uploader), second)

    assert _video(catalog, run_id)['counts_toward_coverage'] is False


def test_legacy_recovery_distinguishes_sets_with_shared_prefix(clock):
    first = 'Anniversary Collection Special Series Purple Edition'
    second = 'Anniversary Collection Special Series Violet Edition'
    title = f'Top 20 Most Expensive {first} Cards (November 2026)'
    assert title_matches(title, first, 20, clock.now())
    assert title_matches(title + ' #pokemon #tcg #shorts', first, 20, clock.now())
    assert not title_matches(title, second, 20, clock.now())


def test_live_provider_lists_submitted_metadata_across_recent_pages(db, clock):
    client = Mock()
    service = client.authenticate_youtube.return_value
    service.channels.return_value.list.return_value.execute.return_value = {
        'items': [{'contentDetails': {'relatedPlaylists': {'uploads': 'channel-uploads'}}}]}
    stamp = clock.now().isoformat()
    def item(provider_id):
        return {'snippet': {'publishedAt': stamp, 'title': 'A custom title', 'description': 'Custom text'},
                'contentDetails': {'videoId': provider_id, 'videoPublishedAt': stamp}}
    pages = service.playlistItems.return_value.list
    pages.return_value.execute.side_effect = [{'items': [item('ONE')], 'nextPageToken': 'second'},
                                               {'items': [item('TWO')]}]
    uploader = YouTubeUploader(db, client_factory=lambda: client)
    found = uploader.recent_uploads(clock.now())
    assert found == [UploadedVideo(i, 'A custom title', clock.now(), 'Custom text') for i in ('ONE', 'TWO')]
    assert [call.kwargs['pageToken'] for call in pages.call_args_list] == [None, 'second']
    assert db.execute("select count(*) n from api_calls where provider='youtube' and ok").fetchone()['n'] == 3


def test_upload_error_marks_video_and_run_uncertain(catalog, clock, tmp_path):
    run_id, run = _run(catalog, clock)
    execute_run(_deps(catalog, clock, tmp_path, FakeUploader(error=RuntimeError('quota'))), run)
    assert _video(catalog, run_id)['state'] == 'uncertain'
    detail = runs.run_detail(catalog, run_id)
    assert detail.run.status == 'uncertain'
    assert ('upload', ('failed', 'youtube')) in [(s['name'], (s['status'], s['error_class']))
                                                  for s in detail.stages]


def test_crash_during_upload_is_never_reuploaded(catalog, clock, tmp_path):
    uploader = FakeUploader(error=KeyboardInterrupt())  # simulates the worker dying mid-upload
    run_id, run = _run(catalog, clock)
    with pytest.raises(KeyboardInterrupt):
        execute_run(_deps(catalog, clock, tmp_path, uploader), run)
    assert _video(catalog, run_id)['state'] == 'uploading'

    mark_orphans_uncertain(catalog)
    assert _video(catalog, run_id)['state'] == 'uncertain'
    assert runs.run_detail(catalog, run_id).run.status == 'uncertain'

    uploader.error = None
    execute_run(_deps(catalog, clock, tmp_path, uploader), run)  # stale in-memory run
    assert len(uploader.uploads) == 1


def test_reconcile_confirms_matching_recent_upload_without_uploading(catalog, clock, tmp_path):
    uploader = FakeUploader(error=RuntimeError('network'))
    run_id, run = _run(catalog, clock)
    execute_run(_deps(catalog, clock, tmp_path, uploader), run)
    video = _video(catalog, run_id)

    ctx = runs.run_detail(catalog, run_id).run.context
    title = (f"Top {ctx['card_count']} Most Expensive {ctx['full_name']} "
             "Cards (November 2026)")
    uploader.recent = [UploadedVideo(youtube_id='YT-FOUND', title=title,
                                     published_at=clock.now(), description=ctx['description'])]
    uploader.error = None
    result = reconcile_uncertain(catalog, uploader, clock, video['id'])

    assert result == 'confirmed'
    confirmed = _video(catalog, run_id)
    assert confirmed['state'] == 'confirmed' and confirmed['youtube_id'] == 'YT-FOUND'
    assert len(uploader.uploads) == 1  # reconcile never re-uploads


def test_history_resolution_during_uncertain_upload_counts_coverage_once(catalog, clock, tmp_path):
    uploader = FakeUploader(error=RuntimeError('lost response'))
    run_id, run = _run(catalog, clock)
    execute_run(_deps(catalog, clock, tmp_path, uploader), run)
    ctx = runs.run_detail(catalog, run_id).run.context
    selector.mark_published(catalog, ctx['queue_entry_id'])  # historical coverage settled before recovery
    uploader.recent = [UploadedVideo('FOUND', ctx['title'], clock.now(), ctx['description'])]
    assert reconcile_uncertain(catalog, uploader, clock, _video(catalog, run_id)['id']) == 'confirmed'
    assert _video(catalog, run_id)['counts_toward_coverage'] is False


def test_reconcile_without_match_leaves_video_uncertain(catalog, clock, tmp_path):
    uploader = FakeUploader(error=RuntimeError('network'))
    run_id, run = _run(catalog, clock)
    execute_run(_deps(catalog, clock, tmp_path, uploader), run)
    result = reconcile_uncertain(catalog, FakeUploader(recent=[]), clock, _video(catalog, run_id)['id'])
    assert result == 'not_found'
    assert _video(catalog, run_id)['state'] == 'uncertain'


def test_reconciliation_requires_one_unclaimed_match_for_submitted_text(catalog, clock, tmp_path):
    uploader = FakeUploader(error=RuntimeError('lost response'))
    run_id, run = _run(catalog, clock)
    execute_run(_deps(catalog, clock, tmp_path, uploader), run)
    video = _video(catalog, run_id)
    # Model an operator-edited submission. The current version text can never stand in for it.
    runs.set_context(catalog, run_id, title='Edited title', description='Submitted description')
    def upload(provider_id, description='Submitted description', at=None):
        return UploadedVideo(provider_id, 'Edited title', at or clock.now(), description)

    wrong_text = upload('WRONG', 'Other description')
    old_upload = upload('OLD', at=clock.now() - timedelta(minutes=9))
    uploader.recent = [wrong_text, old_upload]
    assert reconcile_uncertain(catalog, uploader, clock, video['id']) == 'not_found'
    uploader.recent.extend([upload('SAME'), upload('ANOTHER')])
    assert reconcile_uncertain(catalog, uploader, clock, video['id']) == 'ambiguous'
    assert _video(catalog, run_id)['state'] == 'uncertain'
    uploader.recent = [upload('SAME'), upload('SAME')]
    assert reconcile_uncertain(catalog, uploader, clock, video['id']) == 'confirmed'
    assert _video(catalog, run_id)['youtube_id'] == 'SAME'
    assert reconcile_uncertain(catalog, uploader, clock, video['id']) == 'confirmed'
    assert len(uploader.uploads) == 1


def test_dry_run_never_touches_uploader_and_requeues_entry(catalog, clock, tmp_path):
    uploader = FakeUploader()
    run_id, run = _run(catalog, clock, dry_run=True)

    execute_run(_deps(catalog, clock, tmp_path, uploader, dry_run=True), run)

    assert uploader.uploads == []
    assert _video(catalog, run_id) is None
    assert runs.run_detail(catalog, run_id).run.status == 'succeeded'
    queued = catalog.execute(
        "select count(*) as n from queue_entries where state = 'queued'").fetchone()['n']
    assert queued == 19
