import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _compose():
    return yaml.safe_load((ROOT / 'docker-compose.yml').read_text())


def test_three_services_exist():
    assert set(_compose()['services']) == {'web', 'worker', 'postgres'}


def test_dry_run_is_the_default():
    worker = _compose()['services']['worker']
    assert worker['environment']['HOMELAB_DRY_RUN'] == '${HOMELAB_DRY_RUN:-1}'


def test_postgres_is_not_published_to_the_network():
    postgres = _compose()['services']['postgres']
    assert 'ports' not in postgres


def test_web_port_is_bound_to_loopback_only():
    ports = _compose()['services']['web']['ports']
    assert all(p.startswith('127.0.0.1:') for p in ports)


SECRET_MARKERS = ('PASSWORD', 'SECRET', 'TOKEN', 'BEARER', 'KEY')


def test_env_example_has_no_secret_values():
    lines = [line for line in (ROOT / '.env.example').read_text().splitlines()
             if line and not line.startswith('#')]
    for line in lines:
        name, _, value = line.partition('=')
        if any(marker in name for marker in SECRET_MARKERS):
            assert value == '' or 'CHANGE_ME' in value, f'{name} holds a real-looking value'


def test_github_workflow_is_unchanged_from_main():
    result = subprocess.run(['git', 'diff', '--quiet', 'main', '--', '.github/workflows/upload_video.yml'],
                            cwd=ROOT)
    assert result.returncode == 0


def test_web_command_disables_websockets():
    # The websockets==10.4 pin in requirements.txt breaks uvicorn's websocket module at startup.
    assert '--ws none' in _compose()['services']['web']['command']
