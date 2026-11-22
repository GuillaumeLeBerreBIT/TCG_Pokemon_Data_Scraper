"""Build the offline TCG fixtures used by RecordedTCGClient (dry runs and tests).

Reads the trimmed 4-card capture of a real API response and produces a 20-card
episode payload with the same object shapes. Also writes one placeholder PNG
used as artwork for every card. Standard library only; no network access.

    python scripts/build_fixtures.py
"""
import copy
import json
import struct
import zlib
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[1] / 'tests' / 'fixtures' / 'tcg_api'
SOURCE = FIXTURES / 'episode_cards_crown_zenith_page1_TRIMMED.json'
TARGET = FIXTURES / 'episode_cards_crown_zenith_page1.json'
PLACEHOLDER = FIXTURES / 'images' / 'placeholder.png'
CARD_COUNT = 20
PLACEHOLDER_SIZE = (120, 168)


def build_cards(source: dict) -> dict:
    base_cards = source['data']
    cards = []
    for index in range(CARD_COUNT):
        card = copy.deepcopy(base_cards[index % len(base_cards)])
        if index >= len(base_cards):
            # Vary identity and prices so the clones stay distinct and sortable.
            card['id'] = card['id'] + 1000 * index
            card['name_numbered'] = f"{card['name']} {card['card_number']}-v{index}"
            card['tcgid'] = f"{card['tcgid']}-v{index}"
            tcg = (card.get('prices') or {}).get('tcg_player')
            if tcg and isinstance(tcg.get('market_price'), (int, float)):
                tcg['market_price'] = round(tcg['market_price'] + index * 1.37, 2)
        cards.append(card)
    return {
        'data': cards,
        'paging': {'current': 1, 'total': 1, 'per_page': CARD_COUNT},
        'results': len(cards),
    }


def png_bytes(width: int, height: int, rgb: tuple) -> bytes:
    """Encode a flat-colour RGB PNG using only the standard library."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack('>I', len(data)) + tag + data
                + struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF))

    row = b'\x00' + bytes(rgb) * width  # filter type 0 per scanline
    header = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)  # 8-bit RGB
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header)
            + chunk(b'IDAT', zlib.compress(row * height)) + chunk(b'IEND', b''))


def main() -> None:
    source = json.loads(SOURCE.read_text())
    payload = build_cards(source)
    TARGET.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + '\n')
    PLACEHOLDER.parent.mkdir(parents=True, exist_ok=True)
    PLACEHOLDER.write_bytes(png_bytes(*PLACEHOLDER_SIZE, (200, 200, 200)))
    print(f'wrote {len(payload["data"])} cards to {TARGET}')
    print(f'wrote placeholder artwork to {PLACEHOLDER}')


if __name__ == '__main__':
    main()
