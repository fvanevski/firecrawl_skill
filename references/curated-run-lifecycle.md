# Curated direct-acquisition lifecycle

Curated runs provide an explicit operator-controlled path for direct Firecrawl
research while preserving PostgreSQL as the authority for lifecycle,
invocation provenance, extraction budgets, asset promotion, exact completion
membership, evidence, and terminal completion. `BLOB_ROOT` remains
the immutable payload store. Qdrant remains a rebuildable projection and Valkey
is optional transient coordination.

## Run modes and execution authority

`frun start` accepts `--run-mode autonomous|curated`. The independent `--mode`
option selects semantic execution authority:

- `autonomous_local`: semantic work must use the configured local generative
  endpoint/model;
- `agent_led`: semantic work requires an explicit host artifact supplier;
- `deterministic_debug`: test fixtures only and not accepted as production
  curated authority.

The declared run mode is stored in `research_runs.metadata.run_mode`. Historical
rows without it are reported as `legacy_unspecified`; no migration infers or
backfills historical mode, lifecycle state, or provenance.

## Canonical curated sequence

A direct wrapper invocation is legal only while the run is in `acquiring`.
Neither `fsearch` nor `fscrape` implicitly advances the run lifecycle.

```text
frun start "objective" --run-mode curated --mode autonomous_local
frun prepare <fr_id>
fsearch ... --research-run-id <fr_id>
fscrape ... --research-run-id <fr_id>
frun assets <fr_id>
frun retain <fr_id> <promotion_subject_id>
frun reject <fr_id> <promotion_subject_id> --reason "..."
frun seal-acquisition <fr_id>
frun finish <fr_id> --outcome satisfied     # checks the evidence, then closes
fresearch result <fr_id>                    # claims, sources, and what is open
```

`frun start` records the objective as the one question that the chosen pages have to
answer. It refuses an objective whose dates it does not understand ("since last week");
`fresearch run --curated` has the model read the objective, and can split it into several
questions. `frun finish` never searches for more pages.

## Preparation and direct invocation

`frun prepare` is the explicit, idempotent transition from `created`,
`planning`, or `corpus_review` to `acquiring`. Planning initializes its
ResearchSpec/search-plan tuple before acquisition/provider preflight is applied.
Provider preflight remains mandatory at the actual provider boundary.

The production `fsearch` builder and production `fscrape` path revalidate the
run and lifecycle revision immediately before authoritative invocation
persistence. A lifecycle transition cannot interleave between the locked
authority check and the invocation start record. If the run is no longer
acquisition-eligible, no provider call is permitted and no invocation or start
event is committed.

Every direct invocation persists the locked lifecycle revision in
`research_invocations.lifecycle_revision`, repeats lifecycle state/revision in
invocation JSONB metadata, and records the append-only `invocation_started`
event. Direct scrape additionally records the `direct_scrape_started` event at
its authoritative application boundary. These records are provenance, not a
second lifecycle authority.

## Direct scrape idempotency and hard extraction budget

`fscrape` derives its default logical identity from the run and normalized,
content-affecting scrape request. Generated invocation identity is not part of
the logical request key.

Consequently:

- the same logical request in the same run replays a terminal prior success or
  failure without another provider call or extraction-attempt row;
- an explicit caller idempotency key remains authoritative and conflicting
  request semantics under that key fail closed;
- requests never deduplicate across runs;
- `fscrape --fresh` deliberately creates a new immutable invocation/provenance
  lineage when new work is required.

The stable `fscrape` result reports `fresh_requested`, `fresh_effective`,
`fresh_parent_invocation_id`, and `work_mode` (`new`, `fresh`, or `replay`).
`fresh_requested` records operator intent; `fresh_effective` is true only when
`--fresh` selected a fresh idempotency identity rather than an explicit
caller-owned key. Effective fresh work links to the newest prior terminal
invocation with the same normalized logical input, excluding the selected fresh
key itself so an idempotent replay cannot become its own parent. This makes a
fresh retry after failure and a refresh after success auditable without
conflating generated invocation identity with logical request identity.

Fresh direct scrape work is admitted under a run-scoped PostgreSQL serialization
lock. The service reads the authoritative extraction-attempt count and projected
fresh work before provider access. A projection above the hard extraction limit
is rejected with current count, hard limit, projected count, and remaining
headroom. Replays cost zero. The hard limit cannot be overridden and a rejected
admission creates neither a provider call nor a fabricated failed extraction
attempt.

## Asset curation, completion admission, and membership seal

`frun assets` is the authoritative discovery surface for stable promotion
subject UUIDs. Operators use those subject IDs with `retain` and `reject`;
snapshot IDs, ranks, URLs, and local filenames are not substitutes. A promotion
subject belonging to another run is rejected even if its snapshot or URL looks
compatible. The curated asset surface never discovers candidates; it only
projects already persisted PostgreSQL acquisition authority.

Before `seal-acquisition` advances `acquiring -> extracting -> indexing`, it
persists and revalidates the completion-admission preview against the exact
retained set while holding the authoritative run lock. Hard-limit violations
are never overrideable. Any soft override is bound to the exact persisted
preview and predecessor revision.

