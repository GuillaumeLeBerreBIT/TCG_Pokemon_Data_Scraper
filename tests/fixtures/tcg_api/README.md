# TCG API response fixtures

Real response bodies pasted by Guillaume on 2026-11-22 (captured via Postman; **response
headers were not included**, so quota/reset headers are still unknown).

- `episodes_page1.json`: page 1 of the episodes list. Full and unmodified except for
  whitespace. `paging`: 10 pages, 20 per page, 188 results.
- `episode_cards_crown_zenith_page1_TRIMMED.json`: page 1 of the cards for episode 21
  (Crown Zenith), **trimmed to 4 of the 20 cards** (verbatim card objects; `data` array cut,
  `paging`/`results` kept: 12 pages, 230 results). Chosen for shape variety: string and integer
  `card_number` (Pikachu 160), full and sparse `graded` blocks (Zeraora VMAX has only `psa10`).
  Dry-run needs at least 15 cards, so a fixture builder must extend this set; the full 20-card
  page can replace it if wanted.

Observations that matter for the design:
- Catalog is ordered newest release first, so "start at page 1, first unused" favoured the
  newest sets.
- `cards_total` is unreliable (Delta Reign is released and has prices but reports 0;
  MEP Black Star Promos too); `released_at` can be in the future (Flowing Fists, 2027-02-05).
- A set's own name can equal its series name ("Mega Evolution" set id 230 vs series id 17), so
  name-based mapping must go through id/slug.
- Cards `results` (230) differs from the episode's `cards_total` (160), because the list
  includes Trainer Gallery cards etc.
