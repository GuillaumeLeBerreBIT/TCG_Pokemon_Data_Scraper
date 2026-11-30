"""Operator acceptance through the HTTP dashboard, worker dispatcher and real Postgres."""
import random
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from homelab import runs
from homelab.catalog import sync_catalog
from homelab.config import Settings
from homelab.pipeline import PipelineDeps, RenderOutput
from homelab.tcg_client import RecordedTCGClient
from homelab.web.app import create_app
from homelab.worker import process_run, recover_interrupted
from homelab.youtube_service import UploadedVideo


class Desk:
    def __init__(self, conn, connect, clock, root):
        self.settings = Settings('', root, False, None, None, 'Europe/Brussels')
        self.conn, self.connect, self.clock = conn, connect, clock
        self.tcg = Mock(wraps=RecordedTCGClient())
        self.remote = Mock()
        self.deliveries = []

        def upload(video_path, title, description):
            self.deliveries.append((Path(video_path).read_bytes(), title, description))
            return 'fixture-video'

        def render(source):
            path = root / 'render.mp4'
            path.write_bytes(f'fixture MP4 number {self.renderer.call_count}'.encode())
            return RenderOutput(str(path), source.expansion_name, source.music or 'Fixture song', len(source.cards))

        self.remote.upload.side_effect = upload
        self.renderer = Mock(side_effect=render)
        self.deps = PipelineDeps(conn, clock, self.settings, self.tcg, self.remote, self.renderer, random.Random(4))
        sync_catalog(conn, self.tcg, clock)
        self.web = self.open_dashboard()

    def open_dashboard(self):
        return TestClient(create_app(settings=self.settings, connect=self.connect, clock=self.clock))

    def command(self, path, data=None):
        response = self.web.post(path, data=data or {}, follow_redirects=False)
        assert response.status_code == 303, response.text
        return response.headers['location']

    def work(self):
        job = runs.claim_next_run(self.conn, self.clock)
        assert job
        process_run(self.deps, job)
        return runs.run_detail(self.conn, job.id).run

    def create(self, action='create'):
        url = self.command(f'/catalog/230/{action}')
        job = self.work()
        assert url == f'/runs/{job.id}'
        return job

    def rules(self, policy):
        self.command('/schedule/rules', dict(mode='split', policy=policy, render_days=[0], upload_days=[1],
                                            target=1, windows='00:00-04:00', upload_slots='12:00',
                                            pipeline_slots='13:00'))


@pytest.fixture
def desk(db, connect, clock, tmp_path):
    return Desk(db, connect, clock, tmp_path)


def test_review_reopen_edit_pause_and_deliver_once(desk):
    render = desk.create()
    version = render.context['version_id']
    draft = f"/videos/drafts/{render.context['draft_id']}"
    media = f'/videos/versions/{version}/media'
    upload = f'/videos/versions/{version}/upload'
    assert draft in desk.web.get(f'/runs/{render.id}').text
    assert desk.deliveries == []
    desk.clock.advance(timedelta(days=1))
    desk.web.close()
    desk.web = desk.open_dashboard()
    assert draft in desk.web.get('/videos?tab=drafts').text
    page = desk.web.get(draft).text
    assert media in page and 'Fixture song' in page and '20 cards' in page
    data = desk.web.get(media + '?download=true')
    assert 'attachment' in data.headers['content-disposition']
    partial = desk.web.get(media, headers={'Range': 'bytes=2-6'})
    assert partial.status_code == 206 and partial.content == data.content[2:7]
    entry = render.context['queue_entry_id']
    assert desk.web.post(f'/queue/{entry}/skip').status_code == 409
    desk.rules('review')
    assert draft in desk.web.get('/alerts.xml').text
    revision = re.search('name="revision" value="([^"]+)"', page)[1]
    desk.command(f'/videos/versions/{version}/approve', {'revision': revision})
    new_text = dict(title='Reviewed on my phone', description='Line one\nLine two')
    desk.command(f'/videos/versions/{version}/text', {**new_text, 'revision': revision})
    assert desk.web.post(f'/videos/versions/{version}/approve', data={'revision': revision}).status_code == 409
    assert desk.web.post(upload).status_code == 409
    revision = re.search('name="revision" value="([^"]+)"', desk.web.get(draft).text)[1]
    desk.command(f'/videos/versions/{version}/approve', dict(revision=revision))
    desk.command('/schedule/controls/uploads_paused', dict(paused='true'))
    with ThreadPoolExecutor(2) as pool:
        redirects = list(pool.map(lambda _: desk.command(upload, dict(revision=revision)), range(2)))
    assert redirects[0] == redirects[1]
    assert desk.work().status == 'waiting_upload'
    assert runs.claim_next_run(desk.conn, desk.clock) is None
    assert desk.deliveries == [] and 'waiting' in desk.web.get(draft).text
    desk.command('/schedule/controls/uploads_paused', dict(paused='false'))
    assert desk.work().status == 'succeeded'
    assert desk.deliveries == [(data.content, new_text['title'], new_text['description'])]
    assert desk.renderer.call_count == desk.tcg.list_cards.call_count == 1
    assert 'https://youtu.be/fixture-video' in desk.web.get(draft).text
    assert desk.conn.execute("select count(*) n from videos where counts_toward_coverage").fetchone()['n'] == 1
    assert desk.conn.execute("select state from queue_entries where id=%s", (entry,)).fetchone()['state'] == 'published'
    assert desk.conn.execute("select count(*) n from api_calls").fetchone()['n'] == 0


