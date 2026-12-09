# Provider-managed spending

OpenRouter's key limits and credits govern paid inference. The ledger records
reservations and settlements; historical cap/budget events remain valid evidence,
but no account, lifetime or monthly amount refuses a new reservation. Unknown
accounts, duplicate request IDs, corrupt history, clock errors and failed paid
authorization still refuse. Settlement never consults paid/social gates.

`budget show` returns schema 2 accounting aggregates, with separate account totals,
current-month and lifetime use, and pending reservations by month. It has no cap,
warning or available-budget keys. Limit-write commands refuse with
`spending limits are managed at OpenRouter`. `budget open --account ... --reference
... --yes` opens a record account at zero; it does not allocate spending.

New accounting is explicitly initialized with `--init-ledger`. Normal opens refuse
a missing ledger rather than silently creating a replacement. The old bootstrap
`--cap-usd` and initializer argument remain accepted but ignored for compatibility.
New headers use `global_cap: null`, and record accounts open at zero. Explicit old
Python fixture/import arguments remain historical metadata, never enforcement.

## Provider refusal and recovery

HTTP 402 is a provider-budget refusal. HTTP 403 is one only when structured SDK
metadata identifies `openrouter_key_limit`, `openrouter_credits`, or scope
`key_limit`. A bare or guardrail 403 remains a provider rejection. Raw messages and
response bodies are not retained. Budget refusals release the unbilled reservation;
timeouts and 5xx keep conservative full-charge accounting without blind retries.

Founder and Observer calls share a private paid-only hold. Founder turns become
financial rests; unresolved moderation stays pending without a retry penalty.
The clock, free actions, institutions, external activity and website remain available.
No global pause or emergency flag is set by budget exhaustion.

The first suspension backs off for 300 seconds. Repeated budget refusals double
this up to 3,600 seconds; bounded Retry-After can delay the next attempt further.
A recovery probe also requires a valid financial lease verified after suspension
when a live authorizer is installed. `verified_after` is an optional strict check
in the existing secure lease reader, not a new lease wire format. Authorization is
still performed under the ledger writer lock.

Only one probe is admitted per window. A private `paid_inference_probe` event is
committed with the reservation transaction before provider IO; this bounds another
attempt even if the worker/database session dies or the probe fails for a reason
other than exhausted credit. A session advisory lock additionally prevents overlap,
without holding a database transaction or social lock during HTTP. An unlock
failure closes that physical session. A successful probe records resume and resets
the backoff. Recovery uses existing scheduled opportunities, not a new polling job.

`paid_inference_suspended`, `paid_inference_probe` and `paid_inference_resumed` are
private audit events and never public milestones. No ledger event/field or schema
migration is added. A ledger written by this version must still validate with the
pinned earlier validator; that does not make an older application's spending policy
equivalent. Existing stop, integrity, lease, moderation and activity controls remain.
