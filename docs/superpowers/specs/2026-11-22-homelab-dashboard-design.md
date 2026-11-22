# Pokémon TCG Homelab Dashboard — Design

**Date:** 2026-11-22
**Status:** Draft for approval
**Branch:** `feat/homelab-dashboard` (worktree `TCG_Pokemon_Homelab`)

## Intent

Today the Pokémon "most expensive cards" Shorts pipeline runs on GitHub Actions five times a
day, picks the first unused set from the TCG API, renders a video and uploads it to YouTube.
State is a `used_expansions` list of set *names* in `db/state.json`, committed to Git by
Actions after every run. There is no run history, no visibility into failures, no control
over which set is next, and no tracking of TCG API usage, which is a paid-overage free tier.

Guillaume wants to move execution and scheduling to his homelab, keep publishing fully
automatic, and get a private dashboard (phone-friendly) that shows what ran, what failed and
why, what is queued, what was published, and how close he is to the API limits. He wants to
spend less time babysitting the pipeline.

## Goals

- Run scheduled generation and publishing on the homelab, automatically.
- Persist an expansion catalog by expansion **ID**, synced roughly monthly.
- Browse sets, manually run a set, and select automatically from an adjustable, shuffled queue.
- Show every scheduled and manual run with per-stage success/failure and actionable logs.
- Show uploaded videos, monthly set coverage (drain rate), and basic YouTube stats.
- Track TCG API calls per day and per month, and enforce a hard limit so he is never charged.
- Model work as generic *video jobs* (kind + subject ID) so card/series videos can be added later.

## Non-goals

- A general homelab service hub (separate project).
- Card-level or other-series videos (only the `set` kind is built now; naming leaves room).
- Push/email notifications (dashboard only for now).
- Changing the existing per-set card request, video rendering, or YouTube upload behavior.
- Re-architecting the video layout. Preserve 7c4710b (artwork/price fixes), 1f2e3de (video
  layout, optional PSA 10 badge), 68f747d (YouTube title handling).

## Anti-goals (failure even if it "works")

- Any charge from TCG API overage (limits: 100 calls/day and 30/minute on the Basic plan;
  exceeding either is billed, not blocked).
- Duplicate YouTube uploads from retries after an uncertain upload outcome.
- Both GitHub Actions and the homelab publishing at the same time.
- Any live Pokémon TCG API call during development or testing without Guillaume's say-so.
- Secrets in Git.

## Constraints

- Development and testing use **mocks / recorded samples only**; the app has a **dry-run mode**
  (render, no upload, zero TCG API calls). Nothing goes live until Guillaume says the full flow
  is complete. The GitHub production schedule stays untouched until then.
- Everything is built in the `TCG_Pokemon_Homelab` worktree.
- Deployment: Docker Compose; existing Caddy/Tailscale setup for private phone access,
  suggested host `tcg.uniroo.dev` (see `GuillaumeLeBerreBIT/homelab` `docs/adding-an-app.md`).
  Data under `/srv/pokemon-tcg/` (videos, Postgres volume). Secrets in an env file outside Git.
- Provider is a RapidAPI plan; auth headers `x-rapidapi-key` / `x-rapidapi-host`.
- Schedule is in Europe/Brussels time. Current production slots (UTC cron 10, 13, 16, 19, 21)
  are kept as the initial slots and made editable.

## Approaches considered

- **A. Single container/process** (FastAPI + in-process scheduler + worker thread). Smallest,
  but a long render shares a process with the dashboard; a restart mid-render risks the run.
- **B. One image, two services plus Postgres (chosen).** `web` (FastAPI dashboard) and `worker`
  (scheduler + single run executor) sharing Postgres; the runs table is the job queue
  (`SELECT … FOR UPDATE SKIP LOCKED`). Dashboard can be restarted without touching a render.
- **C. Keep the CLI + cron, add a thin read-only dashboard.** Least change, but cannot do
  budget gating, manual runs, waiting states, or upload-only retries; would be discarded for
  card videos.

Guillaume chose **B**, with **Postgres** (not SQLite) and **FastAPI** (not Django).

## Design

### Services
- `web`: FastAPI, server-rendered (Jinja) with HTMX for interactions. No JS build step.
  shadcn-style dark UI (see mockup below). Mobile friendly.
