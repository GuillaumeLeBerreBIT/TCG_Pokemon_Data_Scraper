import json
from pathlib import Path

from app.cards import build_cards_dict

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'tcg_api' / 'episode_cards_crown_zenith_page1_TRIMMED.json'


def _cards():
    return json.loads(FIXTURE.read_text())['data']


def _fetch(url):
    return b'png'


def test_builds_dict_sorted_by_market_price(tmp_path):
    cards = build_cards_dict(_cards(), str(tmp_path), _fetch)
    assert len(cards) == 4
    prices = [c['marketPrice'] for c in cards.values()]
    assert prices == sorted(prices)
    assert set(cards) == {c['name_numbered'] for c in _cards()}


def test_every_image_is_written_inside_images_dir(tmp_path):
    cards = build_cards_dict(_cards(), str(tmp_path), _fetch)
    for entry in cards.values():
        path = Path(entry['imgPath'])
        assert path.exists()
        assert path.parent == tmp_path
        assert path.read_bytes() == b'png'


def test_integer_card_number_does_not_raise(tmp_path):
    cards = build_cards_dict(_cards(), str(tmp_path), _fetch)
    assert any(name.endswith('160') or '160' in name for name in cards)


def test_card_without_image_is_skipped(tmp_path):
    data = _cards()
    data[0]['image'] = None
    cards = build_cards_dict(data, str(tmp_path), _fetch)
    assert data[0]['name_numbered'] not in cards
    assert len(cards) == 3


def test_limit_caps_result(tmp_path):
    cards = build_cards_dict(_cards(), str(tmp_path), _fetch, limit=2)
    assert len(cards) == 2
