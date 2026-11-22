# Pokémon TCG Homelab Dashboard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move the Pokémon Shorts pipeline from GitHub Actions to a homelab Docker Compose stack with a private dashboard, a persisted expansion catalog, a rolling-cycle queue, per-stage run history, YouTube stats and a hard TCG API budget gate.

**Architecture:** One image, three Compose services: `web` (FastAPI + Jinja + HTMX), `worker` (Brussels-time scheduler + one sequential run executor) and `postgres`. The `runs` table is the job queue (`FOR UPDATE SKIP LOCKED`). New code lives in a `homelab/` package that wraps the existing `app/` render/upload code; `app/` behavior is unchanged. Dry-run mode uses recorded fixtures, no network, no uploads.

**Tech Stack:** Python 3.12+, FastAPI, Jinja2, HTMX (vendored file, no JS build), psycopg 3 (+ pool), Postgres 16, pytest, httpx (TestClient), Docker Compose. Scheduler is a plain tick loop with `zoneinfo`, no scheduler library.

**Spec:** `docs/superpowers/specs/2026-11-22-homelab-dashboard-design.md` (read it first; approved mockup described in its Dashboard section).

## Global Constraints

- TCG API (RapidAPI Basic plan): app hard limit **90 calls/day** (rolling 24 hours, manual runs included, no override), throttle **≤20/min**, warn at **70/day**; both enforced before sending, slot reserved first; failed calls count; never rely on a 429.
- Plan limits (never exceeded by design): 100/day, 30/min; overage is billed.
- Provider quota/reset headers are NOT available; the app counts only its own calls. Dashboard shows account-wide usage as "not available from the API, see the RapidAPI dashboard". `x-ratelimit-*` headers, if ever seen, are logged only, never the gate.
- Per-set card request stays: `GET episodes/{id}/cards`, `page=1`, `per_page=30`, `sort=price_highest`; a set needs **≥15 usable cards** (existing rule), max 20 used.
- Eligibility signals: logo present, `released_at` not in the future, not already published this cycle. Never rely on `cards_total`. Map names to IDs via id/slug only.
- Timezone Europe/Brussels. Initial slots (Brussels local, editable, my call: current UTC cron 10/13/16/19/21 expressed in today's CET): **11:00, 14:00, 17:00, 20:00, 22:00**.
- Missed slots are skipped, not queued. Failed runs retry on the next slot at most **twice**, then the set returns to the queue head and shows in Needs attention.
- Coverage counts only after a **confirmed** YouTube upload. Upload writes an `uploading` marker first; crash → `uncertain`, reconcile by listing recent channel uploads before any retry. Keep the MP4 until upload confirmed + **7 days**; raw card responses pruned after ~**30 days**.
- YouTube scopes already present: `youtube.upload`, `youtube.readonly` (no re-auth). YouTube quota tracked separately, default **10,000 units/day**. Stats refresh once a day.
- Dry-run: render only, no upload, **zero** TCG calls, recorded catalog + cards, assets cached locally. **Default is dry-run on**; live needs `HOMELAB_DRY_RUN=0`.
- No live TCG or YouTube call in any test or during development without Guillaume's say-so. Tests forbid network (`socket.socket.connect`, `requests.sessions.Session.request`) like the existing tests.
- Preserve commits 7c4710b, 1f2e3de, 68f747d: existing `tests/test_*.py` must keep passing unchanged.
- The GitHub workflow `.github/workflows/upload_video.yml` is NOT modified until Guillaume says go (runbook only).
- Secrets only in an env file outside Git. Access control is Tailscale only; no in-app login.
- Dark theme, yellow accent, Inter + JetBrains Mono, single column on mobile.

## Review Focus

Failure modes the spec implies; each has a test in the owning task:
1. Catalog sync dies mid-way (page 4 of 10 errors) → previous complete catalog still served, no half-written rows (Task 6).
2. Web "publish now" and worker reserve budget at the same instant → never exceeds 90 (Task 4).
3. Picked set has <15 cards or no logo → next set is tried, each attempt spends one gated call, loop stops at budget (Task 9).
4. Worker killed mid-upload → run `uncertain`, restart never re-uploads before reconcile (Task 10).
5. Every eligible set already published this cycle (or catalog empty) → new cycle starts / clear "nothing to publish" state, no exception (Task 7).
6. Slot during DST change or while a run is still active → no double fire, slot skipped and recorded (Task 11).

## File Structure

```
requirements-homelab.txt        pytest.ini          docker-compose.dev.yml   Dockerfile   docker-compose.yml
homelab/
  config.py        Settings from env
  clock.py         Clock protocol, SystemClock, FakeClock
  db.py            connect(), migrate()
  migrations/001_init.sql
  budget.py        BudgetGate
  tcg_client.py    TCGClient protocol, RapidApiTCGClient, RecordedTCGClient
  eligibility.py   ineligible_reason()
  catalog.py       sync_catalog()
  selector.py      cycles + queue controls
  runs.py          run/stage/log persistence, claim, status transitions
  pipeline.py      execute_run(): stage orchestration + adapters to app/
  youtube_service.py   Uploader protocol, YouTubeUploader, NoopUploader, reconcile, stats, quota
  scheduler.py     slots, on_tick()
  worker.py        process entry point
  retention.py     MP4 + raw-card pruning
  history_import.py
  attention.py     Needs-attention queries
  web/ app.py, deps.py, routes/{home,queue,runs,videos,budget}.py, templates/, static/
app/cards.py        extracted pure card parsing (Task 3)
scripts/build_fixtures.py   extends cards fixture + placeholder images
tests/homelab/      one test module per module above + conftest.py
docs/homelab-runbook.md
```

---

### Task 1: Scaffold, settings, clock, test database

**Files:**
- Create: `requirements-homelab.txt`, `pytest.ini`, `docker-compose.dev.yml`, `homelab/__init__.py`, `homelab/config.py`, `homelab/clock.py`, `tests/homelab/__init__.py`, `tests/homelab/conftest.py`, `tests/homelab/test_config.py`
- Commit first: the existing uncommitted spec, this plan and `tests/fixtures/`.

**Interfaces:**
- Produces: `Settings(database_url: str, data_dir: Path, dry_run: bool, tcg_key: str|None, tcg_host: str|None, timezone: str)` frozen dataclass; `load_settings(env: Mapping[str,str] = os.environ) -> Settings` (`HOMELAB_DRY_RUN` default `"1"`, `DATABASE_URL`, `HOMELAB_DATA_DIR` default `/srv/pokemon-tcg`, `TCG_BEARER`, `TCG_HOST`).
- Produces: `Clock` protocol `now() -> datetime` (tz-aware UTC); `SystemClock`; `FakeClock(start: datetime)` with `advance(delta: timedelta)`.
- Produces pytest fixtures: `db` (psycopg `Connection`, `dict_row`, isolated schema created from migrations, dropped after; skips with a clear message if `TEST_DATABASE_URL` unset), `connect` (zero-arg callable returning a new connection to the same schema), `clock` (`FakeClock` at `2026-11-22T12:00Z`), and an autouse fixture forbidding network like `tests/test_upload_metadata.py`.

- [ ] **Step 1: Commit existing docs and fixtures** — `git add docs tests/fixtures && git commit -m "docs: homelab dashboard design, plan and API fixtures"`.
- [ ] **Step 2: Write failing tests** in `test_config.py`: `load_settings({})` has `dry_run is True`, `data_dir == Path('/srv/pokemon-tcg')`; `load_settings({'HOMELAB_DRY_RUN':'0','DATABASE_URL':'x'}).dry_run is False`; `FakeClock.advance(timedelta(hours=1))` moves `now()` by one hour.
- [ ] **Step 3: Run** `pytest tests/homelab/test_config.py -v` → FAIL (module missing).
- [ ] **Step 4: Implement** the files. `requirements-homelab.txt`: `fastapi`, `uvicorn[standard]`, `jinja2`, `python-multipart`, `psycopg[binary]`, `psycopg_pool`, `httpx`, `pytest`, each pinned to a current version (`pip index versions` to choose). `docker-compose.dev.yml`: only a `db` service (postgres:16, user/password/db `tcg`, port `127.0.0.1:5433:5432`). `pytest.ini`: `testpaths = tests`.
- [ ] **Step 5: Create venv and run everything** — `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-homelab.txt && docker compose -f docker-compose.dev.yml up -d db`, then `TEST_DATABASE_URL=postgresql://tcg:tcg@localhost:5433/tcg .venv/bin/pytest -q`. Expected: new config tests PASS, existing tests still PASS (`db` fixture is exercised from Task 2).
- [ ] **Step 6: Commit** — `feat(homelab): scaffold settings, clock and test setup`.

---

### Task 2: Schema and migration runner

**Files:** Create `homelab/db.py`, `homelab/migrations/001_init.sql`, `tests/homelab/test_db.py`. Modify `tests/homelab/conftest.py` (the `db` fixture now calls `migrate`).

**Interfaces:**
- Produces: `connect(url: str, schema: str|None = None) -> psycopg.Connection` (row factory `dict_row`, `search_path` set when `schema`); `migrate(conn) -> list[str]` applies unapplied `migrations/*.sql` in filename order, recording them in `schema_migrations(name text primary key, applied_at timestamptz)`; returns names applied; idempotent.
- Produces tables (columns the later tasks rely on; timestamps are `timestamptz`):
  - `expansions(id int pk, name, slug, logo_url, released_at date, series_name, cards_total int, raw jsonb, synced_at)`
  - `catalog_syncs(id serial pk, started_at, finished_at, status text 'complete'|'failed', pages int, error text)`
  - `cycles(id serial pk, started_at, closed_at null)`
  - `queue_entries(id serial pk, cycle_id fk, kind text default 'set', subject_id int, position int, state text 'queued'|'held'|'published'|'skipped', unique(cycle_id, kind, subject_id))`
  - `runs(id serial pk, kind text 'set'|'catalog_sync', subject_id int null, trigger text 'schedule'|'manual', status text 'queued'|'running'|'waiting_budget'|'succeeded'|'failed'|'uncertain'|'skipped', dry_run bool, attempt int default 1, parent_run_id null, queue_entry_id null, context jsonb default '{}', waiting_until null, error text null, created_at, started_at, finished_at)`
  - `run_stages(id serial pk, run_id fk, name text, status text 'pending'|'running'|'succeeded'|'failed'|'skipped'|'waiting', error_class text null, started_at, finished_at)`; `run_logs(id bigserial pk, run_id fk, stage text null, ts, level text, message text)`
  - `api_calls(id bigserial pk, ts, provider text 'tcg'|'youtube', endpoint text, status_code int null, ok bool null, units int default 1, run_id null)`
  - `videos(id serial pk, run_id fk, kind, subject_id int, youtube_id null, url null, state text 'uploading'|'uncertain'|'confirmed', counts_toward_coverage bool default true, file_path text null, published_at null, delete_after date null)`; `video_stats(video_id fk, fetched_on date, views int, likes int, pk(video_id, fetched_on))`
  - `run_card_payloads(run_id pk fk, payload jsonb, created_at)`; `settings(key text pk, value jsonb)`; `import_unmapped(name text pk, month date, resolved_expansion_id int null)`.

- [ ] **Step 1: Failing tests** in `test_db.py`: `migrate` on a fresh schema returns `['001_init.sql']`, second call returns `[]`; every table above exists (query `information_schema.tables`); inserting two `queue_entries` with the same `(cycle_id, kind, subject_id)` raises `psycopg.errors.UniqueViolation`.
- [ ] **Step 2: Run** `pytest tests/homelab/test_db.py -v` → FAIL.
- [ ] **Step 3: Implement** `db.py` and the SQL exactly per the table list above (add indexes on `api_calls(provider, ts)`, `runs(status)`).
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** — `feat(homelab): postgres schema and migration runner`.

---

### Task 3: Extract card parsing from `TCGApi` (no behavior change)

**Files:** Create `app/cards.py`, `tests/homelab/test_cards.py`. Modify `app/TCGApi.py:47-90` (`retrieve_cards_list`).

**Interfaces:**
- Produces: `build_cards_dict(cards_list: list[dict], images_dir: str, fetch_image: Callable[[str], bytes], limit: int = 20) -> dict` — the existing loop moved verbatim (skip cards without `name_numbered` or `image`; tcg_player market price, fallback cardmarket `lowest_near_mint`; `psa10Price`; filenames sanitized; result sorted ascending by `marketPrice`).
- `TCGApi.retrieve_cards_list` keeps its signature and calls `build_cards_dict` with `fetch_image` doing `requests.get(url)` + `raise_for_status()` + `.content` (so existing tests that patch `app.TCGApi.requests.get` still pass).

- [ ] **Step 1: Failing test** `test_cards.py` using the 4-card fixture `tests/fixtures/tcg_api/episode_cards_crown_zenith_page1_TRIMMED.json` and a fake `fetch_image` returning `b'png'`: result has 4 entries, keys equal each card's `name_numbered`, sorted ascending by `marketPrice`, every `imgPath` exists inside `tmp_path`; the Pikachu card with integer `card_number` does not raise; a card with `image=None` is skipped; `limit=2` keeps 2.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** by moving the loop; the old method delegates.
- [ ] **Step 4: Run** `pytest tests/test_api_data.py tests/homelab/test_cards.py -v` → all PASS.
- [ ] **Step 5: Commit** — `refactor(tcg): extract pure card parsing into app/cards.py`.

---

### Task 4: Budget gate

**Files:** Create `homelab/budget.py`, `tests/homelab/test_budget.py`.

**Interfaces:**
- Consumes: `connect` callable, `Clock`.
- Produces:
  - `class BudgetExceeded(Exception)` with `.retry_at: datetime`, `.reason: Literal['daily','rate']`.
  - `@dataclass Usage(last_24h: int, last_minute: int, today: int, month: int, daily_limit: int, warn: bool, window_resets_at: datetime|None)` (`today`/`month` use Brussels calendar boundaries; the limit uses rolling 24h).
  - `class BudgetGate: __init__(self, connect, clock, daily_limit=90, per_minute_limit=20, warn_at=70)`; `reserve(self, *, endpoint: str, run_id: int|None = None) -> int` inserts an `api_calls` row (`provider='tcg'`, `ok` NULL) in its **own committed transaction** guarded by `pg_advisory_xact_lock`, returns its id, raises `BudgetExceeded` when the 24h count ≥ daily_limit (`retry_at` = oldest counted call + 24h) or the 60s count ≥ per_minute_limit (`retry_at` = oldest in the minute + 60s); `complete(self, call_id: int, status_code: int|None, ok: bool) -> None`; `usage(self) -> Usage`.
  - Reserved-but-never-completed rows (crash) still count.

- [ ] **Step 1: Failing tests** (`db`, `connect`, `clock` fixtures): 90 reserves succeed, the 91st raises `BudgetExceeded(reason='daily')` and `retry_at == first_call_ts + 24h`; after `clock.advance(24h + 1s)` one reserve succeeds; 20 reserves within a minute then the 21st raises `reason='rate'` and succeeds after advancing 61s; `complete(id, 500, False)` does not lower the count; `usage().warn` flips true at 70; two threads each reserving 60 times in parallel (with a fresh connection each) yield exactly 90 successes in total (Review Focus 2); a row with `provider='youtube'` is not counted.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** `BudgetGate`; count only `provider='tcg'`.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** — `feat(homelab): rolling 24h TCG budget gate with throttle`.

---

### Task 5: TCG client (real + recorded) and fixture builder

**Files:** Create `homelab/tcg_client.py`, `scripts/build_fixtures.py`, `tests/homelab/test_tcg_client.py`; generated: `tests/fixtures/tcg_api/episode_cards_crown_zenith_page1.json` (≥15 cards) and `tests/fixtures/tcg_api/images/*.png` (placeholder PNGs, committed, small).

**Interfaces:**
- Consumes: `BudgetGate`, `Settings`.
- Produces:
  - `class TCGClient(Protocol)`: `list_expansions_page(page: int, run_id: int|None = None) -> dict` (raw body: `{'data': [...], 'paging': {'current','total','per_page'}, 'results': int}`); `list_cards(expansion_id: int, run_id: int|None = None) -> dict` (raw body, same envelope); `fetch_image(url: str) -> bytes`.
  - `RapidApiTCGClient(settings, gate, session: requests.Session|None = None, sleep=time.sleep)`: every API call does `gate.reserve(endpoint=..., run_id=...)` first, sends with headers `x-rapidapi-key`/`x-rapidapi-host`, then `gate.complete(...)` in a `finally` (exceptions and non-2xx both complete with `ok=False`); the 'rate' case sleeps `retry_at - now` (≤60s) and retries the reserve once, the 'daily' case propagates `BudgetExceeded`. `list_cards` sends `params={'page':'1','per_page':'30','sort':'price_highest'}` and the path `episodes/{id}/cards`; `list_expansions_page` uses `episodes/` with `params={'page': page}`. `fetch_image` is a plain GET to the image host: not gated, logged as a run log by the caller.
  - `RecordedTCGClient(fixtures_dir: Path)`: serves `episodes_page1.json` for page 1 (other pages return an empty `data` with the same paging total clamped to 1) and the ≥15-card fixture for any set; `fetch_image` returns the placeholder PNG bytes; makes no network call and no `api_calls` row.
  - `make_client(settings, gate) -> TCGClient`: returns `RecordedTCGClient` when `settings.dry_run`, else `RapidApiTCGClient`. This is the single dry-run seam for TCG.

- [ ] **Step 1: Write `scripts/build_fixtures.py`**: reads the trimmed 4-card file, clones its card objects with varied names/prices to reach 20 cards (keeping the verbatim shapes: integer `card_number`, sparse `graded`), writes the ≥15-card file, and writes one placeholder PNG per card (Pillow, 120×168) under `tests/fixtures/tcg_api/images/`. Run it and commit its outputs.
- [ ] **Step 2: Failing tests** with a mocked `requests.Session`: a successful `list_cards` creates one `api_calls` row, `ok=True`, `status_code=200`, headers contain both rapidapi keys and the request params match the constraints above; a 500 response creates a row with `ok=False` and raises; a network exception still completes the row; with the gate at 90, `list_cards` raises `BudgetExceeded` and the session is never called; `RecordedTCGClient` raises `AssertionError` if `socket` is touched (autouse network block) and creates zero `api_calls` rows; `make_client(Settings(dry_run=True,...), gate)` returns a `RecordedTCGClient`.
- [ ] **Step 3: Run** → FAIL.
- [ ] **Step 4: Implement** per the interface.
- [ ] **Step 5: Run** → PASS.
- [ ] **Step 6: Commit** — `feat(homelab): gated TCG client, recorded client and fixtures`.

---

### Task 6: Catalog sync and eligibility

**Files:** Create `homelab/eligibility.py`, `homelab/catalog.py`, `tests/homelab/test_eligibility.py`, `tests/homelab/test_catalog.py`.

**Interfaces:**
- Produces: `ineligible_reason(row: Mapping, today: date) -> str|None` returning `'no_logo'`, `'future_release'` (`released_at > today`), `'bad_release_date'` (unparseable) or `None`; a null `released_at` is eligible. Ignores `cards_total`.
- Produces: `sync_catalog(conn, client: TCGClient, clock: Clock, run_id: int|None = None, resume_pages: dict[int, dict]|None = None) -> SyncResult(pages: int, expansions: int)`. Fetches page 1, then pages `2..paging.total`, **all in memory first**; only after every page succeeded does it upsert all `expansions` (by `id`, storing `name, slug, logo_url, released_at, series_name, cards_total, raw`) and write a `catalog_syncs` row with `status='complete'` in one transaction. On any failure it writes a `failed` row, leaves `expansions` untouched and re-raises (`BudgetExceeded` included; callers keep fetched pages via `SyncProgress` exception attribute `.pages` so a resumed sync can pass them back as `resume_pages` and skip those calls).
- Produces: `last_complete_sync(conn) -> datetime|None`.

- [ ] **Step 1: Failing tests**: eligibility table-driven from fixture rows (Flowing Fists 2027-02-05 → `future_release`; Delta Reign with `cards_total=0` but released with logo → `None`; row without logo → `no_logo`). Catalog: `RecordedTCGClient` sync stores the 20 fixture sets, series "Mega Evolution" set id 230 and series id 17 are distinct rows keyed by id; a fake client raising on page 4 of 10 leaves previously synced rows unchanged, writes one `failed` sync, and the exception carries the 3 fetched pages; resuming with those pages calls the client only for pages 4–10; running sync twice upserts without duplicates (Review Focus 1).
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** — `feat(homelab): catalog sync by expansion id with eligibility`.

---

### Task 7: Selector (rolling cycle and queue controls)

**Files:** Create `homelab/selector.py`, `tests/homelab/test_selector.py`.

**Interfaces:**
- Produces:
  - `ensure_cycle(conn, clock, rng: random.Random) -> int`: returns the open cycle id; if none, or all of its entries are `published`/`skipped`, closes it and starts a new cycle whose `queue_entries` are all currently eligible sets (per `ineligible_reason`), shuffled with weights favouring sets published longest ago or never (weight = 1 + months since last confirmed publish, capped at 12; never published = 13; my formula, builder may tune), `position` 1..n. Returns `None` when there are zero eligible sets.
  - `pick_next(conn, clock, rng) -> QueueEntry|None`: lowest-position `queued` entry of the open cycle → state `held`; `None` if nothing eligible. Entries whose set became ineligible since cycle start are skipped (state `skipped`).
  - `move_to_top(conn, entry_id)`, `skip(conn, entry_id)` (state `skipped`), `release(conn, entry_id, to_top: bool)` (held → queued), `mark_published(conn, entry_id)`; `queue_view(conn, limit: int) -> list[QueueRow]` (position, set name, logo, released_at, state).
  - Manual "publish now" does not touch the queue unless the set has an entry in the open cycle (then it is `held`); a manual repeat of an already published set does not change coverage (enforced in Task 10 via `counts_toward_coverage=False`).
- `QueueEntry(id, cycle_id, subject_id, position, state)` dataclass.

- [ ] **Step 1: Failing tests** (seeded `random.Random(1)`, recorded fixture sets): new cycle contains exactly the eligible fixture sets (future/no-logo excluded); `pick_next` marks held and returns different sets on successive calls; `move_to_top` makes that set the next pick; `skip` removes it from picks; once all entries are published `ensure_cycle` opens a second cycle (Review Focus 5); with zero eligible sets `pick_next` returns `None` and does not raise; `release(to_top=True)` makes the held set the next pick again; a set published longest ago has a higher weight than one published yesterday (test the weight helper `set_weight(months_since: int|None) -> int`).
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** — `feat(homelab): rolling-cycle selector with queue controls`.

---

### Task 8: Run engine (persistence and state)

**Files:** Create `homelab/runs.py`, `tests/homelab/test_runs.py`.

**Interfaces:**
- Produces:
  - `create_run(conn, *, kind: str, subject_id: int|None, trigger: str, dry_run: bool, queue_entry_id: int|None = None, parent_run_id: int|None = None, attempt: int = 1, status: str = 'queued') -> int`
  - `claim_next_run(conn, clock) -> Run|None`: a single `UPDATE … WHERE id = (SELECT … FOR UPDATE SKIP LOCKED)` taking the oldest `queued` run, or a `waiting_budget` run whose `waiting_until <= now`; sets `running`, `started_at`.
  - `Run` dataclass: `id, kind, subject_id, trigger, status, dry_run, attempt, parent_run_id, queue_entry_id, context: dict`.
  - `set_context(conn, run_id, **updates)` merges into `context` jsonb; `start_stage(conn, run_id, name) -> int`; `finish_stage(conn, stage_id, status, error_class: str|None = None)`; `log(conn, run_id, level, message, stage: str|None = None)`; `finish_run(conn, run_id, status, error: str|None = None)`; `wait_for_budget(conn, run_id, retry_at: datetime)` (status `waiting_budget`, stage `waiting`); `active_run(conn) -> Run|None` (any `running` or `waiting_budget`); `run_detail(conn, run_id) -> RunDetail` (run, stages in order, logs in order); `recent_runs(conn, limit, status: str|None = None)`.
  - Error classes (strings, stored in `run_stages.error_class`): `'tcg_api'`, `'budget'`, `'render'`, `'drive'`, `'youtube'`, `'unknown'`.

- [ ] **Step 1: Failing tests**: two `claim_next_run` calls from two connections never return the same run; a `waiting_budget` run with future `waiting_until` is not claimed and is claimed after `clock.advance`; `run_detail` returns stages and log lines in insertion order; `finish_run` sets `finished_at`; `active_run` is `None` when everything is finished.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** — `feat(homelab): run queue, stages and logs`.

---

### Task 9: Pipeline — pick, fetch cards, render

**Files:** Create `homelab/pipeline.py`, `tests/homelab/test_pipeline_fetch_render.py`. Modify none of `app/`.

**Interfaces:**
- Consumes: `runs.*`, `selector.pick_next`, `TCGClient`, `build_cards_dict`, existing `VideoCreation` and `UploadContentYouTube` (adapter-wrapped).
- Produces:
  - `@dataclass PipelineDeps(conn, clock, settings, tcg: TCGClient, uploader: Uploader, renderer: Callable[[RenderInput], RenderOutput], rng: random.Random)`; `RenderInput(expansion_name: str, logo_path: str, cards: dict)`, `RenderOutput(video_path: str, full_name: str, song_name: str, card_count: int)`. `default_renderer` wraps `VideoCreation(expansion=…, expansion_image_path=…, cards_dict=…).build_clip()`; tests inject a fake that writes a tiny file.
  - `execute_run(deps: PipelineDeps, run: Run) -> None`: dispatches on `run.kind`; for `set`: stages **pick → fetch → render → upload → confirm** (upload/confirm in Task 10). Stage results go in `run.context` (`expansion_id`, `logo_path`, `video_path`, `full_name`, `song_name`, `card_count`) so a resumed run skips stages already `succeeded`.
  - `pick`: uses `run.subject_id` for manual runs, else `pick_next` (attaches `queue_entry_id`); `None` → run `skipped` with log "nothing to publish".
  - `fetch`: downloads the logo (`fetch_image`), calls `tcg.list_cards(expansion_id, run_id)` once, stores the raw response in `run_card_payloads`, builds cards via `build_cards_dict` into `data_dir/images/<run_id>/`. If <15 usable cards or no logo: log the reason, mark that set ineligible for the cycle (`queue_entries.state='skipped'`), re-pick and try the next set, each attempt spending one gated call. `BudgetExceeded` → `wait_for_budget(retry_at)`, stage `waiting`, return (not failed). Other TCG errors → class `tcg_api`, run `failed`.
  - `render`: calls `deps.renderer`; any exception → class `render`; Drive/music errors raised as `DriveError` (defined in `pipeline.py`) → class `drive`. Music assets are cached under `data_dir/assets/` (the adapter copies the downloaded file there on first use and reuses it when present). Output moved to `data_dir/videos/<run_id>.mp4`.
  - Failure of any stage → `finish_run('failed', error)` and the set stays held (Task 11 owns retry).

- [ ] **Step 1: Failing tests** using `RecordedTCGClient` and a fake renderer: a manual run for a fixture set ends with stages pick/fetch/render `succeeded`, one `run_card_payloads` row and `context['video_path']` existing (stop before upload by faking `uploader`); a card payload with 3 usable cards makes the pipeline try a second set (two `list_cards` calls) and the first entry is `skipped` (Review Focus 3); with the gate pre-filled to 90 the run ends `waiting_budget`, `waiting_until` equals the gate's `retry_at`, no stage `failed`; a renderer raising `DriveError` yields `error_class='drive'`; re-running a resumed run whose fetch already succeeded makes zero TCG calls; with an empty queue the run is `skipped`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** — `feat(homelab): pipeline pick, fetch and render stages`.

---

### Task 10: Upload stage, uncertain handling, confirm, dry-run

**Files:** Create `homelab/youtube_service.py`, `tests/homelab/test_upload_stage.py`. Modify `homelab/pipeline.py`.

**Interfaces:**
- Produces:
  - `class Uploader(Protocol)`: `upload(video_path: str, full_name: str, song_name: str, card_count: int) -> str` (YouTube video id); `recent_uploads(since: datetime) -> list[UploadedVideo]` where `UploadedVideo(youtube_id, title, published_at)`.
  - `YouTubeUploader` wraps `UploadContentYouTube(...).upload_to_yt()`; implementer must read `initialize_upload` to confirm which field carries the video id (expected `result['id']`) and adapt the wrapper only. `recent_uploads` lists the channel uploads playlist (YouTube units: channels.list 1, playlistItems.list 1) via `authenticate_youtube()`. Each call writes an `api_calls` row with `provider='youtube'` and unit cost (videos.insert 1600, others 1).
  - `NoopUploader` (dry-run): `upload` raises `AssertionError("upload attempted in dry-run")`; the pipeline never calls it in dry-run.
  - `reconcile_uncertain(deps, video_row) -> Literal['confirmed','not_found']`: looks for an upload by title (the title built by the existing `UploadContentYouTube.video_title`, matched on the set name and month) published after the marker time; found → video `confirmed` with its id/url; not found → leaves `uncertain` (a human decides; no auto-retry).
- `pipeline.execute_run` upload stage: dry-run → stage `skipped`, no `videos` row, run `succeeded`. Live: insert `videos(state='uploading', file_path, delete_after=NULL)` and **commit** before uploading; success → `confirm` stage sets `state='confirmed'`, `youtube_id`, `url`, `published_at`, `counts_toward_coverage = (queue entry existed and not already published this cycle)`, `delete_after = today + 7 days`, queue entry `published`; exception → video `uncertain`, run `uncertain`, class `youtube`. A run with an `uncertain` video is never re-uploaded: retry requires `reconcile_uncertain` first.
- Worker startup calls `mark_orphans_uncertain(conn)`: `videos.state='uploading'` rows with a `running` run become `uncertain`, and their runs `uncertain` (crash recovery).

- [ ] **Step 1: Failing tests** with a fake `Uploader`: happy path produces a confirmed video, queue entry `published`, `delete_after` 7 days out, coverage counted; manual repeat of a published set → `counts_toward_coverage=False`; uploader raising → video `uncertain`, run `uncertain`; a `running` run with an `uploading` row plus `mark_orphans_uncertain` → both `uncertain`, and `execute_run` on that run raises/skips without calling `upload` (Review Focus 4); `reconcile_uncertain` with a recent upload matching the title confirms the video and does not call `upload`; with no match it stays `uncertain`; dry-run run never touches the uploader and ends `succeeded`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** — `feat(homelab): safe upload, reconcile and confirm stages`.

---

### Task 11: Scheduler and worker loop

**Files:** Create `homelab/scheduler.py`, `homelab/worker.py`, `tests/homelab/test_scheduler.py`.

**Interfaces:**
- Produces:
  - `get_slots(conn) -> list[time]` / `set_slots(conn, slots: list[time])` in `settings` key `slots` (default `[11:00, 14:00, 17:00, 20:00, 22:00]` Brussels local); `due_slot(now: datetime, last_checked: datetime, slots, tz='Europe/Brussels') -> datetime|None` returns the most recent slot instant in `(last_checked, now]` (DST-safe via `zoneinfo`); at most one slot per call; older missed slots are ignored.
  - `on_tick(deps: PipelineDeps, last_checked: datetime) -> datetime`: if a slot is due: (a) if `active_run` exists, insert a run `skipped` with log "slot skipped: run in progress"; (b) else if a failed `set` run exists with `attempt < 3` whose queue entry is `held`, create a retry run (`attempt+1`, `parent_run_id`); (c) else if a held entry's latest run has `attempt == 3` and `failed`, `release(to_top=True)` and fall through to a normal pick; (d) else create a scheduled `set` run. Also enqueues a `catalog_sync` run when the last complete sync is >30 days old or missing (live mode only; dry-run seeds from fixtures via a one-off command). Returns the new `last_checked`.
  - `worker.main()`: loop every 15 s: `on_tick`, then `claim_next_run` → `execute_run` (one at a time); `catalog_sync` runs call `sync_catalog` with `resume_pages` taken from `run.context` and persist fetched pages back on `BudgetExceeded`; on start calls `mark_orphans_uncertain`; handles SIGTERM by finishing the current stage boundary.

- [ ] **Step 1: Failing tests** with `FakeClock`: a slot at 20:00 Brussels fires once when ticking across it and not twice on the next tick; across the 2027-03-28 DST change the 20:00 slot still maps to the right UTC instant (assert both sides of the change); two slots missed (clock jumped 6h) fire only the latest; a slot while a run is `running` yields one `skipped` run and no new `queued` run (Review Focus 6); a failed run with attempt 1 produces a retry with attempt 2 and `parent_run_id`; attempt 3 failed releases the entry to the queue head and the next scheduled run picks that same set; stale/missing sync enqueues exactly one `catalog_sync` run.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** — `feat(homelab): slot scheduler, retry policy and worker loop`.

---

### Task 12: YouTube stats and quota tracking

**Files:** Modify `homelab/youtube_service.py`, `homelab/scheduler.py`; Create `tests/homelab/test_stats.py`.

**Interfaces:**
- Produces: `Uploader.video_stats(ids: list[str]) -> dict[str, VideoStats]` (`VideoStats(views: int, likes: int)`, `videos.list part=statistics`, 1 unit per call, batches of 50, logged in `api_calls` provider `youtube`); `refresh_stats(conn, uploader, clock) -> int` writes one `video_stats` row per confirmed video per day (idempotent per `(video_id, fetched_on)`); `youtube_units_today(conn, clock) -> int` (Brussels day); `YOUTUBE_DAILY_UNITS = 10_000`. The tick enqueues nothing; `on_tick` calls `refresh_stats` once per Brussels day after 06:00 when not dry-run, and `refresh_stats` is skipped (not failed) if `youtube_units_today + planned > 10_000`.

- [ ] **Step 1: Failing tests**: two confirmed videos → one batched call, two rows; second call the same day writes no duplicates; the stats call writes `api_calls(provider='youtube', units=1)`; dry-run never calls it; `youtube_units_today` sums only today's rows.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** — `feat(homelab): daily YouTube stats and quota tracking`.

---

### Task 13: History import

**Files:** Create `homelab/history_import.py`, `tests/homelab/test_history_import.py`, `scripts/import_history.py`.

**Interfaces:**
- Produces:
  - `read_state_history(repo_path: Path) -> list[MonthSnapshot]` using `git log --follow -p -- db/state.json` (or `git show <sha>:db/state.json` per commit), one `MonthSnapshot(month: date, used_names: list[str])` per month, taking the last state before each monthly reset (the list shrinking marks a reset; Aug 177, Sep 143, Oct 20 are the expected totals in this repo's history).
  - `map_names(conn, names: list[str]) -> MapResult(mapped: dict[str,int], unmapped: list[str])` matching against `expansions.name`/`slug` (normalized: casefold, strip non-alphanumerics); when two sets share a name (set vs series, e.g. "Mega Evolution"), prefer the row that is a set (the `expansions` table only holds sets) and log the ambiguity if more than one match.
  - `import_history(conn, snapshots) -> ImportReport(months: int, mapped: int, unmapped: int)`: stores monthly totals for the coverage chart (`settings` key `history_totals`), seeds the **current month's cycle** (`cycles` + `queue_entries` marked `published`) from mapped names, and writes unmapped names to `import_unmapped`.
  - `live_run_blockers(conn) -> list[str]`: non-empty while any `import_unmapped.resolved_expansion_id IS NULL`; the worker refuses live (non-dry-run) runs while it is non-empty, shown on the dashboard.
  - `resolve_unmapped(conn, name: str, expansion_id: int)`.

- [ ] **Step 1: Failing tests** using a tiny temporary git repo built in `tmp_path` with three `state.json` commits (including a reset): snapshots have the right totals; "Play! Pokémon Prize Pack Series Nine" maps through slug normalization when present in `expansions`; an unknown name ends in `unmapped`; `live_run_blockers` blocks until `resolve_unmapped`; a name matching both set and series rows (fixture "Mega Evolution") maps to the set's id 230.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement** (`scripts/import_history.py` is a thin CLI over `import_history`, defaulting to dry output). **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** — `feat(homelab): import monthly history from state.json git history`.

---

### Task 14: Retention

**Files:** Create `homelab/retention.py`, `tests/homelab/test_retention.py`. Modify `homelab/worker.py` (daily call).

**Interfaces:**
- Produces: `prune(conn, clock, data_dir: Path) -> PruneReport(videos_deleted: int, payloads_deleted: int)`: deletes the MP4 for confirmed videos with `delete_after < today` (keeping a preview if one exists; clears `file_path`), never deletes files of `uploading`/`uncertain` videos or videos not confirmed; deletes `run_card_payloads` older than 30 days; also removes `data_dir/images/<run_id>/` of finished runs older than 30 days.

- [ ] **Step 1: Failing tests** with temp files: a confirmed video 8 days after confirmation loses its file, one at day 6 keeps it, an `uncertain` video keeps its file regardless of age, a 31-day-old payload is deleted and a 29-day-old one kept.
- [ ] **Step 2–4:** run (FAIL), implement, run (PASS).
- [ ] **Step 5: Commit** — `feat(homelab): retention for videos and raw card payloads`.

---

### Task 15: Web skeleton, layout and Home

**Files:** Create `homelab/web/app.py`, `homelab/web/deps.py`, `homelab/web/routes/home.py`, `homelab/attention.py`, `homelab/web/templates/{base.html,home.html,_partials/*.html}`, `homelab/web/static/{app.css,htmx.min.js}`, `tests/homelab/test_web_home.py`, `tests/homelab/test_attention.py`.

**Interfaces:**
- Produces:
  - `create_app(settings: Settings | None = None, connect=None, clock=None) -> FastAPI` (dependency overrides for tests); sync routes; `get_conn` dependency yielding a request-scoped connection.
  - `attention_items(conn, clock) -> list[AttentionItem(kind, title, detail, link)]` for: failed runs (not yet superseded), `uncertain` videos/runs, `waiting_budget` runs (with reset time), unresolved `import_unmapped`, usage ≥ warn threshold; ordered most severe first.
  - Home page (`GET /`) shows, in the approved mockup's layout: dry-run badge when `settings.dry_run`; Needs-attention card; stats row (last upload, next slot, sets published this month, days of queue left); latest-run pipeline with stage chips and log tail; budget ring `used/90`; up-next queue (5 rows); coverage heatmap for the current month; recent videos with views/likes. `htmx.min.js` is a vendored pinned file (download once at build time, commit). Sidebar nav: Home, Queue, Runs, Videos, Budget; mobile: single column with bottom/top nav.
  - Visual reference: `dashboard-v2-dark.html` from the brainstorm session; if it is no longer available, follow the Dashboard section of the spec.

- [ ] **Step 1: Failing tests**: `attention_items` returns one item per condition above and none on an empty DB; `GET /` with seeded data (one failed run, 3 stage rows, usage 74, one video) returns 200 and contains the failed run's set name, `74`, `90`, and "DRY RUN" when `dry_run=True` and not when `False`; empty DB `GET /` returns 200 with friendly empty states (no queue, no runs).
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Manual look** — `uvicorn` against the dev DB with recorded fixtures, screenshot at desktop and 390px width and compare with the mockup (report differences to Guillaume, do not silently deviate).
- [ ] **Step 6: Commit** — `feat(homelab): web app skeleton, layout and home page`.

---

### Task 16: Queue / Catalog page and actions

**Files:** Create `homelab/web/routes/queue.py`, `homelab/web/templates/{queue.html,_partials/queue_row.html}`, `tests/homelab/test_web_queue.py`.

**Interfaces:**
- Routes: `GET /queue` (up-next list from `queue_view`, catalog browser with search, series filter, eligibility reason and "published this cycle"); `POST /queue/{entry_id}/skip`, `/move-top`; `POST /catalog/{expansion_id}/publish-now` creates a manual run (`trigger='manual'`, `subject_id`, `dry_run=settings.dry_run`) and redirects to `/runs/{id}`; `POST /catalog/sync` creates a `catalog_sync` run (409 if one is queued/running). HTMX responses return the refreshed row/partial. All budget enforcement stays in the worker (the web never calls the TCG API).

- [ ] **Step 1: Failing tests** (TestClient): skip/move-top change `queue_view` order and return the partial; publish-now creates exactly one `queued` run with the right `subject_id`; publishing an ineligible (future) set returns 400 with the reason; sync twice → second returns 409; the page lists the reason text for a no-logo set.
- [ ] **Step 2–4:** run (FAIL), implement, run (PASS). **Step 5: Commit** — `feat(homelab): queue and catalog page with controls`.

---

### Task 17: Runs list and run detail

**Files:** Create `homelab/web/routes/runs.py`, `homelab/web/templates/{runs.html,run_detail.html}`, `tests/homelab/test_web_runs.py`.

**Interfaces:**
- Routes: `GET /runs` (filter by status, trigger), `GET /runs/{id}` (stage timeline with durations, error class, full log with level colours, link to the YouTube video, waiting-for-budget reset time), `POST /runs/{id}/retry` (only for `failed` runs: creates a retry run reusing `context` so completed stages are skipped; 409 for `uncertain`), `POST /runs/{id}/reconcile` (for `uncertain` videos: enqueues a reconcile via the worker, which calls `reconcile_uncertain`). Log lines never include secrets (the logger redacts the RapidAPI key and OAuth tokens; tested here).

- [ ] **Step 1: Failing tests**: detail page shows stage names in order and log messages; a run with `error_class='drive'` shows the Drive guidance text; retry on a `failed` run creates a `queued` run whose context keeps `video_path`; retry on `uncertain` → 409; a log message containing the configured API key is rendered as `***`.
- [ ] **Step 2–4:** run (FAIL), implement, run (PASS). **Step 5: Commit** — `feat(homelab): runs list, run detail and retry`.

---

### Task 18: Videos/Coverage and Budget pages

**Files:** Create `homelab/web/routes/{videos,budget}.py`, `homelab/web/templates/{videos.html,budget.html}`, `tests/homelab/test_web_videos_budget.py`.

**Interfaces:**
- `GET /videos`: confirmed videos (title, set, published date, YouTube link, latest views/likes and delta), monthly coverage (sets published vs eligible) from imported history + live, heatmap by day, days-of-queue-left. `GET /budget`: today (rolling 24h) / month usage with the 90 limit and 70 warning, per-minute usage, daily and monthly series, the next window reset time, the account-wide note "not available from the API, see the RapidAPI dashboard", separate YouTube quota meter `used/10,000`, last 50 `api_calls` rows with run links, and the settings form for slots (`POST /settings/slots`, validates `HH:MM`, 1–12 slots).

- [ ] **Step 1: Failing tests**: seeded videos/stats render titles and the latest view count; imported history months appear in the coverage list; budget page shows `used/90` equal to the gate's `usage()` and the account-wide note; posting invalid slots returns 422 and leaves the stored slots unchanged; valid slots persist and are returned by `get_slots`.
- [ ] **Step 2–4:** run (FAIL), implement, run (PASS). **Step 5: Commit** — `feat(homelab): videos, coverage and budget pages`.

---

### Task 19: Containers and runbook

**Files:** Create `Dockerfile`, `docker-compose.yml`, `.dockerignore`, `.env.example`, `docs/homelab-runbook.md`, `tests/homelab/test_compose_files.py`.

**Interfaces:**
- One image (Python slim + ffmpeg, installs `requirements.txt` + `requirements-homelab.txt`); services `web` (`uvicorn homelab.web.app:create_app --factory`), `worker` (`python -m homelab.worker`), `postgres:16`; volumes under `/srv/pokemon-tcg/{videos,images,assets,postgres}`; `env_file` pointing outside the repo; healthchecks (`/healthz` route added to the web app, worker writes a heartbeat row in `settings`); `HOMELAB_DRY_RUN` defaults to `1` in the compose file; the dry-run profile uses a separate database name so dry-run rows never mix with live data. `.env.example` lists variable names only.
- Runbook sections: homelab setup (follow `GuillaumeLeBerreBIT/homelab` `docs/adding-an-app.md`, host `tcg.uniroo.dev`, Tailscale), first-time `migrate`, history import, Postgres backup (`pg_dump` cron to `/srv/pokemon-tcg/backups`, my proposal; open item for Guillaume), and the **cutover steps from the spec verbatim**, marked "do not run until Guillaume says go": dry-run renders on recorded samples; disable the GitHub cron and the state-commit step; one real upload; enable the schedule; the old workflow stays disabled for rollback.

- [ ] **Step 1: Failing test** `test_compose_files.py` (parses YAML): three services exist, `HOMELAB_DRY_RUN` default is `"1"`, no service publishes postgres to a non-loopback interface, `.env.example` has no values that look like keys, `.github/workflows/upload_video.yml` is byte-identical to `origin/main` (guards the constraint).
- [ ] **Step 2–4:** run (FAIL), implement, run (PASS). `docker compose config` must succeed.
- [ ] **Step 5: Commit** — `feat(homelab): containers, compose stack and runbook`.

---

### Task 20: End-to-end dry-run

**Files:** Create `tests/homelab/test_e2e_dry_run.py`.

- [ ] **Step 1: Write the test**: settings `dry_run=True`, `RecordedTCGClient`, fake renderer, `NoopUploader`, `FakeClock`. Sequence: `sync_catalog` → `import_history` with one unmapped name → `GET /` shows the blocker → `resolve_unmapped` → tick across a slot → `claim_next_run` → `execute_run` → assert: run `succeeded`, stages pick/fetch/render succeeded and upload `skipped`, **`api_calls` has zero `tcg` rows and zero `youtube` rows**, no `videos` row, `GET /runs/{id}` shows the log, `GET /budget` shows `0/90`. A second tick at the next slot picks a different set.
- [ ] **Step 2: Run** the whole suite: `TEST_DATABASE_URL=… .venv/bin/pytest -q` → all PASS (existing + new).
- [ ] **Step 3: Real render smoke test (offline)** — with the real `default_renderer` and the recorded fixtures, render one video locally (`HOMELAB_DRY_RUN=1`), confirm the MP4 plays and the layout matches 1f2e3de (Guillaume reviews the file; if music needs Drive, use a cached local file and report that Drive was not touched).
- [ ] **Step 4: Commit** — `test(homelab): end-to-end dry-run`.
- [ ] **Step 5: Stop and report** to Guillaume with the dry-run output. Cutover is not started.
