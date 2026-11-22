"""Pure card parsing: turns a TCG API cards payload into the dict the video renderer uses."""
import os
from typing import Callable

from app.pricing import positive_price, psa10_price


def build_cards_dict(cards_list: list, images_dir: str, fetch_image: Callable[[str], bytes], limit: int = 20) -> dict:
    """Keep cards that have a name and an image, download their artwork and sort by market price."""
    cards_dict = {}
    for card in cards_list:
        name = card.get('name_numbered')
        image_url = card.get('image')
        if not name or not image_url:
            continue
        prices = card.get('prices') or {}
        tcg = prices.get('tcg_player') or {}
        cm = prices.get('cardmarket') or {}
        price = positive_price(tcg.get('market_price'))
        source = tcg
        if price is None:
            price = positive_price(cm.get('lowest_near_mint'))
            source = cm

        image_url = image_url.replace('\\/', '/')
        image_bytes = fetch_image(image_url)
        # Keep generated filenames inside the image directory.
        filename = name.replace(' ', '_').replace('/', '_').replace('\\', '_')
        image_path = os.path.join(images_dir, filename + '.png')
        with open(image_path, 'wb') as image_file:
            image_file.write(image_bytes)
        cards_dict[name] = {
            'imageUrl': image_url,
            'marketPrice': price if price is not None else 0,
            'currency': source.get('currency') or 'EUR',
            'imgPath': image_path,
            'psa10Price': psa10_price(card),
        }
        if len(cards_dict) >= limit:
            break
    return dict(sorted(cards_dict.items(), key=lambda item: item[1]['marketPrice']))
