-- Initial schema for the homelab dashboard. Timestamps are timestamptz.

create table expansions (
    id           integer primary key,
    name         text not null,
    slug         text,
    logo_url     text,
    released_at  date,
    series_name  text,
    cards_total  integer,
    raw          jsonb not null default '{}'::jsonb,
    synced_at    timestamptz not null default now()
);
create index expansions_slug_idx on expansions (slug);

create table catalog_syncs (
    id           serial primary key,
    started_at   timestamptz not null default now(),
    finished_at  timestamptz,
    status       text not null check (status in ('running', 'complete', 'failed')),
    pages        integer not null default 0,
    error        text
);

create table cycles (
    id          serial primary key,
    started_at  timestamptz not null default now(),
    closed_at   timestamptz
);

create table queue_entries (
    id          serial primary key,
    cycle_id    integer not null references cycles (id),
    kind        text not null default 'set',
    subject_id  integer not null,
    position    integer not null,
    state       text not null check (state in ('queued', 'held', 'published', 'skipped')),
    unique (cycle_id, kind, subject_id)
);

create table runs (
    id              serial primary key,
    kind            text not null check (kind in ('set', 'catalog_sync', 'reconcile')),
    subject_id      integer,
    trigger         text not null check (trigger in ('schedule', 'manual')),
    status          text not null check (status in
                        ('queued', 'running', 'waiting_budget', 'succeeded',
                         'failed', 'uncertain', 'skipped')),
    dry_run         boolean not null default true,
    attempt         integer not null default 1,
    parent_run_id   integer references runs (id),
    queue_entry_id integer references queue_entries (id),
    context         jsonb not null default '{}'::jsonb,
    waiting_until   timestamptz,
    error           text,
    created_at      timestamptz not null default now(),
    started_at      timestamptz,
    finished_at     timestamptz
);
create index runs_status_idx on runs (status);

create table run_stages (
    id           serial primary key,
    run_id       integer not null references runs (id),
    name         text not null,
    status       text not null check (status in
                     ('pending', 'running', 'succeeded', 'failed', 'skipped', 'waiting')),
    error_class  text,
    started_at   timestamptz,
    finished_at  timestamptz
);

create table run_logs (
    id       bigserial primary key,
    run_id   integer not null references runs (id),
    stage    text,
    ts       timestamptz not null default now(),
    level    text not null,
    message  text not null
);

create table api_calls (
    id           bigserial primary key,
    ts           timestamptz not null default now(),
    provider     text not null check (provider in ('tcg', 'youtube')),
    endpoint     text not null,
    status_code  integer,
    ok           boolean,
    units        integer not null default 1,
    run_id       integer references runs (id)
);
create index api_calls_provider_ts_idx on api_calls (provider, ts);

create table videos (
    id                        serial primary key,
    run_id                    integer not null references runs (id),
    kind                      text not null default 'set',
    subject_id                integer not null,
    youtube_id                text,
    url                       text,
    state                     text not null check (state in ('uploading', 'uncertain', 'confirmed')),
    counts_toward_coverage    boolean not null default true,
    file_path                 text,
    published_at             timestamptz,
    delete_after              date
);

create table video_stats (
    video_id    integer not null references videos (id),
    fetched_on  date not null,
    views       integer not null default 0,
    likes       integer not null default 0,
    primary key (video_id, fetched_on)
);

create table run_card_payloads (
    run_id      integer primary key references runs (id),
    payload     jsonb not null,
    created_at  timestamptz not null default now()
);

create table settings (
    key    text primary key,
    value  jsonb not null
);

create table import_unmapped (
    name                    text primary key,
    month                   date,
    resolved_expansion_id   integer references expansions (id)
);
