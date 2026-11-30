-- A completed draft retains every edition for the same review period.
alter table drafts add column media_delete_after date;
alter table draft_versions alter column video_path drop not null;

update drafts d set media_delete_after = y.delete_after
from draft_versions v join videos y on y.version_id = v.id
where d.id = v.draft_id and y.state = 'confirmed';
update drafts set media_delete_after = (now() at time zone 'Europe/Brussels')::date + 7
where state in ('published', 'rehearsed') and media_delete_after is null;
