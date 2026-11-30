"""Generate the initial YouTube text without authenticating or contacting a provider."""
from datetime import datetime
from textwrap import dedent
from zoneinfo import ZoneInfo


def split_artist_song(credit: str) -> tuple[str, str]:
    artist, separator, song = credit.partition('_')
    return artist, song.replace('_', ' ') if separator else artist


def split_expansion_full_name(full_name: str) -> tuple[str | None, str]:
    series, separator, expansion = full_name.partition('-')
    return (series, expansion) if separator else (None, series)


def proposed_text(full_name: str, song_name: str, card_count: int,
                  when: datetime) -> tuple[str, str]:
    name = ' '.join(''.join(
        char for char in full_name
        if char not in '<>' and (char.isprintable() or char.isspace())
    ).split()) or 'Pokémon'
    month = when.astimezone(ZoneInfo('Europe/Brussels')) if when.tzinfo else when
    prefix = f'Top {card_count} Most Expensive '
    suffix = f' Cards ({month:%B %Y})'
    budget = 100 - len(prefix) - len(suffix)
    if len(name) > budget:
        name = name[:budget - 1].rstrip() + '…'
    artist, song = split_artist_song(song_name)
    series, expansion = split_expansion_full_name(full_name)
    series_tag = series.strip().replace(' ', '').replace('&', '') if series else 'pokemoncards'
    description = dedent(f"""
        Which card from {full_name} is worth the most right now? Here are the Top {card_count} Most Expensive Cards ranked by market price! 💎

        Do you own any of these? Let me know in the comments! 👇

        🎵 Music: {song} by {artist}

        ━━━━━━━━━━━━━━━━━━━━━━
        🔔 Subscribe for weekly Pokemon TCG price updates!
        ━━━━━━━━━━━━━━━━━━━━━━

        #pokemon #pokemontcg #pokemoncards #{expansion.strip().replace(' ', '')} #{series_tag} #pokemonshorts #tcgcommunity #pokemoncollector #pokemonpulls #rarepokemon #top10 #cardprices #pokemonmarket
        """)
    return prefix + name + suffix, description
