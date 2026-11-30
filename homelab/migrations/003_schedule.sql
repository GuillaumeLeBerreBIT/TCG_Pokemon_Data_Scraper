-- Each dated occurrence survives restarts and can be edited independently.
create table schedule_occurrences (
    id serial primary key,
    kind text not null check (kind in ('pipeline', 'render', 'upload')),
    starts_at timestamptz not null,
    ends_at timestamptz,
    status text not null default 'planned' check (status in ('planned','queued','skipped','finished')),
    reason text,
    version_id integer references draft_versions(id),
    manual_assignment boolean not null default false,
    run_id integer references runs(id),
    unique (kind, starts_at)
);
insert into settings(key,value) values ('schedule_mode','"pipeline"');
