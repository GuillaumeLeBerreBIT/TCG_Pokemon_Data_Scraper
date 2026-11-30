"""Needs-attention items for the dashboard, most severe first."""
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional

from homelab import history_import

DAILY_LIMIT = 90
WARN_AT = 70
ORDER = {'uncertain': 0, 'failed': 1, 'waiting': 2, 'import': 3, 'budget': 4}


@dataclass(frozen=True)
class AttentionItem:
    kind: str
    title: str
    detail: str
    link: Optional[str] = None


def attention_items(conn, clock, daily_limit: int = DAILY_LIMIT, warn_at: int = WARN_AT) -> list:
    items = []
    with conn.transaction():
        for row in conn.execute(
                "select id, context from runs where status = 'uncertain' order by id desc").fetchall():
            name = (row['context'] or {}).get('full_name') or f"run {row['id']}"
            items.append(AttentionItem('uncertain', f'Upload unclear: {name}',
                                       'Reconcile before any retry; nothing re-uploads automatically.',
                                       f"/runs/{row['id']}"))

        latest_success = conn.execute(
            "select coalesce(max(id), 0) as id from runs "
            "where kind = 'set' and status = 'succeeded'").fetchone()['id']
        for row in conn.execute(
                "select id, context, error from runs where status = 'failed' and kind = 'set' "
                "and id > %s order by id desc", (latest_success,)).fetchall():
            name = (row['context'] or {}).get('expansion_name') or f"run {row['id']}"
            items.append(AttentionItem('failed', f'Run failed: {name}', row['error'] or 'failed',
                                       f"/runs/{row['id']}"))

        for row in conn.execute(
                "select id, waiting_until from runs where status = 'waiting_budget' order by id"
        ).fetchall():
            when = row['waiting_until']
            detail = f'resumes at {when:%H:%M} UTC' if when else 'waiting for TCG budget'
            items.append(AttentionItem('waiting', 'Waiting for TCG budget', detail,
                                       f"/runs/{row['id']}"))

        unresolved = history_import.live_run_blockers(conn)
        if unresolved:
            items.append(AttentionItem('import', f'{len(unresolved)} history name(s) unmapped',
                                       'Live runs are blocked until these are resolved.', '/history'))

        used = conn.execute(
            "select count(*) as n from api_calls where provider = 'tcg' and ts > %s",
            (clock.now() - timedelta(hours=24),)).fetchone()['n']
    if used >= warn_at:
        items.append(AttentionItem('budget', f'TCG budget at {used}/{daily_limit}',
                                   'Close to the rolling 24h cap.', '/budget'))
    return sorted(items, key=lambda item: ORDER[item.kind])
