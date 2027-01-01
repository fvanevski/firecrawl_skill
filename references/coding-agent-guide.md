<!-- @format -->

# Coding Agent Guide

Authoritative implementation guide for agents modifying the Firecrawl Research Skill.

## Table of contents

1. [Architecture overview](#1-architecture-overview)
2. [Authority boundaries](#2-authority-boundaries)
3. [Execution modes](#3-execution-modes)
4. [Budget policy](#4-budget-policy)
5. [Coverage-led research](#5-coverage-led-research)
6. [State machine](#6-state-machine)
7. [Extraction and derivations](#7-extraction-and-derivations)
8. [Retrieval and evidence](#8-retrieval-and-evidence)
9. [The result](#9-the-result)
10. [Embedding microbatching](#10-embedding-microbatching)
11. [Model endpoints](#11-model-endpoints)
12. [Configuration variables](#12-configuration-variables)
13. [Coding conventions](#13-coding-conventions)
14. [Testing guidance](#14-testing-guidance)

## 1. Architecture overview

```text
Host agent or user
  -> scripts/fresearch public controller
     -> persisted semantic ResearchSpec/SearchPlan authority
     -> retained-corpus review
     -> PostgreSQL-authoritative acquisition when needed
        -> Firecrawl provider transport after preflight
        -> PostgreSQL workflow, provenance, identities, evidence, and jobs
        -> BLOB_ROOT immutable provider bytes
        -> Qdrant rebuildable projection
     -> bounded terminal result / host handoff
```

Primary entry points:

| Entry point | Role |
|---|---|
| `scripts/fresearch` | canonical normal-agent controller and typed result/action surface |
| `scripts/fsearch_smart` | deprecated exact compatibility delegate to `fresearch run`; no independent policy |
| `scripts/fsearch` | specialist authoritative search plus optional bounded extraction |
| `scripts/fscrape` | specialist authoritative direct URL extraction |
| `scripts/finspect` | database-native history, replay, candidate selection, attempts, and bounded inspection |
| `scripts/frun` | specialist run lifecycle operations |
| `scripts/research-db` | schema, retrieval, projection, export, and diagnostics |
| `scripts/live-smoke` | one end-to-end check against the live services |

## 2. Authority boundaries

### Target A

- PostgreSQL owns workflow, invocation, provenance, corpus identity, evidence, audit, and job truth.
- `BLOB_ROOT` owns immutable provider payload bytes referenced by digest.
- Qdrant is a replaceable projection.
- Ephemeral files are never runtime authority.

Do not migrate payload bytes into PostgreSQL, add a second workflow store, or treat a presentation export as an input without an explicit future-target issue.

### Deterministic authority

Deterministic code owns identity allocation, schema validation, content hashing, state transitions, budget enforcement, transaction boundaries, index activation, and failure ordering.

Semantic systems propose research scope, query plans, relevance, coverage, evidence roles, and drafts. Their outputs must be versioned, schema-validated, reference-validated, and committed through deterministic services.

A model call that returns IDs must limit them in its reply schema with `allow_only_ids` (`semantic_service.py`). The prompt contains other IDs, and the model sometimes copies one of those. Keep the check after the reply as well.

If every attempt at a search plan is unusable, `semantic_query_proposals` searches for the questions as they are written, and the result says so under `limitations`. A model that cannot be reached is still a failure.

### Fail-closed acquisition

The preflight must validate configuration, schema head, writable privileges, `BLOB_ROOT`, and run eligibility before constructing or invoking Firecrawl. Tests must prove the provider adapter and network log remain untouched on every preflight failure.

## 3. Execution modes

- `agent_led`: host supplies semantic decisions.
- `autonomous_local`: configured local model supplies semantic decisions.
- `deterministic_debug`: fixtures supply semantic decisions.

Persistence rules do not vary by mode. The current public `fresearch` surface has no standalone dry-run/spec-skeleton workflow; deterministic-debug semantics are exercised through the same versioned controller/service contracts rather than a second preview controller.

Mode changes are append-only compare-and-swap operations and invalidate affected semantic artifacts without deleting provenance.

## 4. Budget policy

`BudgetPolicy` maps validated semantic scope to versioned hard caps. Objective length is not a policy input.

| Tier | Search branches | Results per branch | Extraction attempts | Success target |
|---|---:|---:|---:|---:|
| focused | 2 | 15 | 8 | 6 |
| standard | 3 | 25 | 18 | 12 |
| intensive | 5 | 40 | 36 | 25 |

User limits may tighten but not exceed policy. Persist immutable budget snapshots. Search calls, extraction attempts, successes, retries, and live-validation provider processes consume their documented budgets.

## 5. Coverage-led research

Normal progression is controller-owned: semantic scope is validated and persisted, retained evidence is evaluated first, and provider acquisition opens only when authoritative coverage requires it. The host follows typed `fresearch` dispositions and durable `oa_<uuid>` actions rather than constructing lifecycle commands.

Create coverage items before acquisition. Every additional query or extraction must identify:

1. the unresolved gap;
2. expected contribution;
3. resource cost;
4. proposing semantic authority;
5. deterministic authorization.

Stop based on coverage, not page count, word count, or iteration count. Failed extraction produces explicit attempt state and a bounded pivot, not silent replacement.

## 6. State machine

```text
created -> planning -> corpus_review -> acquiring -> extracting -> indexing
-> coverage_review -> retrieving -> synthesizing -> validating
-> completed | partial | failed
```

Cancellation is explicit from nonterminal states. All mutations use lifecycle revision and idempotency keys. A run that has ended stays ended.

Wrapper code may advance only the states its operation reaches. It must not fake completion or infer state from non-authoritative layers.

## 7. Extraction and derivations

```text
provider bytes
  -> immutable snapshot digest
  -> versioned normalized document
  -> blocks
  -> chunks
  -> embedding manifest and PostgreSQL job
  -> fingerprinted Qdrant point
```

Use `rederive` for parser, normalizer, tokenizer, or chunker upgrades. Never manufacture a new snapshot for unchanged provider bytes.

Structured extraction must validate against the requested schema before successful document ingestion. Preserve invalid payload provenance as a failed attempt.

Explicit exports:

```bash
rtk proxy "<skill-root>/scripts/research-db" export-invocation "fc_<uuid>" --output invocation.json
rtk proxy "<skill-root>/scripts/research-db" export-run "fr_<uuid>" --output run.json
```

Exports are not runtime inputs.

## 8. Retrieval and evidence

Retrieval combines PostgreSQL lexical candidates, compatible Qdrant dense candidates, reciprocal-rank fusion, and local reranking. On fingerprint mismatch, skip dense query embedding, remain lexical, and report unhealthy projection state.

The lexical search (`search_lexical`) finds the passages that hold at least half of what a question asks about, where a rare word counts for more than a common one, and ranks them with the BM25 score in `passage_ranking.py`. New pages are ranked with the same score; once a run acquires pages from the web, freshly acquired passages rank ahead of retained backfill (while prior-round answering passages stay first), and each fresh page's opening passage is included right after the per-page best pass so long reverse-chronological release pages keep their latest entries visible without demoting deep reference matches. Before it searches the web, a `fresearch` run looks for its answer this way in pages read during the last 7 days (`SAVED_PAGE_MAX_AGE`); older ones may be out of date and are read again. A page that turns out unchanged counts from its latest reading. PostgreSQL keeps `node.js` and `3.15.3` as one word each, so a part of such a word in a question also matches the whole. This needs neither Qdrant nor the reranker.

In a store with only a few pages, a question word that none of them contains weighs the most and can hide a saved answer. The run then searches the web. The same weight keeps an unknown topic from matching the wrong page, and other weights did no better overall.

```bash
rtk proxy "<skill-root>/scripts/research-db" search-assets "<query>" --limit 20
rtk proxy "<skill-root>/scripts/research-db" inspect-asset "<candidate-id>"
rtk proxy "<skill-root>/scripts/research-db" fetch-passages "<candidate-id>" --max-tokens 2000
```

History and retained provider replay use `finspect`. `finspect prompts --run <fr_id>` shows what each model call was asked and answered. Candidate selection uses stable candidate UUIDs. Bounded outputs enforce record, byte, character, and tokenizer limits with scope-bound opaque cursors.

A result rests only on evidence packets. Every claim must resolve to packet passages. Unsupported, contradictory, qualifying, stale, or insufficient evidence remains explicit.

Before a claim counts as an answer, a second model call compares it with its passages, the question and today's date. It first names what the passages do not state, then says whether what they do state answers the question. If not, the claim is recorded as `unsupported` and the question stays open: a true statement about another date, version or person is no answer.

If a claim answers the question but also says things its passages do not state, a third call takes those out, and the corrected claim is checked once more. There is one correction, never a second. The claim's `uncertainty` says what was left out. Doubts that remain about an answer that passed are not shown: none of the 15 examined was right. A claim about the present is refused when its own passages give a past date on which that state ended. When a cited source contradicts an answer that is kept, the result says so under `limitations`.

The same call compares each claim with every passage in the packet, not only the cited ones. The model reports what each passage says, for which date, and whether both can be right. Code decides from that, because the model often described a disagreement and then denied it. If another page gives a different answer about the same thing, the claim is recorded as `contradicted`. If a newer page gives another answer to something that changes, it is `unsupported`. Either way the question stays open, and the claim's `uncertainty` and bindings name both sides. An older or undated page does not dispute a dated answer about something that changes. A question that names its pages is not compared with other pages.

When the spec requires a primary or controlling source, the same check names the organisation responsible for the fact, its publishing sites or repositories, and which pages it issued. Code matches the stored host (and repository path on shared code hosts), so versioned documentation paths on the same official host still count while an archived user message with `issued=false` does not. When a factual claim has no single controlling issuer (for example general-knowledge or conceptual comparisons where `owning_organization` is `none` and `official_sites` is empty), the claim is recorded in `unowned_claims` and does not block completion. Only supporting citations can satisfy the source requirement, and in multi-question runs every answered question must cite a verified primary source for the requirement to be satisfied. A supported answer from a third party is still returned, with an open source requirement if no qualifying citation was found.

Primary-source verification is separate from dispute reporting: general encyclopedias (such as Wikipedia or Britannica) never count as a primary owner, and disagreements remain `contradicted` (or `unsupported` when a newer page supersedes a changing fact) with both sides shown rather than being silently settled by a primary citation. Questions that name their pages keep their existing scope.

For a question about a changing fact today, the check dates what the passage actually says. A more recent page can repeat an older number. The page's publication date can help assess the age of a supporting citation, but the comparison uses the date tied to the value in the text. If all supporting evidence is more than two years old, the answer remains visible with an open question that explains the age. An undated official source can still answer. A changing answer backed only by undated secondary sources stays open when a primary source is required. These rules use the existing passage comparison and follow-up search. They leave lasting facts and questions about a named point in time alone.

Explicit documentation build stamps are stored as build dates. An update signal that repeats a known build date cannot qualify as a content update. A transport timestamp with no identifiable build marker has the usual transport provenance. Previously stored provider responses are immutable.

The packet therefore holds the cited passages and as many of the best others as its token limit allows. The hand-off shows only the passages that a claim is bound to. If there are more than 256 bindings to show, it groups them by claim and relationship and uses the lowest confidence in each group. The group includes every passage from its bindings.

A disputed answer gets no follow-up search. Its coverage item becomes `contradicted`, and a run whose only open questions are disputed ends as partial. In four live runs, more rounds never settled a dispute; twice they hid it. An answer disputed among pages kept from earlier runs still gets the planned web search first, because those pages may be out of date.

Measure a change to this check with `scripts/score-answer-check` (see `testing.md`).

## 9. The result

The skill returns checked claims with their sources and does not write reports. `handoff.build_handoff` is the only builder: it reads the evidence packet and its coverage snapshot, and gives every completed or partial run the claims found and the items still open. `completion_provenance` proves what a completed run rests on. See `authoritative-workflows.md` and `completion-provenance.md`.

## 10. Embedding microbatching

Workers:

1. claim PostgreSQL jobs with `FOR UPDATE SKIP LOCKED`;
2. record lease token, owner, expiration, and attempt;
3. group only compatible index definitions;
4. idempotently upsert Qdrant;
5. complete exact manifests with current lease tokens.

Partial batch failure commits successful jobs and leaves failed jobs retryable. Expired final attempts become dead. Stale workers cannot overwrite reclaimed attempts.

## 11. Model endpoints

No endpoint outage may silently switch to an unconfigured remote service.

```bash
rtk proxy "<skill-root>/scripts/research-db" endpoint-health
rtk proxy "<skill-root>/scripts/research-db" doctor
```

Qdrant loss must be recoverable through index rebuild.

## 12. Configuration variables

Normative definitions are in `operations-runbook.md`.

Key variables:

- `DATABASE_URL`
- `BLOB_ROOT`
- `QDRANT_URL`, `QDRANT_API_KEY`, `QDRANT_ALIAS`
- `EMBEDDING_URL`, `EMBEDDING_MODEL`, `EMBEDDING_REVISION`, `EMBEDDING_DIMENSION`
- `RERANKER_URL`, `RERANKER_MODEL`
- `GENERATIVE_URL`, `GENERATIVE_MODEL`
- `FIRECRAWL_API_URL`, `FIRECRAWL_API_KEY`
- `FIRECRAWL_RESEARCH_RUN_ID`, `FIRECRAWL_INVOCATION_ID`
- `FIRECRAWL_LLM_LOCAL_BASE_URL`, `FIRECRAWL_AUDIT_AUTO_SEMANTIC`

Never print resolved secrets.

## 13. Coding conventions

- Keep shell launchers thin and typed Python services authoritative.
- Use `rtk proxy` only at the outer agent-visible boundary.
- Add type annotations to public functions.
- Preserve stable versioned schemas and bounded public output.
- Use canonical JSON and deterministic ordering where output is compared or exported.
- Reuse idempotency keys only for identical retries; reject conflicts.
- Surface partial and failed stages with nonzero exit status.
- Keep Target A boundaries unless the assigned issue explicitly changes them.
- Avoid adjacent cleanup, formatting churn, or speculative redesign.

## 14. Testing guidance

Every acquisition change requires focused tests for:

- invalid/missing database, schema, privileges, blob root, and run;
- zero provider/network activity after failed preflight;
- idempotent replay and conflicting-key rejection;
- provider response crash windows before and after commit;
- item-level partial failure;
- stable response and candidate selection;
- structured extraction validation;
- bounded inspection and cursor scope;
- blob integrity;
- worker lease expiry and restart;
- Qdrant deletion, rebuild, activation, and rollback;
- explicit export reproducibility;
- monitored temporary storage purity.

Run:

```bash
ruff check .
ruff format --check .
pyrefly check
scripts/run-tests
```

`scripts/run-tests` supplies disposable databases; see `references/testing.md`. Use `scripts/live-smoke` to check the live services.
