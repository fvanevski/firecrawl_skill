<!-- @format -->

# Operations Runbook

Operational procedures for the PostgreSQL-authoritative Firecrawl Research Skill. `authoritative-workflows.md` is the canonical source for acquisition, completion, transaction, and projection-recovery command ordering.

## Table of contents

1. [Architecture overview](#1-architecture-overview)
2. [Service boundaries](#2-service-boundaries)
3. [Execution modes](#3-execution-modes)
4. [Deployment](#4-deployment)
5. [Configuration variables](#5-configuration-variables)
6. [Backup and restore](#6-backup-and-restore)
7. [Qdrant rebuild](#7-qdrant-rebuild)
8. [On-demand and compatibility tables](#8-on-demand-and-compatibility-tables)
9. [Endpoint restart](#9-endpoint-restart)
10. [Interrupted-run recovery](#10-interrupted-run-recovery)
11. [PostgreSQL workflow recovery](#11-postgresql-workflow-recovery)
12. [Benchmarking](#12-benchmarking)
13. [Release evidence](#13-release-evidence)
14. [Destructive commands](#14-destructive-commands)
15. [Recovery drill checklist](#15-recovery-drill-checklist)

## 1. Architecture overview

The deployed release implements Target A.

| Layer | Component | Contract | Recovery |
|---|---|---|---|
| Authoritative metadata and workflow | PostgreSQL | Runs, invocations, transitions, provenance, corpus identities, evidence, audits, jobs | Restore first |
| Immutable payload bytes | `BLOB_ROOT` | Content-addressed provider bytes referenced by PostgreSQL | Restore with the matching PostgreSQL boundary |
| Dense retrieval | Qdrant | Fingerprinted rebuildable projection behind `research_chunks_active` | Rebuild from PostgreSQL chunks |
| Process-local storage | Secure ephemeral files | Bounded implementation details only | Delete; never use as authority |

Target A deliberately does not store provider payload bytes in PostgreSQL. Acquisition installs payload bytes in `BLOB_ROOT` before PostgreSQL commits metadata that references their digest. A PostgreSQL rollback may leave an unreferenced orphan blob; committed metadata pointing to absent bytes is corruption.

A future PostgreSQL-payload design requires a separate schema, migration, capacity, backup, and rollback plan.

## 2. Service boundaries

### PostgreSQL

Authoritative for:

- `research_runs`, lifecycle revisions, transitions, events, and invocations;
- search responses, stable candidates, extraction attempts, sources, snapshots, documents, derivations, chunks, and run-asset links;
- research specifications, budgets, coverage, claims, evidence, semantic provenance, audits, and terminal decisions;
- index definitions, embedding manifests, jobs, leases, and worker heartbeats.

Never hand-edit append-only ledgers. Use service commands with current revisions and stable idempotency keys. Stable authoritative IDs are returned only after the corresponding transaction commits.

### `BLOB_ROOT`

Stores immutable payload bytes by digest. PostgreSQL snapshot rows carry the digest and byte length. A referenced missing or invalid blob is corruption; an unreferenced blob is a reportable orphan. Verify after backup, restore, and migration.

### Qdrant

Contains only dense vectors and payload necessary for retrieval projection. The active alias must target the exact configured embedding fingerprint and compatible schema. Qdrant cannot recreate workflow, provenance, or provider bytes.

### Firecrawl and model endpoints

A supported acquisition validates PostgreSQL, schema, privileges, blob durability, and run eligibility before constructing or invoking Firecrawl. Endpoint failures are explicit. No remote or non-persistent fallback is permitted.

## 3. Execution modes

- `agent_led`: the host agent supplies semantic decisions; deterministic services validate and persist them.
- `autonomous_local`: configured local models produce versioned semantic artifacts.
- `deterministic_debug`: fixtures replace semantic calls for reproducible tests.

All normal modes share the same authoritative persistence boundary. Normal research starts through `scripts/fresearch`; the deprecated `scripts/fsearch_smart` name is only an exact delegate to `fresearch run` and no longer owns separate dry-run, spec-skeleton, checkpoint, or recovery semantics.

## 4. Deployment

### 4.1 Prerequisites

- PostgreSQL 16 or compatible current server;
- writable durable `BLOB_ROOT`;
- Qdrant compatible with the pinned client;
- Python dependencies from `requirements-research-store.txt`;
- Firecrawl Node CLI on `PATH`;
- configured embedding and reranking endpoints.

### 4.2 Environment

```bash
cd "<skill-root>"
export FIRECRAWL_RESEARCH_PYTHON="<skill-root>/.venv-research-store/bin/python"
source scripts/research-env
```

Explicit environment variables override repository defaults. Never print secrets.

### 4.3 Initialize

The current clean schema head is `0038_postgres_authority`.

```bash
scripts/research-db migrate
scripts/research-db status
scripts/research-db ingest-ready
scripts/research-db doctor
```

A database from an unsupported older lineage must be handled according to `migration-guide.md`; do not manually stamp it.

### 4.4 Worker service

Continuous service:

```bash
systemctl --user daemon-reload
systemctl --user enable --now firecrawl-research-indexer.service
systemctl --user --no-pager --full status firecrawl-research-indexer.service
```

Foreground equivalent:

```bash
scripts/research-db worker \
  --batch-size 32 \
  --poll-seconds 5 \
  --lease-seconds 300 \
  --max-attempts 5
```

`research-db worker --once` handles at most one bounded batch. For a deterministic complete drain, use:

```bash
python3 scripts/drain_index_jobs.py --batch-size 64
```

The helper returns success only after a batch reports `claimed=0`; it fails closed on invalid output, worker errors, failed jobs, lease loss, or an exceeded batch bound.

### 4.5 Acquisition smoke test

```bash
RUN_ID="$(
  scripts/frun start 'Deployment smoke test' \
    --run-mode curated \
    --mode autonomous_local
)"
scripts/frun prepare "$RUN_ID"

scripts/fscrape 'https://example.com' \
  --research-run-id "$RUN_ID" \
  --json

scripts/frun assets "$RUN_ID"
scripts/research-db run-status "$RUN_ID"
scripts/research-db doctor
scripts/frun cancel "$RUN_ID" --reason 'deployment acquisition smoke complete'
```

This is deliberately a specialist acquisition smoke test, not the normal research workflow. `frun prepare` is required before direct provider acquisition; the smoke test cancels rather than fabricating curated selection or completion. Any failed authoritative preflight must occur before Firecrawl or network invocation.

## 5. Configuration variables

### 5.1 Core

| Variable | Purpose |
|---|---|
| `FIRECRAWL_RESEARCH_PYTHON` | Python executable used by `research-db` |
| `DATABASE_URL` | Authoritative PostgreSQL connection |
| `BLOB_ROOT` | Immutable content-addressed payload root |
| `FIRECRAWL_RESEARCH_RUN_ID` | Default `fr_<uuid>` for acquisition wrappers |
| `FIRECRAWL_INVOCATION_ID` | Deliberate retry invocation default |
| `FIRECRAWL_API_URL` | Firecrawl endpoint |
| `FIRECRAWL_API_KEY` | Firecrawl credential |

### 5.2 Qdrant and models

| Variable | Purpose |
|---|---|
| `QDRANT_URL` | Qdrant endpoint |
| `QDRANT_API_KEY` | Qdrant credential |
| `QDRANT_ALIAS` | Stable active alias |
| `EMBEDDING_URL` | OpenAI-compatible embedding endpoint |
| `EMBEDDING_API_KEY` | Embedding credential |
| `EMBEDDING_MODEL` | Embedding model identity |
| `EMBEDDING_REVISION` | Immutable embedding revision |
| `EMBEDDING_DIMENSION` | Expected vector dimension |
| `RERANKER_URL` | Reranking endpoint |
| `RERANKER_API_KEY` | Reranking credential |
| `RERANKER_MODEL` | Reranker identity |
| `GENERATIVE_URL` | OpenAI-compatible generative endpoint |
| `GENERATIVE_API_KEY` | Generative endpoint credential |
| `GENERATIVE_MODEL` | Explicit generative model identity; no implicit fallback |
| `FIRECRAWL_LLM_LOCAL_BASE_URL` | Local generative endpoint |
| `FIRECRAWL_LLM_LOCAL_MODEL` | Local model identity |
| `PAGE_FALLBACK_URL` | Optional service for pages that refuse Firecrawl; see `extraction-preflight-timeouts.md` |
| `FIRECRAWL_AUDIT_AUTO_SEMANTIC` | Automatic semantic audit control |

The current production embedding baseline is immutable except through an
explicit embedding-space migration:

| Parameter | Production value |
|---|---|
| Caller endpoint | `http://127.0.0.1:8004/v1/embeddings` |
| API model alias | `embed` |
| Underlying model | `Qwen/Qwen3-Embedding-0.6B` |
| Model revision | `97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3` |
| Vector dimension | `1024` |
| Pooling | `last_token` |
| Dtype | `float16` |
| Direct TEI endpoint | `http://127.0.0.1:8005` |

Firecrawl callers use the port `8004` compatibility proxy, not the direct TEI
port. The API alias does not define the embedding space; fingerprint it with
the immutable underlying model revision and the `1024`-dimension contract.

### 5.3 Derivations

| Variable | Purpose |
|---|---|
| `PARSER_VERSION` | Active parser identity |
| `NORMALIZATION_VERSION` | Active normalizer identity |
| `CHUNKER_VERSION` | Active chunker identity |
| `TOKENIZER_NAME` | Tokenizer for bounded passages and budgets |

## 6. Backup and restore

### 6.1 Backup

Stop writers or establish an equivalent consistent boundary.

```bash
systemctl --user stop firecrawl-research-indexer.service
pg_dump --format=custom --file=research.pg.dump "$DATABASE_URL"
find "$BLOB_ROOT" -type f -print0 | sort -z | xargs -0 sha256sum > blob-inventory.sha256
scripts/research-db status > status.json
scripts/research-db index-list > indexes.json
systemctl --user start firecrawl-research-indexer.service
```

PostgreSQL and `BLOB_ROOT` must be restored from the same logical boundary. Qdrant snapshots are optional acceleration.

### 6.2 Restore

1. Stop writers and workers.
2. Restore PostgreSQL.
3. Restore the matching `BLOB_ROOT`.
4. Verify schema and blobs.
5. Build a compatible Qdrant projection.
6. Drain all durable index jobs.
7. Reconcile and activate only a complete compatible index.
8. Restart the worker and run `doctor`.

```bash
scripts/research-db verify-blobs
scripts/research-db status
scripts/research-db index-build --current-config --all
python3 scripts/drain_index_jobs.py --batch-size 64
scripts/research-db reconcile-qdrant
scripts/research-db doctor
scripts/research-db index-activate '<index-id>'
```

Abort restore acceptance on failed/dead jobs, lease loss, missing blobs, missing or orphaned Qdrant points, or fingerprint mismatch.

### 6.3 Checking one run

```bash
scripts/research-db integrity 'fr_<uuid>'
```

This checks the stored evidence of the run and the bytes of every page it uses. Exit code 1 means that something is damaged; `domains` says what. See `run-integrity-export.md`.

## 7. Qdrant rebuild

```bash
scripts/research-db index-list
scripts/research-db index-build --current-config --all
python3 scripts/drain_index_jobs.py --batch-size 64
scripts/research-db reconcile-qdrant
scripts/research-db doctor
scripts/research-db index-activate '<index-id>'
```

Activation requires complete manifests, compatible schema, zero missing or orphaned expected points, and a successful probe. Preserve the prior collection for rollback.

```bash
scripts/research-db index-rollback '<prior-index-id>'
scripts/research-db index-prune --dry-run
```

Never prune the active or only verified rollback index.

## 8. On-demand and compatibility tables

Twelve PostgreSQL tables remain empty during ordinary autonomous `fresearch` runs because they back on-demand, governance, specialist-CLI, reconciliation, or historical-compatibility paths rather than the hot path:

| Table | Role |
|---|---|
| `operator_actions` | Durable `oa_...` approvals (used by `--curated` runs). |
| `candidate_budgets` | Candidate budget state for `fsearch` / `candidate-budget` CLI. |
| `candidate_rankings` | Policy-ranked candidate snapshots for `PolicyFSearchService`. |
| `research_run_holds` | Cooperative per-run hold locks (`run_hold.py`). |
| `audit_findings` | Persisted audit findings from `research-db audit`. |
| `evidence_exports` | Recorded `research-db export` bundles. |
| `qdrant_reconcile_runs` | `research-db reconcile-qdrant` history. |
| `qdrant_reconcile_issues` | Per-issue rows from `research-db reconcile-qdrant`. |
| `source_snapshots` | Explicit multi-snapshot provenance records. |
| `snapshot_diff_records` | Snapshot diff history across rescrapes. |
| `asset_promotions` | Explicit cross-run asset promotion records (`asset_promotion_store.py`). |
| `synthesis_stages` | Retained for historical self-synthesized runs and `completion_provenance` trigger compatibility (`synthesis_stages_terminal_provenance_guard`). |

Do not drop these tables manually; schema changes happen only through Alembic migrations.

## 9. Endpoint restart

For embedding or reranking outages:

1. stop the worker for an extended outage;
2. restart the endpoint with the same model identity;
3. run `endpoint-health` and `doctor`;
4. restart the worker or run the fail-closed drain helper;
5. verify no failed, dead, missing, or incompatible work remains.

```bash
scripts/research-db endpoint-health
scripts/research-db doctor
python3 scripts/drain_index_jobs.py --batch-size 32
```

A model revision or vector-dimension change requires a new index definition and collection.

For PostgreSQL restart, stop writers, restart PostgreSQL, verify `status` and `ingest-ready`, then restart the worker. For Qdrant restart, reconcile and rebuild if needed.

## 10. Interrupted-run recovery

For a normal controller-owned run, start with the public typed surface:

```bash
scripts/fresearch status 'fr_<uuid>'
scripts/fresearch continue 'fr_<uuid>'
scripts/fresearch result 'fr_<uuid>'
```

Use deeper specialist reads only when the typed result indicates a blocker or when debugging infrastructure:

```bash
scripts/research-db run-status 'fr_<uuid>'
scripts/finspect invocations --run 'fr_<uuid>'
scripts/finspect prompts --run 'fr_<uuid>'
scripts/research-db doctor
```

Retry uncertain identical *specialist* input with its original idempotency key and invocation identity. A stale lifecycle revision requires a fresh status read before any new mutation. Do not delete failed calls, edit ledger rows, or reconstruct controller lifecycle steps manually.

If the operation committed corpus and job records, drain and verify the run before adding more acquisition or finishing:

```bash
python3 scripts/drain_index_jobs.py --batch-size 64
scripts/research-db run-status 'fr_<uuid>'
```

A run that has ended cannot be put back to work; start a new one. The same goes for a changed objective.

Cancel explicitly:

```bash
scripts/frun cancel 'fr_<uuid>' --reason 'operator request'
```

## 11. PostgreSQL workflow recovery

`fresearch` is the normal deterministic control plane. Specialist `fsearch`, `fscrape`, and `finspect scrape-candidates` record provider-facing invocation state through PostgreSQL services. The deprecated `fsearch_smart` name delegates to `fresearch run` and owns no separate workflow. Successful completion is determined from committed authoritative records; no file-mediated completion handoff exists.

Diagnose:

```bash
scripts/research-db run-status 'fr_<uuid>'
scripts/finspect attempts --run 'fr_<uuid>'
scripts/research-db verify-blobs
scripts/research-db doctor
```

Replay retained search results without provider execution:

```bash
scripts/finspect search-responses --run 'fr_<uuid>'
scripts/finspect replay-search '<search-response-uuid>'
```

Select stable candidates:

```bash
scripts/finspect scrape-candidates '<candidate-uuid>' \
  --idempotency-key '<stable-key>'
python3 scripts/drain_index_jobs.py --batch-size 64
```

Explicit exports are presentation outputs only:

```bash
scripts/research-db export-invocation 'fc_<uuid>' --output invocation.json
scripts/research-db export-run 'fr_<uuid>' --output run.json
```

## 12. Release checklist

1. The `Merge gate` check passed on the exact commit being released.
2. `scripts/research-db migrate` works on a restored copy of the production database.
3. `scripts/live-smoke` passes against the live services.
4. Read the smoke run's claims and confirm that they answer the question. A
   satisfied status alone isn't enough.
5. The release notes list schema changes and how to roll back.

## 14. Destructive commands

### `reset-firecrawl-research`

Destroys configured PostgreSQL, Qdrant, and blob data. Use only after reviewing exact targets and backups. It expects a clean, current `main`;
`--any-branch` accepts another checkout and applies that checkout's migrations.

### `index-prune --force`

Review `--dry-run`, identify one exact inactive target, and preserve rollback coverage.

### Blob deletion

`verify-blobs` is read-only. Never manually delete a referenced digest. Orphan cleanup requires a reviewed bounded procedure and matching PostgreSQL backup.

### General safeguards

1. Stop writers and workers.
2. Resolve exact targets.
3. Capture PostgreSQL and blob recovery state.
4. Use dry-run where available.
5. Record actor, command, time, and result.
6. Run `doctor`.

## 15. Recovery drill checklist

### Full disaster recovery

- Restore matching PostgreSQL and `BLOB_ROOT`.
- Verify schema and hashes.
- Build Qdrant and drain all durable jobs.
- Reconcile and activate Qdrant.
- Start the worker.
- Retrieve a known bounded passage and resolve provenance.

### Index cutover recovery

- Build a second fingerprinted collection.
- Interrupt before activation.
- Resume and drain all jobs.
- Reconcile alias state.
- Complete or roll back.
- Prove compatible retrieval.

### Run recovery drill

- Interrupt after authoritative invocation start.
- Verify the persisted nonterminal state.
- For controller-owned work, resume from the typed public directive; for specialist operations, retry identical input only with the same idempotency key or close the failed attempt and create a new operation.
- Verify authoritative state and consume `fresearch result`; do not invent a low-level finish sequence for a normal controller run.

### Endpoint failure drill

- Stop an endpoint.
- Verify explicit failure or degradation.
- Restart with the same identity.
- Drain retryable work.
- Confirm no silent fallback.

See `recovery-drill-checklist.md` for evidence fields and `release-notes-rc9.md` for the compatibility and rollback boundary.

## Live smoke test

`scripts/live-smoke` checks the live services, then runs one small research
question end to end. It creates one labelled run in the live database.
