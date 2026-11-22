# Homelab runbook: Pokemon TCG Shorts

Scope: the Docker Compose stack in this repo (`web`, `worker`, `postgres`). The GitHub
Actions workflow stays in place until the cutover below.

## 1. Host setup

- Follow `GuillaumeLeBerreBIT/homelab` `docs/adding-an-app.md` for the host
  (`tcg.uniroo.dev`) and Tailscale.
- Access is through Tailscale only. The web container binds to `127.0.0.1:8080`; expose it
  with `tailscale serve` and nothing else. Postgres publishes no port.
- Create the data folders: `/srv/pokemon-tcg/{postgres,videos,images,assets}`.

## 2. Configuration

- Copy `.env.example` to the path in `HOMELAB_ENV_FILE` (default `/srv/pokemon-tcg/homelab.env`),
  which is outside the repo. Fill in the values there. Never commit that file.
- Keep `HOMELAB_DRY_RUN=1` until section 6.
- Use a separate database for dry runs (`HOMELAB_DB=tcg_dryrun`) so dry-run rows never mix
  with live data. Switch the name when you go live.

## 3. First start

```sh
docker compose up -d postgres
docker compose up -d worker web      # the worker applies migrations at startup
docker compose ps                    # web and worker should be healthy
curl -s http://127.0.0.1:8080/healthz
```

Dry-run seeding from recorded fixtures (no network, no TCG calls):

```sh
docker compose run --rm worker python -m homelab.worker --seed-recorded
```

## 4. History import (one-off)

Dry run first. It only prints the monthly totals from the old repo's git history:

```sh
python scripts/import_history.py /path/to/TCG_Pokemon_Data_Scraper
```

Then apply it. It needs the catalog synced first, so names can map. Unmapped names block live
runs until resolved on the Budget page (the Needs-attention panel lists them):

```sh
python scripts/import_history.py /path/to/TCG_Pokemon_Data_Scraper --apply
```

## 5. Backups (open item)

Proposal, not yet set up: a nightly `pg_dump` from the postgres container to
`/srv/pokemon-tcg/backups`, keeping 14 days. Guillaume to confirm before live use.

## 6. Cutover

**Do not run these steps until Guillaume says go.** The steps come from the design spec:

1. Dry-run renders on recorded samples (`HOMELAB_DRY_RUN=1`).
2. Disable the GitHub cron and the state-commit step, so both schedulers cannot publish.
3. Run one real upload on the homelab and verify it (`HOMELAB_DRY_RUN=0`, manual publish of
   one set from the Queue page).
4. Enable the schedule.
5. Keep the old workflow disabled in the repo for rollback.

## 7. Safety rules to keep

- The TCG budget is 90 calls per rolling 24 hours, throttled at 20 per minute. The worker
  enforces it. Failed calls count.
- A run whose upload is `uncertain` is never re-uploaded. Use **Reconcile upload** first.
- Live runs are refused while history names are unresolved.
- Logs and run errors mask registered secrets (`homelab/redact.py`).