- `worker`: scheduler (Brussels time) plus a single sequential executor that claims queued runs.
- `postgres`: data volume under `/srv/pokemon-tcg/`.
- Videos/previews stored on disk under `/srv/pokemon-tcg/videos/`.

### Modules (refactor of existing code)
- `catalog`: monthly sync of all expansions (paginated, ~10 requests for ~188 sets), stored by
  expansion ID with name, logo, release date, series, card total. If a sync fails, keep the last
  complete catalog. Manual "Sync catalog" button is a proposal. Eligibility computed with a
  reason: future release, missing logo, already published this cycle. Do not rely on
  `cards_total` alone (some released sets report 0).
- `selector`: rolling cycle. Shuffle all eligible sets across the whole catalog; when the
  pool is exhausted a new cycle starts, with older/least-recently-published sets weighted
  first. Controls: **move to top, skip, publish now**. A manual repeat is "publish now" on a
  used set and does not count toward coverage unless chosen.
- `pipeline` stages per run: pick → fetch cards (existing per-set card request) → render
  (existing) → upload (existing) → confirm. Each stage records status, timing and log lines.
- `tcg_client`: the **only** place that calls the TCG API (see Budget).
- `youtube`: upload (existing behavior), uncertain-upload reconciliation, and daily stats
  refresh (views, likes) per video.
- Generic job model: `job(kind='set', subject_id, …)` so other kinds can be added later.

### Data (Postgres, outline)
`expansions`, `cycles`, `queue_entries`, `runs`, `run_stages` (with log lines), `api_calls`
(time, endpoint, status, run id, remaining-quota header if present), `videos` (YouTube ID,
URL, published time, confirmed flag, counts toward coverage), `video_stats`, `settings`
(schedule slots, budget limits).

### Budget gate (TCG API)
- Plan: 100 calls/day, 30/min; overage is billed. App limits: **90/day** (manual runs
  included, no override; the 10-call margin covers Postman testing and the GitHub schedule
  during cutover) and a throttle of **≤20/min**, both enforced *before* sending.
- Reserve before sending; a failed or timed-out call still counts; retries use the same gate.
  Never rely on a 429, since overage is charged rather than rejected.
- A stage needing the API when the budget is exhausted puts the run in **Waiting for budget**
  (not Failed), with a reset time. Stages that need no API call (render from fetched data,
  upload retries) continue. Missed schedule slots are skipped, not queued and burst.
- Warn at 70/day. The gate counts calls in a **rolling 24 hours** (builder's call, safe
  regardless of when RapidAPI actually resets the day); "Waiting for budget" shows when the
  oldest counted call leaves the window. The true reset time is shown as informational once
  confirmed from response headers or a Postman sample (open item).
- Dashboard separates calls made by the app from overall account usage (provider header, if
  available). Image downloads from the image host are logged separately and not counted
  against the quota unless confirmed otherwise.
- Expected usage after redesign: ~10 calls/month for sync plus 1 per run, about 5/day.

### Upload safety and retention
- Write an `uploading` marker before upload. On crash/timeout, mark `uncertain` and
  reconcile (list recent channel uploads, cheap in YouTube quota) before any retry.
- Coverage counts only after a confirmed YouTube upload, including successful manual publishes.
- Keep the rendered MP4 until upload is confirmed plus 7 days (then delete, keeping a small
  preview) so upload-only retries work.
- YouTube quota tracking is separate from TCG quota.

### Dashboard
Pages: **Home**, **Queue/Catalog**, **Runs** (with run detail and logs), **Videos/Coverage**,
**Budget**. Home shows a Needs-attention panel (failures, uncertain uploads, budget blocks),
last upload, next run, coverage and days-of-queue-left, latest run pipeline, budget gauge,
upcoming sets, coverage heatmap by day, recent videos with views/likes. Dark theme, yellow
accent, Inter + JetBrains Mono; collapses to a single column on mobile. Dry-run mode is shown
in the UI. Approved mockup: `.superpowers/brainstorm/…/content/dashboard-v2-dark.html`
(session scratch; the builder reproduces the layout described here).

### History import
Import monthly set totals from `db/state.json` git history (resets on the 1st; Aug 177, Sep 143
sets) with a name → ID mapping, so the coverage chart starts with real data. Names such as
"Play! Pokémon Prize Pack Series Nine" need careful mapping.

