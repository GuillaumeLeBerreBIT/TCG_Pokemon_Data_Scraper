"""Resolve selections against the same asset directories used by the desk and worker."""
from pathlib import Path

BACKGROUNDS = Path(__file__).resolve().parents[1] / 'backgrounds'


def choices(directory, suffixes):
    if not directory.is_dir():
        return {}
    return {p.name: p for p in sorted(directory.iterdir())
            if p.is_file() and p.suffix.lower() in suffixes and p.resolve().parent == directory.resolve()}


def asset_choices(data_dir):
    return (choices(BACKGROUNDS, {'.jpg', '.jpeg', '.png'}),
            choices(data_dir / 'assets' / 'music', {'.wav', '.mp3', '.m4a', '.ogg'}))


def media_path(path, root):
    path = Path(path).resolve()
    return path if path.is_relative_to(root.resolve()) and path.is_file() else None
