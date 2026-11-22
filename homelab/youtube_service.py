"""YouTube side of the pipeline. The pipeline depends only on the Uploader protocol.

The real YouTubeUploader (resumable upload, reconcile, stats, quota) arrives with Task 10.
"""
from typing import Protocol


class Uploader(Protocol):
    def upload(self, *, video_path: str, title: str, description: str) -> str:
        """Upload the video and return its YouTube id."""
        ...


class NoopUploader:
    """Used until the real uploader is wired. Never contacts YouTube."""

    def upload(self, *, video_path: str, title: str, description: str) -> str:
        raise RuntimeError('YouTube upload is not configured')