def test_inspect_rerender_refetch_compare_and_abandon(desk):
    inspection = desk.create('inspect')
    source = f'/videos/inputs/{inspection.id}'
    assert 'Ranked cards' in desk.web.get(source).text and desk.renderer.call_count == 0
    music_dir = desk.settings.data_dir / 'assets' / 'music'
    music_dir.mkdir(parents=True)
    (music_dir / 'Local.mp3').write_bytes(b'fixture audio')
    desk.command(source + '/render', dict(music='Local.mp3', background='Cycling_latios_latias.jpg'))
    first = desk.work()
    first_path = Path(first.context['video_path'])
    first_bytes = first_path.read_bytes()
    assert desk.renderer.call_args.args[0].background == 'Cycling_latios_latias.jpg'
    assert desk.renderer.call_args.args[0].music == 'Local.mp3'
    desk.command(source + '/render')
    second = desk.work()
    assert Path(second.context['video_path']).read_bytes() != first_bytes
    assert first_path.read_bytes() == first_bytes and desk.tcg.list_cards.call_count == 1
    logo = Path(first.context['logo_path'])
    logo.unlink()
    assert logo.name in desk.web.get(source).text
    assert desk.web.post(source + '/render').status_code == 409
    desk.command(source + '/render', {'refetch': 'true'})
    assert desk.work().status == 'succeeded' and desk.tcg.list_cards.call_count == 2
    desk.command(f"/videos/drafts/{first.context['draft_id']}/abandon")
    assert desk.conn.execute("select state from queue_entries where id=%s",
                             (first.context['queue_entry_id'],)).fetchone()['state'] == 'queued'
    assert desk.deliveries == []


def test_lost_response_reconciles_edited_metadata_from_draft(desk):
    render = desk.create()
    version, draft_id = render.context['version_id'], render.context['draft_id']
    version_path = f'/videos/versions/{version}'
    desk.command(version_path + '/text', dict(title='Edited title', description='Exact description'))
    desk.command(version_path + '/upload')
    desk.remote.upload.side_effect = TimeoutError('Response lost')
    job = desk.work()
    assert job.status == 'uncertain'
    recover_interrupted(desk.conn)
    assert runs.claim_next_run(desk.conn, desk.clock) is None
    draft_page = desk.web.get(f'/videos/drafts/{draft_id}').text
    path = f'/runs/{job.id}/reconcile'
    assert path in draft_page
    item = UploadedVideo('confirmed-remote', 'Edited title', desk.clock.now(), 'Exact description')
    other = UploadedVideo('second-remote', item.title, item.published_at, item.description)
    for listing, result in [([], 'no matching'), ([item, other], 'Multiple possible'), ([item], None)]:
        desk.remote.recent_uploads.return_value = listing
        desk.command(path)
        attempt = desk.work()
        if result:
            assert result in desk.web.get(f'/runs/{attempt.id}').text
        else:
            assert attempt.status == 'succeeded'
    assert 'https://youtu.be/confirmed-remote' in desk.web.get(f'/videos/drafts/{draft_id}').text
    assert desk.remote.upload.call_count == desk.tcg.list_cards.call_count == desk.renderer.call_count == 1


