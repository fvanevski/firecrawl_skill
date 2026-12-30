# Candidate ranking and corpus-budget policy

Issue #215 adds a PostgreSQL-authoritative policy layer between search-candidate persistence, extraction, and completion-critical asset membership. The policy is intentionally separate from Qdrant: vector storage remains a rebuildable projection and is never consulted for candidate-policy authority or exact membership.

## Ranking

Every non-empty authoritative `fsearch` response is structurally classified and scored before candidate selection. The canonical classifier is `candidate_ranking.classify_url` and supports `article`, `live_blog`, `official_release`, `topic_hub`, `home_page`, `reference_page`, `search_page`, and `unknown`.

The score records provider ordinal, structural penalty, freshness status/penalty, persisted duplicate-group membership, expected-size evidence when it actually exists in persisted provider metadata, the total score, and a human-readable rationale. Wikipedia article URLs are treated as reference pages for this narrow-objective policy: they receive the configurable reference-page penalty but are not universally invalid. AP hub URLs and home pages receive their corresponding generic-page penalties.

Malformed, scheme-less, and non-HTTP URLs classify as `unknown`; they are not silently promoted to articles. Freshness is `satisfied` through the configured stale threshold and `unsatisfied` only after it. An explicit `fsearch --tbs qdr:h|d|w|m|y` window narrows the freshness threshold for that invocation. Without an explicit window, `FIRECRAWL_RANK_STALE_AFTER_DAYS` controls the threshold (default 365 days).

Ranking output is immutable audit evidence in `candidate_rankings`. Each row is tied to the run, search response, fsearch invocation, and persisted candidate and records whether the candidate was selected or rejected. No historical ranking rows are inferred during migration.

## Budget phases and fail-closed behavior

Candidate/corpus limits are evaluated in three persisted phases. Canonical controller planning additionally snapshots the configured `CandidateBudget` beside the immutable planning resource budget and persists the overlapping planned-acquisition extraction-attempt cap as the stricter of those two hard limits. Planned scheduling and restart consume that persisted cap, and the canonical planned-acquisition stage now persists a `pre_extraction` candidate-policy check over the deterministic discovered/selected scope before it constructs extraction requests or transitions the run to `extracting`. Any hard candidate-budget violation therefore rejects the run before provider extraction/ingestion can begin. Later candidate-policy checks for the same planned run reuse the same persisted candidate budget rather than re-reading process-local configuration.

1. `pre_extraction`: the number of candidates and the projected extraction attempts are checked before any page is read. A run that stops after this check reuses the accepted selection instead of searching again.
2. `post_extraction`: the retained pages and extraction attempts in PostgreSQL are checked after reading.
3. `completion_admission`: the exact evidence-eligible/completion-critical PostgreSQL subject set is checked while the run lifecycle row is locked, before admission to completion-critical membership.

The limits are the pages considered while choosing, checked before reading, and extraction attempts. Saved pages do not count: using them again costs nothing, and a run takes at most 40 saved passages. They hold for everyone: nobody can approve an exception, and going over one fails the check.

The check also records the bytes and chunks of the pages, but does not limit them. Until December 2026 it did (5 MB and 2,000 chunks). By then the pages were already stored and queued for indexing, so the limit saved nothing, and one large saved page failed every later question that used it.

The completion-membership seal recomputes the locked final set and requires it to match an accepted `completion_admission` check. Direct promotion to `completion_critical` has the same gate, so callers cannot bypass the policy by avoiding the normal preparation loop. The membership and policy checks remain PostgreSQL-authoritative and use the existing lifecycle compare-and-swap lock; Qdrant, presentation exports, provisional synthesis, and inferred history cannot satisfy the gate.

### Home, overview and reference pages

These pages rank lower but are read and used like any other. There is no limit on their share, nor on how many passages one page contributes. Both limits existed until December 2026. The first was the only one that ever stopped a run, and it stopped questions whose best source was a reference page; the second never applied.

Inspect checks:

```bash
scripts/candidate-budget checks <fr_id>
```

Show effective environment-configured limits:

```bash
scripts/candidate-budget config --json
```

## Configuration

Candidate-budget environment variables:

- `FIRECRAWL_BUDGET_MAX_CANDIDATES`
- `FIRECRAWL_BUDGET_MAX_EXTRACTION_ATTEMPTS`

Ranking environment variables:

- `FIRECRAWL_RANK_GENERIC_PAGE_PENALTY`
- `FIRECRAWL_RANK_HOME_PAGE_PENALTY`
- `FIRECRAWL_RANK_REFERENCE_PAGE_PENALTY`
- `FIRECRAWL_RANK_SEARCH_PAGE_PENALTY`
- `FIRECRAWL_RANK_UNKNOWN_PAGE_PENALTY`
- `FIRECRAWL_RANK_STALE_DATE_PENALTY`
- `FIRECRAWL_RANK_DUPLICATION_PENALTY`
- `FIRECRAWL_RANK_EXTREME_SIZE_PENALTY`
- `FIRECRAWL_RANK_LARGE_CHAR_THRESHOLD`
- `FIRECRAWL_RANK_SMALL_CHAR_THRESHOLD`
- `FIRECRAWL_RANK_STALE_AFTER_DAYS`

Standalone policy services validate these values at service construction. Canonical controller planning validates and snapshots the configured candidate budget once with the run's persisted planning tuple; resume and completion reuse that exact run authority. A planned run with a malformed or incomplete persisted candidate-budget authority fails closed instead of substituting current environment defaults. Invalid values therefore fail before planned acquisition/search transport.

## Migration and compatibility

Migration `0042_candidate_ranking_budgets` is additive and forward-only. It creates append-only `candidate_rankings`, `corpus_budget_checks`, and `budget_override_justifications` tables with relational foreign keys to authoritative PostgreSQL identities. Existing historical candidates, assets, and runs are left unchanged: the migration does not synthesize prior ranking decisions, budget checks, overrides, or provenance. Nothing writes to `budget_override_justifications` any more; old rows stay readable.

Runs with historical assets whose promotion stage is unknown continue to fail closed under the existing issue #211 compatibility policy. Recovery from migration 0042 is a forward repair or PostgreSQL restore, not a destructive downgrade.