### Cutover (nothing happens until Guillaume says the flow is complete)
1. Build and test with mocks; no live TCG calls.
2. Dry-run renders on recorded samples.
3. Disable the GitHub cron and the state-commit step so both schedulers cannot publish.
4. Run one real upload on the homelab and verify it.
5. Enable the schedule. Keep the old workflow disabled in the repo for rollback.

### Notifications
Dashboard only (Needs-attention panel). A push channel is a later addition.

## Decided by Guillaume
Scope limited to the video pipeline and YouTube connection; Approach B; Postgres; FastAPI;
rolling cycle; queue controls option A; dashboard-only notifications; hard budget stop at the
app level; build in the worktree; dry-runs first; no live TCG API calls without asking;
YouTube metrics, MP4 retention and history import defaults as above (accepted without objection).

## Calls made after the independent review (Claude's calls, marked for checking)

- **Margin meaning:** the 10-call margin is for Postman/manual testing and anything the app
  cannot see. GitHub is switched off *before* the first real homelab run, so it is not a
  margin consumer after cutover (cutover step 3 stands).
- **First cycle / import is gating:** the current month's cycle is seeded from the imported
  `used_expansions` (names mapped to IDs). Names that cannot be mapped are listed on the
  dashboard for manual resolution and the first live run is blocked until none are left, so a
  mapping miss cannot republish a set.
- **Pick reserves the set:** a picked set is held by its run. If the run fails before upload
  or is waiting for budget, the set stays held; a failed run retries automatically on the
  next slot at most twice, then returns to the queue head and shows in Needs attention. Retries
  spend the same budget. Only a confirmed upload counts toward coverage.
- **YouTube scopes:** verified in `app/UploadContent.py`: the existing credentials already
  carry `youtube.upload` and `youtube.readonly`, so reconciliation and stats need no re-auth.
  YouTube quota shown against the default 10,000 units/day, tracked separately from TCG.
- **Google Drive:** `VideoCreation.py` reads a Drive folder with `DRIVE_*` secrets and
  `GOOGLE_DRIVE_ID` (it appears to be the music source; to be confirmed during build). Kept
  as-is, with its own failure class and stage log; assets are cached locally so dry-run and
  retries do not depend on Drive being reachable.
- **Fixtures:** dry-run uses a recorded catalog and card set plus images; no catalog sync or
  TCG call in dry-run.

## Findings from the real API samples (tests/fixtures/tcg_api/)
- The catalog is newest-release-first; 188 sets over 10 pages of 20.
- Eligibility must not rely on `cards_total` (released sets such as Delta Reign report 0).
  Use release date (not in the future), logo present, and prices as signals; show the reason.
- The history import maps names to IDs through ID/slug (a set and its series can share a name).
- Response headers are not available to Guillaume (Postman capture not possible), so the app
  must not depend on provider quota or reset headers. Usage is counted by the app only (rolling
  24h gate, which needs no reset time); the dashboard shows account-wide usage as "not available
  from the API, see the RapidAPI dashboard". If a live run later returns `x-ratelimit-*` headers,
  they are logged and shown as extra information only, never as the gate.

## Left to the builder
Schema details, migrations tool, scheduler library, HTMX interaction details, exact
weighting formula for the shuffle, log retention, test structure, container healthchecks.

## Access control
The Tailscale network is the only protection (Guillaume's decision; he is the sole user). No
in-app login for now. Revisit if anyone else joins the tailnet.

## Open items (not blocking the design)
- Expansion listing: **decided** (Guillaume): stored in Postgres and refreshed monthly.
- Cards: not decided. Claude's lean: card prices change, so every new video fetches fresh data,
  but each run keeps its own raw card response (JSONB, linked to the run and `api_calls` row)
  so retries, re-renders and debugging cost no API calls; pruned after about 30 days.
  Not a cross-run cache.
- Real response samples (episodes list, cards per set, with headers) will be pasted by
  Guillaume later and saved under a fixtures folder; until then fixtures come from
  `tests/test_api_data.py`.
- Confirm the RapidAPI daily reset time and whether remaining-quota headers are returned.
- Confirm the actual eligible-set count (state file does not record it).
- Confirm the Postgres backup approach on the homelab.