`seal-acquisition` then promotes admitted assets through evidence eligibility,
locks exact PostgreSQL completion membership, and moves the run to
`coverage_review` without waiting for the vector index
(see [evidence-lock.md](evidence-lock.md)). Re-running a completed seal is idempotent. A changed
completion-critical set, stale lifecycle revision, missing compatible chunks,
or historical unstructured asset fails closed rather than being inferred.

If a seal operation is interrupted after the lifecycle has reached `extracting`
or `indexing`, `frun finish` fails closed while no lock exists, and rerunning
`frun seal-acquisition` completes only the missing work without repeating the
`extracting` or `indexing` transitions.

## Next step

For a curated run, `frun resume <fr_id>` changes nothing and names the next command:

- `created`, `planning`, or `corpus_review`: `frun prepare`;
- `acquiring`, `extracting` or `indexing`: `frun seal-acquisition`;
- `coverage_review`, `synthesizing` or `validating`: `frun finish <fr_id> --outcome satisfied`;
- terminal states: none.

## Finishing

`frun finish` needs the active membership seal. It turns the sealed pages into checked
claims, or reuses the claims it already has, and then closes the run:

| What the pages establish | `--outcome satisfied` | `--outcome partial` |
|---|---|---|
| Every question is answered | completes | ends as partial |
| Some or no questions are answered | refused; names the partial command | ends as partial, with the claims found |
| The evidence cannot be prepared, for example because no page meets a date limit | refused; names the partial command | ends as partial, without claims |
| A service such as the model cannot be used (exit 75), or another process works on the run | refused; run the same command again later | the same |
| The model's answer is unusable | refused; run the same command again later | the same twice, then ends as partial, without claims |

A refused or interrupted `frun finish` leaves the run as it was, except that finished
model work is kept, so repeating the command continues it. `--status failed` closes the
run without checking anything. A run that has ended cannot be finished with another
outcome.

## Curated EvidencePacket preparation

Every passage of the retained pages is ranked against the research questions, and
the best ones (at most 50 passages or 16,000 tokens) are offered to the model: the
four best, then the best of each page, then the rest, so that one long page cannot
hide what the others say. `fresearch` shares out the places in the same way when it
picks up to 40 saved passages from earlier runs. For each question the model either
answers and cites up to four passages, each of which must state part of the answer, or
reports that no passage answers it. A separate check then judges every cited passage
on its own. Passages that supported an answer keep their place in the next round (at
most eight). A question counts as satisfied only when it was answered and that check
agrees with the answer; only passages that support it count as its sources. If the
check skips a cited passage, its reply is unusable and is asked for again. Otherwise
the question stays `acquired`, its `remaining_gap` says what is missing, and it is
listed in the packet's `unresolved_items`.

`CuratedEvidenceService` uses the same `EvidencePreparationService` as `fresearch`. Its inputs are derived solely from
current PostgreSQL authority:

1. current persisted ResearchSpec;
2. current coverage projection;
3. active exact membership seal;
4. each sealed promotion subject's persisted candidate ID and exact sealed
   chunk IDs.

No URL, filename, rank, or heuristic matching is used to reconstruct identity.
It checks that the model can be reached before it asks for any work.

For `autonomous_local`, `GENERATIVE_URL` and `GENERATIVE_MODEL` must be
configured and a live `/models` probe must succeed. When the endpoint advertises
model identities, the configured model must be present. There is no silent
commercial fallback. `agent_led` requires a real host artifact supplier and
uses it directly.

The current EvidencePacket may be reused only when all of the following match:

- current ResearchSpec identity;
- every packet passage is within the active sealed chunk membership;
- an append-only `curated_evidence_prepared` marker identifies the exact packet
  revision, membership SHA-256, and current policy version.

Historical packets that cannot prove those relationships are rebuilt rather
than trusted by compatibility inference.

For an unbounded ResearchSpec, an EvidencePacket is not incomplete merely
because its sources expose no publication/update dates. Missing temporal dates
remain diagnostic background information. As soon as the ResearchSpec contains
a publication window or numeric freshness obligation, the ResearchSpec-aware
evidence and terminal guards require qualifying publication/update provenance
and fail closed if it is absent.

## Exact recency and temporal provenance

One canonical recency parser owns request, provider-normalization, ranking, and
persistence semantics. Unsupported explicit syntax fails closed; it never
silently becomes a default 365-day window.

`qdr:5d` means exactly five days to local policy. Sub-day syntax is equally
exact: for example, `qdr:5h` is a five-hour local ranking window, not a rounded
one-day freshness allowance. Firecrawl itself is given the smallest documented
discovery filter that cannot exclude valid results (`qdr:w` for five days,
`qdr:d` for five hours). The broader provider result set is only discovery;
local ranking, evidence, and terminal policy enforce the exact requested
duration.

Temporal provenance is separated into three authorities:

- **publication** — explicit provider publication metadata, persisted to
  `search_candidates.published_at` and then `documents.published_at`;
- **update/modification** — explicit provider update metadata, persisted
  separately and propagated to snapshot `last_modified`;
- **retrieval** — the time this system fetched the asset.

