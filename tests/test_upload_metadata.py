import unittest
from unittest.mock import Mock, patch
from datetime import datetime
from app.UploadContent import UploadContentYouTube


class UploadMetadataTests(unittest.TestCase):
    def setUp(self):
        for target in ('socket.socket.connect', 'requests.sessions.Session.request'):
            blocker = patch(target, side_effect=AssertionError('Network forbidden'))
            blocker.start()
            self.addCleanup(blocker.stop)
        with patch('app.UploadContent.GoogleAuth.get_credentials', return_value=None):
            self.uploader = UploadContentYouTube(artist_song='Artist_Song', card_count=20,
                                                set_expansion='Play! Pokémon Prize Pack Series Nine')
        self.uploader.tags = ['pokemon']
        self.uploader.video_path = 'offline-fixture.mp4'

    @patch('app.UploadContent.MediaFileUpload')
    def test_failed_run_title_fits_youtube_limit(self, media):
        youtube = Mock()
        with patch('app.UploadContent.datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 14)
            self.uploader.initialize_upload(youtube)
        body = youtube.videos.return_value.insert.call_args.kwargs['body']
        title = body['snippet']['title']
        self.assertLessEqual(len(title), 100)
        self.assertIn(self.uploader.set_expansion, title)
        self.assertIn('November 2026', title)
        self.assertIn(self.uploader.set_expansion, body['snippet']['description'])

    @patch('app.UploadContent.MediaFileUpload')
    def test_extreme_name_keeps_title_valid(self, media):
        self.uploader.set_expansion = '<Name>\n' + 'Long expansion ' * 20
        youtube = Mock()
        self.uploader.initialize_upload(youtube)
        title = youtube.videos.return_value.insert.call_args.kwargs['body']['snippet']['title']
        self.assertTrue(0 < len(title) <= 100)
        for invalid in ('<', '>', '\n'):
            self.assertNotIn(invalid, title)

    @patch('app.UploadContent.MediaFileUpload')
    def test_submitted_text_is_sent_verbatim_including_an_empty_description(self, media):
        self.uploader.title = 'Edited title • version 2'
        self.uploader.description = ''
        youtube = Mock()
        self.uploader.initialize_upload(youtube)
        snippet = youtube.videos.return_value.insert.call_args.kwargs['body']['snippet']
        self.assertEqual((snippet['title'], snippet['description']), (self.uploader.title, ''))

    def test_upload_error_preserves_original_cause(self):
        self.uploader.authenticate_youtube = Mock()
        original = ValueError('invalidTitle')
        self.uploader.initialize_upload = Mock(side_effect=original)
        with self.assertRaises(RuntimeError) as raised:
            self.uploader.upload_to_yt()
        self.assertIs(raised.exception.__cause__, original)
