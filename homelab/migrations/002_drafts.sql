alter table runs drop constraint runs_kind_check;
alter table runs add check (kind in ('set','catalog_sync','reconcile','inspect','render','upload'));
alter table runs drop constraint runs_status_check;
alter table runs add check (status in ('queued','running','waiting_budget','waiting_upload','succeeded','failed','uncertain','skipped'));

create table drafts (
    id serial primary key,
    expansion_id integer not null references expansions,
    queue_entry_id integer references queue_entries,
    dry_run boolean not null,
    state text not null check (state in ('preparing','rendering','ready','waiting','uploading','uncertain','published','rehearsed','abandoned')),
    current_version_id integer,
    pinned boolean not null default false
);
create table draft_versions (
    id serial primary key,
    draft_id integer not null references drafts,
    render_run_id integer not null unique references runs,
    video_path text not null,
    title text not null,
    description text not null,
    approved boolean not null default false,
    discarded boolean not null default false
);
alter table drafts add foreign key (current_version_id) references draft_versions;
alter table videos add column version_id integer unique references draft_versions;
create index drafts_queue_idx on drafts(queue_entry_id);
create index runs_draft_idx on runs ((context->>'draft_id'));
alter table import_unmapped add column cycle_id integer references cycles;