A generic provider `date` field is retained as ambiguous `provider_date`; it is
not promoted to publication. Retrieval time is never inferred to be
publication.

An explicit ResearchSpec publication window can be satisfied only by an
explicit publication timestamp inside the window **and no later than the
current evaluation clock**. A date-only end bound includes the entire named day,
but a declared end in the future does not authorize future-dated provider
metadata. Numeric `max_age_days` freshness is similarly a closed observed-time
interval: qualifying publication or explicit update authority must satisfy
`reference - max_age <= timestamp <= reference`. Future publication and future
update/modification timestamps are therefore `UNSATISFIED`, not fresh. Retrieval
time cannot satisfy either rule. An old publication with a recent, non-future
update can satisfy a max-age freshness obligation while still failing a recent
publication-window obligation.

Only a limit on the sources, such as "published in 2024" or "updated within 90
days", restricts which pages count. An event ("the 2022 final") or an "as of" date
is part of the question: a page of any date can answer it, and the answer is judged
by what the page says. For "current" and "latest", the controller sets the date to
the day of the run, and it drops event dates that the question does not name,
because the model does not know today's date.

## Background evidence versus temporal satisfaction

When a ResearchSpec contains bounded temporal obligations, EvidencePreparation
partitions the sealed corpus into temporally qualifying and background
passages. Background/out-of-window/undated/future-dated material may remain in
the EvidencePacket for context, but semantic claim assignment and authoritative
freshness satisfaction use only qualifying passages. If no passage qualifies,
evidence preparation fails before semantic claim extraction.

For each numeric freshness requirement, PostgreSQL coverage records both the
freshness observation and the exact passage IDs that satisfy that specific
coverage item. A fresh passage associated with one requirement does not
globally satisfy another requirement.

## Terminal completion guard

`frun finish --outcome satisfied` remains the independent guarded
terminal boundary. Inside the same UoW/run lock used for terminal commit it
revalidates existing completion provenance and then temporal obligations.

The temporal guard:

- is additive: a historical/mechanical run with no bound ResearchSpec has no
  temporal obligation;
- requires an EvidencePacket when the current ResearchSpec is temporally
  bounded and requires that packet's PostgreSQL `research_spec_id` to equal
  the run's current bound ResearchSpec row;
- requires every publication-window obligation to have qualifying published
  claim-bound evidence no later than the current evaluation clock;
- for each `max_age_days` requirement, loads that requirement's exact
  `freshness_requirement` coverage item, requires both coverage and freshness
  status to be satisfied, requires non-empty exact passage IDs, verifies those
  passages are current claim-bound packet evidence, and rechecks their
  publication/update timestamps within the closed observed-time interval.

Failure aborts the terminal transaction; no satisfied terminal decision is
committed. EvidencePacket revision writes acquire the same research-run row lock
before insertion, so a concurrent packet revision cannot pass the terminal
provenance/temporal reads while completion is committing.

## Schema and compatibility impact

No DDL migration is required for issue #300. The revisions use existing
PostgreSQL columns, JSONB provenance, coverage events, EvidencePacket revisions, and
membership seals. The canonical composition root
continues to return `PostgresUnitOfWork`; issue-300 temporal strengthening lives
inside its shared connection-bound repository context instead of introducing a
second production UoW type. The former issue-300 `temporal_postgres.py`
implementation is retired and exposes no alternate repository/UoW authority;
the canonical repository context in `postgres_uow_core.py` is the sole
production PostgreSQL temporal authority.

The canonical coverage service also repairs a pre-existing compatibility bug in
which one batch idempotency key could collapse multi-item ResearchSpec seeding.
It reuses any already-created `(item_type, subject_id)` item and creates each
missing item with its own deterministic idempotency key. Historical rows are not
rewritten.

## Required validation

Before merge, the issue-specific gate must exercise all of the following:

- smart-run planning reaches acquisition eligibility without provider access
  during planning and preparation is idempotent;
- same logical `fscrape` request replays success/failure, explicit `--fresh`
  creates new lineage, and conflicting explicit keys fail closed;
- direct-scrape hard budget boundaries, replay-at-limit, and concurrent fresh
  admission cannot oversubscribe the run;
- exact `qdr:5d` local semantics with provider `qdr:w` discovery superset;
- explicit publication/update/generic-date/retrieval provenance remains
  distinct through search and direct-scrape ingestion;
- missing publication, retrieval-only, out-of-window, future publication,
  future update, old-but-validly-updated, and exact five-day boundary cases;
- multi-item coverage seeding creates and reuses every logical item;
- an unavailable endpoint stops `frun finish` before any model work;
- a valid packet is reused, and a stale one is prepared again;
- one fresh passage cannot globally satisfy a different freshness coverage
  item;
- satisfied terminal admission is rejected transactionally if any exact
  bounded temporal obligation lacks qualifying evidence, including
  future-dated publication/update authority, leaves the run nonterminal on
  rejection, and succeeds when exact item-bound evidence qualifies;
- Ruff, Ruff format, Pyrefly 1.1.1, focused pytest, broader PostgreSQL/Qdrant
  integration tests, and `git diff --check` all pass against the exact branch
  head.