def test_unusable_and_changed_manual_selection_never_switch_sets(desk):
    desk.tcg.list_cards.return_value = {'data': []}
    job = desk.create()
    assert job.status == 'skipped' and 'too_few_cards (0)' in desk.web.get(f'/runs/{job.id}').text
    assert desk.tcg.list_cards.call_count == 1 and desk.renderer.call_count == 0
    desk.command('/catalog/230/create')
    desk.conn.execute("""update expansions set raw = jsonb_set(raw,'{released_at}','"2999-01-01"') where id=230""")
    assert 'future_release' in desk.work().error
    assert desk.tcg.list_cards.call_count == 1
    desk.command('/queue/run-next')
    assert 'No usable sets remain' in desk.work().error
    assert desk.conn.execute("select count(*) n from cycles").fetchone()['n'] == 1


def test_history_change_during_render_blocks_submission_then_mapping_unblocks(desk):
    render = desk.renderer.side_effect

    def render_then_import(source):
        output = render(source)
        desk.conn.execute("insert into import_unmapped(name) values ('Historic alias')")
        return output

    desk.renderer.side_effect = render_then_import
    job = desk.create('publish-now')
    assert job.status == 'skipped' and not desk.deliveries
    assert '/history' in desk.web.get('/').text and 'Historic alias' in desk.web.get('/history').text
    desk.command('/history/resolve', dict(name='Historic alias', expansion_id=230))
    assert 'Historic alias' not in desk.web.get('/history').text
    desk.command(f"/videos/versions/{job.context['version_id']}/upload")
    assert desk.work().status == 'succeeded' and len(desk.deliveries) == 1


def test_missing_mp4_cannot_be_approved_or_submitted(desk):
    job = desk.create()
    version = job.context['version_id']
    path = Path(job.context['video_path'])
    draft = f"/videos/drafts/{job.context['draft_id']}"
    revision = re.search('name="revision" value="([^"]+)"', desk.web.get(draft).text)[1]
    desk.command(f'/videos/versions/{version}/upload')
    path.unlink()
    assert desk.work().status == 'failed'
    assert desk.web.post(f'/videos/versions/{version}/approve', data={'revision': revision}).status_code == 409
    assert desk.web.post(f'/videos/versions/{version}/upload').status_code == 409
    page = desk.web.get(draft).text
    assert 'MP4 unavailable' in page and f'/{version}/approve' not in page
    assert not desk.deliveries


def test_expired_sources_from_failed_first_render_can_be_refetched(desk):
    render = desk.renderer.side_effect
    desk.renderer.side_effect = ValueError('encoder interrupted')
    job = desk.create()
    assert job.status == 'failed'
    Path(job.context['logo_path']).unlink()
    page = f'/videos/inputs/{job.id}'
    assert page in desk.web.get(f'/runs/{job.id}').text
    assert 'Files to fetch again' in desk.web.get(page).text
    assert desk.web.post(page + '/render').status_code == 409
    desk.renderer.side_effect = render
    desk.command(page + '/render', {'refetch': 'true'})
    assert desk.work().status == 'succeeded'
    assert desk.tcg.list_cards.call_count == 2 and not desk.deliveries


def test_legacy_confirmation_recovers_queue_and_stage_once(desk):
    rendered = desk.create()
    entry = rendered.context['queue_entry_id']
    legacy = runs.create_run(desk.conn, kind='set', subject_id=230, trigger='manual',
                             dry_run=False, queue_entry_id=entry, status='running')
    runs.start_stage(desk.conn, legacy, 'confirm')
    desk.conn.execute("insert into videos(run_id,subject_id,state,counts_toward_coverage) "
                      "values (%s,230,'confirmed',true)", (legacy,))
    recover_interrupted(desk.conn)
    recover_interrupted(desk.conn)
    detail = runs.run_detail(desk.conn, legacy)
    assert detail.run.status == detail.stages[-1]['status'] == 'succeeded'
    assert desk.conn.execute('select state from queue_entries where id=%s', (entry,)).fetchone()['state'] == 'published'
    assert not desk.deliveries


def test_history_update_after_automatic_slot_claim_stops_submission(desk):
    from homelab.scheduler import on_tick

    job = desk.create()
    since = desk.clock.now()
    desk.command('/schedule/rules', dict(mode='split', policy='automatic', render_days=[0],
                                       upload_days=[6], target=1, windows='00:00-01:00',
                                       upload_slots='13:01', pipeline_slots='13:00'))
    desk.clock.advance(timedelta(minutes=1))
    on_tick(desk.deps, since)
    desk.conn.execute("update queue_entries set state='published' where id=%s", (job.context['queue_entry_id'],))
    result = desk.work()
    assert result.status == 'skipped' and 'already published' in result.error
    assert not desk.deliveries
