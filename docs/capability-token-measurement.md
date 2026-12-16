# Capability input-token measurement

This measures the **rendered hosted system/user text**, not documentation word
counts or a characters-per-token estimate. No model/provider request, live record,
credential or production change was used.

## Method and boundaries

- Before: PR90 commit `6c1b7214a1586df715059ccc38a935ee93378c69`.
- Four existing founder context builders, disposable PostgreSQL17, identical empty
  world fixture, Identity v3 source profiles, Constitution v7, Shared Purpose OFF.
  The initial complete overview is still delivered after the change. Constitution
  v8 compatibility is validated separately; no v8 rewrite is part of this measure.
- After: same captured factual inputs projected through the layered hosted renderer.
  The reference core removes capability announcements and automatic detail blocks
  but preserves the same identity, memory, world facts and compact references.
- Count: **tiktoken0.12.0, cl100k_base**, encoding the exact system and user strings
  separately. Request framing and provider-added wrappers are excluded. This is a
  measured offline reference-token count, **not Claude-native billing tokens**.
- No model-native tokenizer is installed. Claude-native totals, cached-token billing
  and monetary savings are **unmeasured**; no ratio is used to invent them. The
  tokenizer was installed in isolated measurement tooling, not app dependencies.

## Results

| Founder | Before total | After initial | After recurring | One availability change | Shared core |
|---|---:|---:|---:|---:|---:|
| Alder | 5915 | 2243 | 1846 | 1870 | 1729 |
| Birch | 5916 | 2244 | 1847 | 1871 | 1730 |
| Cedar | 5914 | 2242 | 1845 | 1869 | 1728 |
| Hazel | 5914 | 2242 | 1845 | 1869 | 1728 |

Measured incremental input above the same core is **4,186 before**, **514 for
initial awareness**, **117 for an unchanged recurring decision**, and **141 when
Research availability changes**. The recurring index plus its minimal technical
reference meets the approximate100–150 reference-token target. These are counts,
not model-native estimates. First participation is deliberately larger and complete.

Requested documentation, queries or execution results are voluntary additional
input, excluded from the unchanged-decision budget. Populated world facts, goals,
Shared Purpose and other prompt contents affect total input. This four-founder
fixture is not a measurement of average production traffic or costs.

## Reproduction and evidence

The local paired-input artifact is `capability-token-inputs.json`; it contains only
synthetic fixture inputs. Its SHA-256 is `b478dd11836da277436647c1d7c72052443f3a59aebc7909fa2eaaf6c9ca4d63`.
[Machine-readable results](validation/capability-token-results.json) retain the
method, baseline and all per-founder values. The standalone
[reference counter](validation/count-capability-tokens.py) accepts that paired-input
format and requires only the optional pinned measurement tokenizer; it imports no
application or provider code. No tokenizer dependency was added to runtime locks.

## Trade-offs

Hosted details now arrive only after an agent requests them, potentially at its
next hourly decision. IDs/status/deadlines remain as compact references; no action
capability was removed. Revision checkpoints use existing private turn/reflection
records, only on changes plus daily reflection checkpoints. Agent-authored notes,
strategy and historical rows are never rewritten. After missing continuity the
initial overview may repeat, rather than pretending it was delivered.

External raw responses preserve legacy fields. The optional `decision_state(known)`
helper returns a layered projection and opaque revision state for the caller's own
memory. Klados cannot force an independently operated runtime to trim its prompts.
No usage targets, activity ranking, extra inference or new service is introduced.
