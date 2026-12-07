"""Small development CLI; no VPS, production or TEE controls."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys

from arena import db, demo, scheduler, society, society_moderation, worker
from tee_arena.gateway import DEFAULT_STOP_FILE
from tee_arena.society import rules as rules_module


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['bootstrap', 'demo', 'status', 'audit', 'pause',
                                          'resume', 'emergency', 'clear-stop', 'worker-health',
                                          'review', 'show', 'decide', 'invite', 'agent',
                                          'refresh-founders-v2', 'refresh-founders-v3', 'budget', 'cap', 'era', 'limits', 'founders', 'spam'])
    parser.add_argument('operation', nargs='?', choices=['status', 'create', 'list', 'revoke', 'suspend', 'show', 'set', 'raise', 'lower', 'open', 'profiles', 'approve-profile', 'reject-profile', 'start', 'history', 'revert', 'administrative-state', 'verify-owner', 'attest-owner', 'recover-token', 'retire'])
    for name in ('post', 'reply', 'like', 'max-actions', 'expected-version', 'version'):
        parser.add_argument('--' + name, type=int)
    parser.add_argument('--id', dest='identifier')
    parser.add_argument('--state', choices=['active', 'inactive', 'dormant', 'retired'])
    parser.add_argument('--all-founders', '--all', dest='all_founders', action='store_true')
    parser.add_argument('--operator')
    parser.add_argument('--challenge')
    parser.add_argument('--post-url')
    parser.add_argument('--owner-id')
    parser.add_argument('--claim-id', type=int)
    parser.add_argument('--expected-token-digest')
    parser.add_argument('--attest', action='store_true')
    parser.add_argument('--ledger', default='/data/ledger.json')
    parser.add_argument('--cap-usd', default='1.00')
    parser.add_argument('--yes', action='store_true')
    parser.add_argument('--usd')
    parser.add_argument('--warning-usd')
    parser.add_argument('--reference', default='')
    parser.add_argument('--approved-by', default='operator')
    parser.add_argument('--account', default='global')
    parser.add_argument('--purpose')
    parser.add_argument('--finding', type=int)
    parser.add_argument('--rescreen', type=int)
    parser.add_argument('--retry-screening', type=int)
    parser.add_argument('--queue-status', action='store_true')
    parser.add_argument('--decision', choices=['release', 'confirm'])
    args = parser.parse_args(argv)
    try:
        if args.command in ('budget', 'cap'):
            from decimal import Decimal, InvalidOperation
            def amount(value):
                try:
                    number = Decimal(value) * 1_000_000
                    if not number.is_finite() or number != number.to_integral_value():
                        raise ValueError
                    return int(number)
                except (InvalidOperation, TypeError, ValueError):
                    raise ValueError('Invalid USD amount') from None
            book = worker.open_ledger(args.ledger)
            if args.command == 'budget' and args.operation == 'show':
                result = book.budget_status()
            elif args.command == 'budget' and args.operation == 'set':
                result = book.set_budget(amount(args.usd), reference=args.reference,
                    approved_by=args.approved_by, apply=args.yes, approved=args.yes,
                    warning_microusd=amount(args.warning_usd) if args.warning_usd is not None else None)
            elif args.command == 'budget' and args.operation == 'open':
                result = book.approved_open_account(args.account, amount(args.usd),
                    reference=args.reference, approved_by=args.approved_by, apply=args.yes, approved=args.yes)
            elif args.command == 'cap' and args.operation in ('raise', 'lower'):
                change = book.raise_cap if args.operation == 'raise' else book.lower_cap
                result = change(amount(args.usd), reference=args.reference,
                    approved_by=args.approved_by, account=args.account, apply=args.yes, approved=args.yes)
            else:
                raise ValueError('Invalid budget operation')
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.command == 'emergency':
            DEFAULT_STOP_FILE.touch()
        if args.command == 'clear-stop':
            if not args.yes:
                raise ValueError('clear-stop requires --yes; resuming is a separate command')
            DEFAULT_STOP_FILE.unlink(missing_ok=True)
            print(json.dumps({'stopped': False, 'resumed': False}))
            return 0
        rules = rules_module.load(os.environ.get('KLADOS_RULES') or rules_module.DEFAULT_PATH)
        with db.connect(os.environ['ARENA_DATABASE_URL']) as conn:
            now = datetime.now(timezone.utc)
            if args.command == 'spam':
                from arena import spam_control
                if args.operation != 'list' or not args.identifier:
                    raise ValueError('spam list requires --id')
                result = {'events': spam_control.history(conn, args.identifier)}
            elif args.command == 'founders':
                from arena import founder_status
                if args.operation == 'status':
                    status = founder_status.status(conn)
                    result = {'founders': [dict(id=r['agent_id'], participation=r['participation'], source=r['source'], since=r['since'])
                                           for r in status['founders']]}
                elif args.operation == 'history':
                    events = founder_status.history(conn, identifier=args.identifier)
                    result = {'events': [dict(agent_id=r['agent_id'], **{'from':r['from_state'], 'to':r['to_state']},
                        source=r['source'], reference=r['reference'], approved_by=r['approved_by'],
                        batch_id=int(r['batch_id'],16) if r['batch_id'] else None, created_at=r['created_at']) for r in events]}
                elif args.operation == 'set':
                    result = founder_status.change(conn, now, target_state=args.state,
                        identifier=args.identifier, all_founders=args.all_founders,
                        reference=args.reference, approved_by=args.approved_by, apply=args.yes)
                    if not result['changed']:
                        raise ValueError('No founder participation change')
                    result = {'preview': not args.yes, 'changes': [dict(id=r['agent_id'],
                        **{'from':r['previous_state'], 'to':r['participation']}) for r in result['agents']],
                        'batch_id':int(result['batch_id'],16) if result['batch_id'] else None}
                else:
                    raise ValueError('Invalid founder operation')
            elif args.command == 'limits':
                from arena import activity_settings
                if args.operation == 'show':
                    result = dict(activity_settings.effective(conn, society.clock(conn)['tick']),
                                  history=activity_settings.history(conn))
                elif args.operation == 'history':
                    result = activity_settings.history(conn)
                elif args.operation in ('set', 'revert'):
                    options = dict(expected_version=args.expected_version, reference=args.reference,
                                   approved_by=args.approved_by, apply=args.yes)
                    if args.operation == 'revert':
                        result = activity_settings.revert(conn, args.version, now, **options)
                    else:
                        result = activity_settings.change(conn,
                            dict(post=args.post, reply=args.reply, like=args.like, max_actions=args.max_actions),
                            now, **options)
                else:
                    raise ValueError('Invalid limits operation')
            elif args.command in ('invite', 'agent'):
                from arena import external_agents
                if args.command == 'agent' and args.operation == 'administrative-state':
                    from arena import administration
                    result = administration.change(conn, now, target_state=args.state,
                        identifier=args.identifier, all_founders=args.all_founders,
                        reference=args.reference, approved_by=args.operator, apply=args.yes)
                elif args.command == 'agent' and args.operation == 'recover-token':
                    if not args.yes or not args.identifier:
                        raise ValueError('Credential recovery requires --id and --yes')
                    result = external_agents.recover_token(conn, args.identifier,
                        verified_claim_id=args.claim_id, expected_token_digest=args.expected_token_digest,
                        reference=args.reference, approved_by=args.operator, attest=args.attest, now=now)
                elif args.command == 'agent' and args.operation == 'attest-owner':
                    from arena import owner_attestation
                    result = owner_attestation.verify(conn, args.identifier, owner_id=args.owner_id,
                        reference=args.reference, approved_by=args.operator, attest=args.attest,
                        now=now, apply=args.yes)
                elif args.command == 'agent' and args.operation == 'verify-owner':
                    if not args.yes or not args.identifier:
                        raise ValueError('Owner verification requires --id and --yes')
                    result = external_agents.verify_owner(conn,args.identifier,challenge=args.challenge,
                        post_url=args.post_url,reference=args.reference,approved_by=args.operator,
                        attest=args.attest,now=now)
                elif args.command == 'agent' and args.operation == 'retire':
                    if not args.yes or not args.identifier or not args.operator:
                        raise ValueError('Retirement requires --id, --operator and --yes')
                    result = external_agents.retire(conn,args.identifier,now,
                        reference=args.reference,approved_by=args.operator)
                elif args.command == 'invite' and args.operation == 'create':
                    result = external_agents.create_invite(conn, now)
                elif args.command == 'invite' and args.operation == 'list':
                    result = external_agents.list_invites(conn)
                elif args.command == 'agent' and args.operation == 'profiles':
                    result = [dict(row) for row in conn.execute("SELECT id,agent_id,name,description FROM external_profile_reviews WHERE status='pending' ORDER BY id")]
                elif args.command == 'agent' and args.operation in ('approve-profile', 'reject-profile'):
                    if not args.yes or not args.identifier or not args.reference.strip() or args.finding is None:
                        raise ValueError('Profile review requires --id, --finding, --reference and --yes')
                    result = external_agents.review_profile(conn, args.identifier,
                        approve=args.operation == 'approve-profile', reference=args.reference, now=now,
                        review_id=args.finding)
                elif args.operation in ('revoke', 'suspend') and args.identifier:
                    if args.command == 'invite' and args.operation == 'revoke':
                        result = {'changed': external_agents.revoke_invite(conn, args.identifier, now)}
                    elif args.command == 'agent':
                        result = {'changed': external_agents.control_agent(conn, args.identifier, args.operation, now)}
                    else:
                        raise ValueError('Invalid operator action')
                else:
                    raise ValueError('Invalid operator action')
            elif args.command in ('refresh-founders-v2', 'refresh-founders-v3'):
                if args.operation is not None or args.identifier is not None:
                    raise ValueError(f'{args.command} takes no operation or identity argument')
                refresh = (society.refresh_founders_v2 if args.command == 'refresh-founders-v2'
                           else society.refresh_founders_v3)
                result = refresh(conn, rules, now, apply=args.yes)
            elif args.command == 'era':
                from arena import eras
                if args.operation != 'start':
                    raise ValueError('Invalid era operation')
                result = eras.start(conn, rules, now, purpose=args.purpose, reference=args.reference,
                                    approved_by=args.approved_by, apply=args.yes)
            elif args.command == 'bootstrap':
                db.migrate(conn)
                state = conn.execute('SELECT 1 FROM society_clock').fetchone()
                if state is None:
                    society.found(conn, rules, now)
                society.sync_descriptions(conn, now)
                # One initializer at a time; existing ledgers are never reset.
                conn.execute('SELECT pg_advisory_xact_lock(%s)', (73423190,))
                worker.open_ledger(Path(args.ledger), args.cap_usd)
                result = society.status(conn, rules)
            elif args.command == 'demo':
                result = demo.run(conn, rules, worker.open_ledger(args.ledger))
            elif args.command in ('pause', 'resume', 'emergency'):
                if args.command == 'resume' and (not args.yes or DEFAULT_STOP_FILE.exists()):
                    raise ValueError('resume requires --yes and no emergency stop file')
                result = {'changed': society.set_paused(conn, rules, args.command != 'resume',
                                                        now, 'development-operator')}
            elif args.command == 'worker-health':
                row = conn.execute("""SELECT count(*) AS n FROM pg_locks
                    WHERE locktype='advisory' AND objid=%s AND classid=0 AND granted
                    AND database=(SELECT oid FROM pg_database WHERE datname=current_database())""",
                    (scheduler.LOCK,)).fetchone()
                if row['n'] != 1:
                    raise ValueError('Scheduler lock is not held')
                result = {'ready': True}
            elif args.command == 'audit':
                mismatches = society.audit(conn)
                if mismatches:
                    raise ValueError('Energy journal mismatch')
                result = {'ok': True}
            elif args.command == 'review':
                if args.queue_status:
                    if args.rescreen is not None or args.retry_screening is not None:
                        raise ValueError('queue-status is read-only')
                    result = society_moderation.queue_status(conn,now)
                    print(json.dumps(result,sort_keys=True))
                    return 0
                if args.rescreen is not None and args.retry_screening is not None:
                    raise ValueError('Choose one screening operation')
                if args.retry_screening is not None:
                    if not args.yes:
                        raise ValueError('retry-screening requires --yes')
                    result = society_moderation.retry_screening(conn, rules, args.retry_screening, now)
                elif args.rescreen is not None:
                    if not args.yes:
                        raise ValueError('rescreen requires --yes')
                    result = society_moderation.contest(conn, rules, args.rescreen, now)
                else:
                    result = society_moderation.review_queue(conn)
            elif args.command in ('show', 'decide'):
                if args.finding is None:
                    raise ValueError('--finding is required')
                if args.command == 'show':
                    result = society_moderation.show(conn, args.finding)
                else:
                    if not args.yes or not args.decision:
                        raise ValueError('decide requires --yes and --decision')
                    result = society_moderation.decide(conn, rules, args.finding, args.decision, now)
            else:
                result = society.status(conn, rules)
                result['inference_budget'] = worker.open_ledger(args.ledger).budget_status()
        print(json.dumps(result, sort_keys=True))
        return 0
    except Exception as error:
        # Never print DSNs, provider responses, private memory or SQL diagnostics.
        print(f'Command failed ({type(error).__name__}); no private diagnostics emitted.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
