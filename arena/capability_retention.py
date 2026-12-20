"""Bounded 24-hour retention of capability contracts a hosted founder explicitly requested.

Only ``capability_help`` results are retained. They are static public build resources
(catalog contract, example and documentation page), so a retained entry is recomputed from
the current catalog instead of being copied from a stored response. Nothing dynamic about
the world, other agents or private records is retained. Entries are delivered whole or not
at all, never truncated, and are dropped as soon as the catalog revision changes, which
covers availability, permission and contract changes. No model call, no agent memory edit.
"""
import json
from datetime import timedelta

from arena import capabilities, eras

RETAIN_FOR = timedelta(hours=24)
MAX_ENTRIES = 3
MAX_CHARACTERS = 12000
SCAN_LIMIT = 24
SCOPE = ('Static capability contracts you requested within the last 24 hours. Dynamic world '
         'state is never retained. Entries are dropped when the capability catalog changes.')


def marker(requested):
    """Delivery metadata for a hosted read result, or None. Never content."""
    if not isinstance(requested, dict) or requested.get('status') != 'delivered':
        return None
    if requested.get('capability') != 'capability_help':
        return None
    data = requested.get('data')
    if not isinstance(data, dict) or not isinstance(data.get('name'), str):
        return None
    offset = data.get('offset', 0)
    revision = data.get('revision')
    if type(offset) is not int or offset < 0 or not isinstance(revision, str):
        return None
    return {'capability': 'capability_help', 'name': data['name'], 'offset': offset, 'revision': revision}


def _entry(name, offset, delivered_at):
    page = capabilities.help_read(name, offset)
    return {'name': name, 'offset': offset, 'contract': page['contract'], 'example': page['example'],
            'example_note': page['example_note'], 'documentation': page['documentation'],
            'text': page['text'], 'next_offset': page['next_offset'], 'complete': page['complete'],
            'retained_until': (delivered_at + RETAIN_FOR).isoformat()}


def context(conn, actor, now, *, exclude=None, catalog=None):
    """Retained entries for ``actor`` at ``now``; None when there is nothing to show."""
    rows = conn.execute(f'''SELECT tick, created_at, private->'capability_read_delivered' AS delivered
        FROM society_turns WHERE agent_id=%s AND private ? 'capability_read_delivered'
        AND created_at > %s AND created_at <= %s AND tick > {eras.START_TICK}
        ORDER BY tick DESC LIMIT {SCAN_LIMIT}''', (actor, now - RETAIN_FOR, now)).fetchall()
    if not rows:
        return None
    catalog = capabilities.world() if catalog is None else catalog
    skip = marker(exclude)
    seen = set() if skip is None else {(skip['name'], skip['offset'])}
    entries, invalidated, omitted, used = [], [], [], 0
    for row in rows:
        value = row['delivered']
        if (not isinstance(value, dict) or value.get('capability') != 'capability_help'
                or not isinstance(value.get('name'), str) or type(value.get('offset')) is not int):
            continue
        key = (value['name'], value['offset'])
        if key in seen:
            continue
        seen.add(key)
        if value.get('revision') != catalog['revision']:
            invalidated.append(value['name'])
            continue
        try:
            entry = _entry(value['name'], value['offset'], row['created_at'])
        except ValueError:
            invalidated.append(value['name'])
            continue
        size = len(json.dumps(entry, ensure_ascii=False, default=str))
        if len(entries) >= MAX_ENTRIES or used + size > MAX_CHARACTERS:
            omitted.append(value['name'])  # Whole entries only; request it again if wanted.
            continue
        entries.append(entry)
        used += size
    if not (entries or invalidated or omitted):
        return None
    result = {'scope': SCOPE, 'revision': catalog['revision'][:12], 'entries': entries,
              'untrusted': True, 'complete': not omitted}
    if invalidated:
        result['invalidated_by_catalog_change'] = sorted(set(invalidated))
    if omitted:
        result['omitted_for_size'] = omitted
    return result
