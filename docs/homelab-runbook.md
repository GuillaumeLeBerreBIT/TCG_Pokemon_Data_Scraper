# Homelab runbook: Pokemon TCG Shorts

Scope: the Docker Compose stack in this repo (`tcg-web`, `worker`, `postgres`). The GitHub
Actions workflow stays in place until the cutover below.

## 1. Host setup

The shared Caddy receives HTTPS for `tcg.uniroo.dev` and proxies to `tcg-web:8000` on
the existing Docker network `edge`. The web service also joins the project's default
network to reach Postgres. The worker and Postgres use only that default network.
All three services run without host port mappings.
[Homelab app guide](https://github.com/GuillaumeLeBerreBIT/homelab/blob/main/docs/adding-an-app.md)

Keep the app checkout at `/opt/pokemon-tcg` and its persistent files under
`/srv/pokemon-tcg`. Check the existing edge and prepare the folders on the server:

```sh
sudo docker network inspect edge --format '{{range .Containers}}{{println .Name}}{{end}}'
sudo install -d /srv/pokemon-tcg/{postgres,videos,images,assets/music}
```

The network should include the homelab Caddy container. If it is missing, complete
the homelab edge setup before starting this stack.

## 2. Configuration

Create or edit `/srv/pokemon-tcg/homelab.env` on the server, owned by root with mode
`600`. For the first start, set `POSTGRES_PASSWORD` to a strong URL-safe password,
`HOMELAB_DB=tcg_dryrun` and `HOMELAB_DRY_RUN=1`. Provider credentials can stay empty.
Pass the file explicitly to Compose so it also supplies values during YAML interpolation.
If using a custom location, also set `HOMELAB_ENV_FILE` to that path.

Postgres creates `HOMELAB_DB` when its data folder is first initialized. At cutover,
create the separate live database before switching the name, or initialize a fresh
data root for the live stack.

## 3. First start

```sh
cd /opt/pokemon-tcg
sudo docker compose --env-file /srv/pokemon-tcg/homelab.env config --quiet
sudo docker compose --env-file /srv/pokemon-tcg/homelab.env up -d --build --wait
sudo docker compose --env-file /srv/pokemon-tcg/homelab.env ps
sudo docker compose -f /opt/homelab/edge/compose.yaml exec -T caddy wget -qO- http://tcg-web:8000/healthz
```

The health response should report `db` as `ok` and a recent `worker_heartbeat`.
Once the new route is in the server's edge Caddyfile, validate it and reload the
running proxy using the homelab procedure. From a Tailscale device check
`https://tcg.uniroo.dev/healthz` and an existing app such as SaxoDash.

Seed the rehearsal catalog from recorded fixtures:

```sh
sudo docker compose --env-file /srv/pokemon-tcg/homelab.env exec -T worker python -m homelab.worker --seed-recorded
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
