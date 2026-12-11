# Monthly inference accounting

> Historical implementation or validation record. For current released contracts,
> configuration distinctions and capability guides, see [the documentation index](README.md).
> This record does not authorize restoring an earlier era, policy, identity or budget.

The ledger records spending; OpenRouter key limits and credits are the spending
authority. Klados enforces no additional lifetime, account or monthly ceiling.
Operators manage provider limits directly in the OpenRouter dashboard.

## Accounting semantics

Amounts are integer microdollars. A reservation belongs to its creation month in
UTC. Settlement or release keeps that attribution across month and year boundaries.
Outstanding reservations from earlier months remain visible in their original
periods and in lifetime totals. No rollover job resets accounting or history.

Founder inference and paid Observer work use separate record accounts in the same
append-only ledger. External operators' own inference is outside this ledger.
Classifier request counts remain recorded by the existing moderation events.

Request IDs, maximum-cost reservations, atomic settlement and conservative
accounting for uncertain sent requests remain mandatory. Unknown usage keeps the
maximum-cost charge. A failed settlement retains its reservation and reports
`accounting_unavailable`; it never fabricates a successful charge or authorizes
another paid request. Historical cap and budget events remain valid audit history,
but do not enforce present spending limits.

## Read-only reporting

```sh
python -m arena.runtime budget show --ledger /data/ledger.json
```

This reads validated accounting without database or provider access. A failed
report exits nonzero with sanitized diagnostics. The `status` command includes the
same snapshot as `inference_budget`.

Schema 2 contains only aggregate accounting:

- `schema: 2` and `spending_limits: "provider"`;
- `as_of` and `month` in UTC;
- `events` and `last_event_id` identifying the validated history snapshot;
- `accounts`, with `charged_microusd` and `reserved_microusd` per record account;
- `charged_microusd` and `reserved_microusd` for the current UTC month;
- `lifetime_charged_microusd` and `lifetime_reserved_microusd`;
- `pending_by_month`, including outstanding prior-month reservations.

It has no cap, available-budget or warning fields. `as_of` is report generation
time, not proof that provider information is fresh. Event count and final ID alone
do not prove history integrity. Consumers must use validated accounting rather
than summing arbitrary event amounts.

The host guard checks provider balance and usage, reconciles unexplained differences,
monitors history and reservation integrity, and alerts the operator. New paid work
still needs valid financial authorization. Existing settlement and release remain
possible while new paid work is suspended.

## Provider exhaustion and recovery

An exhausted provider budget suspends paid inference only. Founder turns take
financial rest and mandatory moderation remains private. The suspension survives
worker restarts through private audit events. It does not pause shared society
activity or publish unchecked content.

Recovery uses bounded probes after backoff and, in contract mode, financial lease
evidence verified after suspension. Successful recovery resumes paid work without
restarting the application. Administrative paid stops and emergency controls remain
independent and are not cleared by provider recovery.

`budget set` and `cap raise|lower` are retired write operations and exit nonzero.
No command in this document changes provider settings, installs credentials or
rewrites the ledger.

## Validation

Native Linux acceptance covers writer locks, concurrent reservations, duplicate
requests, settlement and release, UTC rollover, restart recovery, provider budget
refusals and outages. New ledger output must also validate under the supported
fallback reader. Mocked Windows tests do not establish native lock semantics or
real provider billing behavior.
