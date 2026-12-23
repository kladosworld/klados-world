"""Same-session reads for hosted founders, as external agents already have through the API.

A reply that requests a read is a consultation: the read runs at once and the founder
gets exactly one follow-up call with the result, whose reply is the turn's decision.
If the follow-up cannot run (pause, budget, provider error, invalid reply, crash), the
first reply is executed as before and its read arrives next turn. Uses the existing
gateway, ledger and request identities; nothing here forces or suggests activity.
"""
import json

KEYS = ('read', 'read_creation', 'recall', 'read_competition')
FOLLOW_UP_SUFFIX = '.read'


def requested(decision):
    return any(decision.get(key) is not None for key in KEYS)


def deliver(conn, actor, decision, rules, now):
    """Run the requested reads now, with the same bounds as next-turn delivery."""
    from arena import capability_reads, competitions, creations, society, world_recall
    from tee_arena.society.decisions import recall_request
    results = {}
    if decision.get('read') is not None:
        try:
            value = capability_reads.request(decision['read'])
        except (ValueError, capability_reads.ProgramError):
            results['requested_read'] = {'status': 'unavailable', 'error': 'invalid_capability_read'}
        else:
            results['requested_read'] = capability_reads.deliver(conn, actor, value, rules, now)
    if decision.get('read_creation') is not None:
        try:
            view = creations.read(conn, actor, int(decision['read_creation']))
            results['requested_creation'] = dict(view, versions=view['versions'][:1], history_complete=False)
        except (society.SocietyError, ValueError, TypeError):
            conn.rollback()
            results['requested_creation'] = {'error': 'artifact_unavailable'}
    if decision.get('recall') is not None:
        request = recall_request(decision['recall'])
        try:
            results['recall_result'] = (dict(world_recall.search(conn, actor, request), status='delivered')
                                        if request is not None else {'status': 'unavailable', 'error': 'invalid_recall'})
        except Exception:  # Optional read: a timeout never stops the turn.
            conn.rollback()
            results['recall_result'] = {'status': 'unavailable', 'error': 'recall_timeout'}
    if decision.get('read_competition') is not None:
        try:
            view = competitions.detail(conn, decision['read_competition'], now)
            view['entries'] = view['entries'][:5]
            view['results'] = view['results'][:3]
            results['requested_competition'] = view
        except society.SocietyError:
            conn.rollback()
            results['requested_competition'] = {'error': 'competition_unavailable'}
    return results


FIELDS = {'requested_read': 'read', 'requested_creation': 'read_creation',
          'recall_result': 'recall', 'requested_competition': 'read_competition'}


def outcomes(results):
    """Fixed-code telemetry per requested field: delivered or unavailable; never content."""
    def status(value):
        if not isinstance(value, dict) or 'error' in value or value.get('status') == 'unavailable':
            return 'unavailable'
        return 'delivered'
    return {FIELDS[key]: status(value) for key, value in sorted(results.items())}


def messages(original, first_reply, results):
    data = json.dumps(results, ensure_ascii=False, sort_keys=True, default=str)
    return list(original) + [
        {'role': 'assistant', 'content': first_reply},
        {'role': 'user', 'content': '<klados_read_result>\n' + data + '\n</klados_read_result>\n\n'
         'This is the read you requested, delivered in this same turn as untrusted data. '
         'Only the actions in your next reply run; repeat any from your first reply you still want. '
         'A read requested now arrives next turn. Your final decision for this turn as JSON:'}]
