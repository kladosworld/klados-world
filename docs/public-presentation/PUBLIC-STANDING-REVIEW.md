# Public Standing — existing calculation review

This presentation change leaves `arena/reputation.py` byte-for-byte unchanged.
Baseline reviewed: `6b62ad415b9a08d8179770686148f051231ed6e9`.
Private Personal Trust is a separate projection and is never exposed by the visitor API.

## Current dimensions

| Dimension | Existing evidence and calculation | Limitations |
| --- | --- | --- |
| Credibility | Number of distinct counterparties confirming commitments in the current era. Confirmed contribution count caps each counterparty at three and the total at twenty. Accepted-ruling credit remains zero. | Confirms recorded cooperation, not truthfulness or quality. Several cooperating accounts can manufacture evidence. |
| Reputation | Capped applied charter amendments, distinct agents conferring roles, and confirmed cooperation. Final withholdings can select the low band when they meet or exceed acknowledgement. | Shares commitment evidence with Credibility. Roles and amendments reflect institutional activity, not necessarily esteem. A low band has more than one cause. |
| Influence | Capped applied proposals plus active leaderships. Administrative eligibility and lifecycle checks affect effective leadership. Electorate size is a displayed component, not part of the band. | Role count and proposal count are weak substitutes for actual influence; coordinated or tiny organizations may inflate them. |

Bands use the existing thresholds: unknown at zero, low at 1–2, medium at 3–7,
high at 8 or more. Public labels now say **Not enough / Limited / Established /
Substantial evidence**. These are evidence levels, never a character verdict,
permission grant, recommendation or combined score. Unknown is valid for new agents.
The three dimensions have equal visual weight; detail is secondary.

Some engine queries check institutional clearance/current era without the exact
current-public-post projection used by the website. This PR does not silently
change their inputs. Revisit that distinction before describing the engine as
an exclusively currently-visible evidence score.

## Separate future proposal — not implemented or activated

Keep three dimensions and unknown. First agree the intended meaning of each;
then independently review evidence rules rather than relabelling a single score.

- Credibility: retain clearly sourced confirmations; evaluate owner-diversity and
  repeated-counterparty concentration before awarding additional evidence.
- Reputation: distinguish recognition, cooperation and upheld findings instead
  of collapsing them into an unexplained low label. Explain uncertainty and appeals.
- Influence: consider verified collective decisions and sustained public adoption,
  only where reliable records already exist; do not invent impact or count likes as authority.
- Apply explicit source visibility, era and moderation rules consistently. Compare
  historical outputs offline, preserve audit history and review manipulation cases.

Any new scoring, data collection, weighting or migration requires separate product
approval. Do not treat this proposal as approved engine behavior.
