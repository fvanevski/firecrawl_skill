# Evidence lock and terminal decisions

## The lock

Before a run may answer, the exact set of stored pages it may cite is locked. The
lock is a numbered row in `run_asset_membership_seals` with its members, counts and
SHA-256 hashes. Completion requires an active lock and proves that every cited
passage and its page are inside it.

| Run | Where it locks | Code |
|---|---|---|
| Autonomous, after reading pages | `indexing -> coverage_review` | `IndexingStage` |
| Curated | `frun seal-acquisition` | `CuratedRunService.seal_acquisition` |
| Finished by hand from `indexing` | `frun finish` | `WorkflowOperationService.lock_evidence` |
| Answered from saved pages | `coverage_review` | `RetainedCompletionPromotionService` |

The first three share `evidence_lock.lock_evidence`; all four share
`AssetPromotionService.prepare_for_indexing`, which checks the page limits, admits
the pages and writes the lock.

- **Another search round** marks the old lock `reopened` and writes the next number
  over the larger set. Old locks and their members are kept.
- **Repeating after an interruption** is safe. A lock made at the run's current
  revision is reused; one from an earlier revision is replaced.
- **Evidence is prepared from the newest lock** in `coverage_review`. An
  `evidence.prepared` event, written last, marks it done; until then a continued run
  prepares it again.
- **A page-limit question** still pauses the run in `indexing` for a person.

## The index is not part of a run

Saving a page queues its index jobs in the same transaction. The index worker
(`research-db worker`, or `scripts/drain_index_jobs.py`) completes them separately.
A run chooses passages from PostgreSQL alone, so it never waits for embeddings or
Qdrant, and an outage of either does not stop an answer. The worker retries each job
five times over about half a minute, then marks it `dead`. After a longer outage, run
`research-db index-build --current-config --all` to queue the dead jobs again; until
then those pages are missing from vector search.

Each evidence step judges every question and requirement on the pages its own packet
cites. A source, exact-source or date requirement met in an earlier round is withdrawn
if the pages that met it are no longer cited. The run then searches again or ends
`partial`.

`research-db integrity` reports unfinished work as `index_work_pending`, and
`index-reconcile <run>` compares Qdrant with the locked set.

Runs from before this change waited for an *index checkpoint*
(`indexing_checkpoints`, `indexing_checkpoint_observations`). Nothing writes those
tables now. They are kept so that old runs can still be read. An interrupted old run
is continued normally; its unfinished checkpoint is ignored.

## Atomic terminal decisions

Migration file `0039_indexing_checkpoints_terminal_guard.py` has Alembic revision
`0039_index_checkpoint_guard`. It binds every **new** terminal decision to one
terminal transition by all of the following:

1. the same run-scoped idempotency key;
2. the same PostgreSQL transaction identity;
3. `decision.run_revision + 1 == transition.lifecycle_revision`; and
4. a deterministic outcome-to-state mapping:
   `sufficient -> completed`, `partial|blocked -> partial`,
   `failed -> failed`, and `cancelled -> cancelled`.

The transition-side trigger rejects missing, historical, cross-transaction, or
semantically mismatched decisions. A deferred decision-side constraint trigger
rejects an orphan decision when its transaction attempts to commit. Thus neither
ledger can be committed independently for a new terminal command.

`TerminalDecisionService.record()` is retained only as a fail-closed compatibility
surface. It performs no insert and directs callers to
`ResearchRunService.commit_terminal_decision()` or the guarded lifecycle helpers,
which insert the structured decision and transition in one unit of work.

The package-level `research_store.ResearchRunService` symbol and the container
builder continue to resolve to `GuardedResearchRunService`. The base class in
`research_store.run_service` remains an internal compatibility implementation,
not an alternate terminal-write entry point.

## Historical provenance and migration behavior

The migration explicitly updates only terminal-decision rows that exist at the
0038-to-0039 migration boundary with:

```json
{
  "reason_code": "legacy_unstructured",
  "state_census": {
    "schema_version": "terminal-state-census-v1",
    "available": false,
    "reason": "legacy_unstructured"
  }
}
```

Because the preexisting terminal-decision ledger is append-only, migration 0039
disables that table's append-only trigger only around this controlled historical
backfill and re-enables it before installing the new constraints and terminal
command triggers. The entire upgrade remains one PostgreSQL transaction, so no
externally visible interval permits unguarded decision mutation.

Those historical rows have no transaction identity and cannot authorize a new
terminal transition. The `reason_code` and `state_census` columns have **no
legacy defaults** after migration; every future authoritative writer must supply
structured values. The migration does not infer historical membership, census
state, reason codes, or transaction provenance.

## Wrapper compatibility and fail-closed routing

Wrapper operation names, invocation identifiers, input object shape, and
terminal-run status are validated first. Invalid commands therefore cannot append a
transition or create an invocation before being rejected. Valid `fsearch` and
`fscrape` paths continue to use the existing
`WorkflowOperationService` allowlist and lifecycle rules.

## Validation matrix

| Contract | Production seam | Regression coverage |
|---|---|---|
| Explicit historical backfill; no future legacy defaults | 0038 -> 0039 Alembic upgrade | `test_v39_backfills_only_preexisting_decisions_and_removes_legacy_defaults` |
| No orphan terminal decision | deferred PostgreSQL constraint trigger | `test_orphan_terminal_decision_cannot_commit` |
| Decision and transition agree semantically | transition-side PostgreSQL trigger | `test_semantically_mismatched_terminal_command_rolls_back` |
| One transaction identity for both ledgers | guarded terminal command | `test_guarded_terminal_command_persists_one_atomic_semantic_pair` |
| Concurrent identical terminal retries reuse one pair | guarded idempotent insert/CAS | `test_concurrent_identical_terminal_commands_reuse_one_atomic_pair` |
| Standalone writer fails before SQL | `TerminalDecisionService.record` | `test_standalone_terminal_decision_service_fails_before_writing` |
| Invalid wrapper operation has zero mutation | built workflow operation service | `test_invalid_wrapper_operation_is_rejected_without_any_mutation` |
| Locking: outages, later rounds, interruptions, simultaneous commands, old runs | `lock_evidence` | `test_evidence_lock.py` |

## Non-goals

This change does not make Qdrant authoritative, infer historical provenance,
alter evidence or synthesis completion gates, or change terminal state names. Migration downgrade
remains unsupported; recovery uses a forward repair or the documented pre-v39
PostgreSQL recovery boundary.
