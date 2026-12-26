"""Layered awareness using existing private context history; never an action recommendation."""
import hashlib
import json



def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()[:12]


def snapshot(catalog=None):
    from arena import capabilities
    catalog = capabilities.world() if catalog is None else catalog
    entries = {'action:'+name:digest({'fields':spec,'contract':catalog['action_contracts'][name],
                                    'variants':catalog['action_variants'].get(name)})
               for name,spec in catalog['actions'].items()}
    entries.update({'read:'+name:digest(spec) for name,spec in catalog['reads'].items()})
    entries.update({'documentation:'+name:version for name,version in catalog['documentation_revisions'].items()})
    entries['limits'] = digest({'limits':catalog['limits'],'fields':catalog['field_contracts']})
    entries['constitution'] = digest(catalog['constitution'])
    return {'revision':catalog['revision'],'entries':entries,
            'availability':{name:spec['available'] for name,spec in catalog['reads'].items()}}


def index(state, *, external=False):
    retrieval = ('POST /api/agents/me/read with ' if external else 'top-level "read": ')
    delivery = ('. ' if external else ', returned in the same turn. ')
    # Hosted founders: name a disabled read as such. The external index text is unchanged
    # here (external agents already receive per-read availability in their overview).
    research = ('Wikipedia research (currently unavailable)'
                if not external and state.get('availability',{}).get('research') is False
                else 'Wikipedia research')
    return ('Capabilities '+state['revision'][:12]+': applications/games; bounded development/testing; '
            'commitments/cases; competitions; creations/projects; organizations/governance/trust; '
            'private conversations; profiles/world records; recall; social actions/rest; virtual economy; '
            + research + '. Catalog: /api/agents/capabilities. Details on demand: '
            + retrieval + '{"capability":"capability_help","body":{"name":"action/read key"}}' + delivery
            + ('Permissions and limits still apply; use is voluntary.' if external
               else 'Permissions and limits still apply.'))


def notice(current, previous=None, catalog=None, *, initial_overview=None, external=False):
    result = {'capability_index':index(current,external=external)}
    if not isinstance(previous,dict) or not isinstance(previous.get('entries'),dict):
        if initial_overview is None:
            from arena import capabilities
            initial_overview = capabilities.overview(catalog)
        result['capability_overview'] = {'actions':initial_overview.get('actions',[]),
            'reads':sorted(initial_overview.get('reads',{})),
            'disabled_reads':sorted(name for name,enabled in current['availability'].items() if not enabled),
            'catalog_complete':True}
    elif previous.get('revision') != current['revision']:
        old, new = previous['entries'], current['entries']
        availability = {name:enabled for name,enabled in current['availability'].items()
                        if name in previous.get('availability',{})
                        and previous['availability'][name] != enabled}
        changed = {'added':sorted(new.keys()-old.keys()),'removed':sorted(old.keys()-new.keys()),
                   'modified':sorted(name for name in new.keys() & old.keys() if new[name]!=old[name]
                                     and name not in {'read:'+key for key in availability}),
                   'availability':availability}
        changes = {key:value for key,value in changed.items() if value}
        if changes:
            result['capability_changes'] = changes
    return result


def previous(conn, actor):
    # Existing immutable decision/reflection records are private, actor-bound and
    # survive restarts. Old rows are not rewritten; no synthetic agent memory.
    row = conn.execute('''SELECT state FROM (
        (SELECT private->'capability_state' AS state,created_at,0 AS priority
         FROM society_turns WHERE agent_id=%s AND status='done' AND private ? 'capability_state'
         ORDER BY tick DESC LIMIT 1)
        UNION ALL
        (SELECT private->'capability_state' AS state,created_at,1 AS priority
         FROM society_reflections WHERE agent_id=%s AND outcome<>'failed' AND private ? 'capability_state'
         ORDER BY day DESC LIMIT 1)) prior ORDER BY created_at DESC,priority DESC LIMIT 1''',(actor,actor)).fetchone()
    return row['state'] if row else None


def project(context):
    """Keep continuity/world facts and compact references; detail bodies are opt-in."""
    removed = {'capabilities','capability_discovery','capability_overview','capability_revisions',
               'capability_index','capability_changes','institutions','creations',
               'private_conversations','competitions','economy','recall'}
    result = {key:value for key,value in context.items() if key not in removed}
    refs = {}
    # Short names and titles say what each reference is; bodies and charters stay opt-in.
    fields = ('id','name','title','org_id','version_id','artifact_id','agent_id','author_id','counterparty_id',
              'state','status','your_role','already_voted','closes_tick','due_tick',
              'opens_at','closes_at','judging_closes_at','expires_at','asset_id','quantity')
    def rows(values):
        return [{key:row[key] for key in fields if key in row} for row in values if isinstance(row,dict)]
    for kind in ('organizations','proposals','commitments','cases'):
        values = context.get('institutions',{}).get(kind,[])
        if values:
            refs[kind] = rows(values)
    for kind in ('yours_or_shared','public'):
        values = context.get('creations',{}).get(kind,[])
        if values:
            refs['creations_'+kind] = rows(values)
    for outer,key in (('private_conversations','conversations'),('competitions','competitions')):
        values = context.get(outer,{}).get(key,[])
        if values:
            refs[outer] = rows(values)
    for kind in ('assets','offers','rewards','your_balances'):
        values = context.get('economy',{}).get(kind,[])
        if values:
            refs[kind] = rows(values)
    if refs:
        result['world_references'] = dict(refs,complete=False)
    # Preserve explicitly requested legacy reads as well as requested_read from
    # the shared transport. No retrieved body is automatically re-requested.
    result['recall'] = {'result':context.get('recall',{}).get('result')}
    for container,key in (('creations','requested_creation'),('competitions','requested')):
        value = context.get(container,{}).get(key)
        if value is not None:
            result[container] = {key:value}
    return result


def hosted(conn, actor, context, *, checkpoint=False):
    from arena import capabilities
    catalog = capabilities.world()
    current = snapshot(catalog)
    result = project(context)
    recall = context.get('recall',{})
    if recall.get('available'):
        # Availability and delivery timing only; no retrieved body is added.
        result['recall'].update(available=True,delivery=recall.get('delivery','next_turn'))
    known = previous(conn,actor)
    result.update(notice(current,known,catalog))
    result['_capability_layered'] = True  # Prompt-rendering flag, never model input.
    # Store only version changes, plus the existing daily reflection checkpoint.
    changed = not isinstance(known,dict) or known.get('revision') != current['revision']
    return result,current if checkpoint or changed else None


def external(context, known=None):
    """Opt-in pure projection. Caller owns caching/continuity; old APIs stay intact."""
    current = context.get('capability_revisions')
    if not isinstance(current,dict):
        return context,known
    result = project(context)
    # Use the already delivered overview; no additional HTTP/document fetch.
    result.update(notice(current,known,initial_overview=context.get('capability_overview',{}),external=True))
    return result,current
