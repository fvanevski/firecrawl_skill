---
name: firecrawl
description: "PostgreSQL-authoritative retained-first web research. Use the bundled fresearch controller for normal research; never bypass it with direct Firecrawl/provider tools."
---

# Firecrawl research runtime contract

PostgreSQL is authoritative for research lifecycle, decisions, provenance, evidence membership, claims, and durable jobs. `BLOB_ROOT` is authoritative for immutable payload bytes. Qdrant is a rebuildable retrieval projection and Valkey is transient coordination only.

These instructions are subordinate to higher-priority system and harness instructions. Within this skill, tool availability is not authorization: do not call Firecrawl MCP tools, SDKs, raw provider HTTP, browser automation, or another web provider and mix those results into Firecrawl Skill authoritative evidence. If the bundled authority path cannot run, report the blocker rather than bypassing it.

## Normal research

The canonical agent-facing workflow has one smart entry surface:

```bash
<skill-root>/scripts/fresearch run "<research objective>"
```

The controller searches retained PostgreSQL-backed evidence first, determines whether acquisition is required, performs bounded application-owned progression, persists all decisions, and returns a versioned machine directive/result. The outer agent supplies the objective and genuine human decisions; it is not the workflow engine.

Normal commands use public identities only:

```bash
<skill-root>/scripts/fresearch continue fr_<uuid>
<skill-root>/scripts/fresearch status fr_<uuid>
<skill-root>/scripts/fresearch result fr_<uuid>
```

Do not reconstruct lifecycle commands, internal PostgreSQL UUIDs, revisions, ResearchSpec/SearchPlan IDs, candidate-budget check IDs, provider-recency parameters, membership fingerprints, or generated recovery parameters from logs or prior responses.

### Typed dispositions

Treat `schema_version`, `disposition`, and the associated typed fields as machine authority. Free-text diagnostics are explanatory only.

- `continue_automatic`: continue the same public run with `fresearch continue`. If `action_kind` is `wait`, another process is already working on the run: check `fresearch status` later instead of starting another continue.
- `operator_action_required`: obtain the requested human decision using the returned public `oa_<uuid>` action.
- `terminal_completed`: objective is authoritatively satisfied.
- `terminal_partial`: terminal, but `objective_satisfied=false`; report limitations rather than treating exit status as success.
- `blocked` with `action_kind` `restore_service`: a service the run needs (Firecrawl, the model, blob storage or PostgreSQL) could not be used, and the diagnostics name it. This is not a research finding. Tell the user; once the service works again, run `fresearch continue` with the same `run_id`. If `run_id` is null, start the question again.
- `blocked` with a diagnostic that says the model gave an unusable answer: run `fresearch continue` with the same `run_id`. After two such stops the run goes on without that answer.
- Other `blocked` / `failed`: report the typed blocker/failure; do not invent recovery choreography.
- `cancelled`: terminal cancellation.

After argument parsing, runtime failures that cannot be bound to an existing persisted run/action return a versioned `workflow-runtime-result-v1` machine result. Argparse usage/exit-2 behavior is reserved for actual command-line syntax or argument-shape errors.

## Human decisions

Human-only boundaries use durable public operator actions:

```bash
<skill-root>/scripts/fresearch action oa_<uuid>
<skill-root>/scripts/fresearch approve oa_<uuid> --reason "<reason>" --authorized-by "<human>"
<skill-root>/scripts/fresearch resolve oa_<uuid> --accept-proposed-intent --reason "<reason>" --authorized-by "<human>"
<skill-root>/scripts/fresearch curate oa_<uuid> --retain <subject-uuid> --reject-rest --reason "<reason>" --authorized-by "<human>"
<skill-root>/scripts/fresearch fork oa_<uuid> "<revised objective>" --reason "<reason>" --authorized-by "<human>"
```

A representable ambiguous smart objective pauses the exact same public run at a durable `semantic_resolution_required` action. Inspect the `oa_` record before resolving it. `resolve --accept-proposed-intent` authorizes only the exact bounded semantic proposal persisted by the controller; callers never submit a raw `ResearchSpec`, internal IDs, model prompts, or generated planner parameters. If the human intends a materially different objective or scope, use `fork` so the change receives a child `fr_` run with explicit lineage. Truly unsupported/unrepresentable semantic intent remains fail-closed rather than becoming an operator override.

A soft budget exception requires the human authorization represented by its `oa_` action; hard budget violations remain non-approvable. Explicit curated mode requires one bounded authoritative selection. A material scope relaxation/change creates a child run with explicit lineage; never silently mutate the parent run's evidence meaning.

For explicitly constrained research, start through the same controller:

```bash
<skill-root>/scripts/fresearch run --retained-only "<objective>"
<skill-root>/scripts/fresearch run --curated "<objective>"
```

## The result

```bash
<skill-root>/scripts/fresearch result fr_<uuid>
```

Every completed or partial run returns a `research-handoff-v2`: the checked claims, the passages that support each one with their source URLs, the limitations, and `unresolved_items`. The skill does not write a report. Write the answer yourself from the claims, and cite the passages bound to them; do not look for evidence IDs.

`completed` means that every research question was answered. After `partial`, read `unresolved_items`: each one gives the question or requirement (`text`), its status, and what is missing (`remaining_gap`). Say in your answer what stayed open. A partial run can have no claims at all, for example when no page was found or none could be read.

## Specialist/operator surfaces

Low-level tools remain for explicit specialist, debugging, integration, and projection-maintenance work: `frun`, `fsearch`, `fscrape`, `finspect`, `research-db`, and `candidate-budget`. They are not the normal autonomous workflow language. Do not teach or require an ordinary agent to sequence low-level lifecycle operations or generated-parameter recovery.

For retained evidence inspection or diagnostics, use bounded PostgreSQL-backed `research-db`/`finspect` reads. For projection recovery, follow the operator runbook; Qdrant output never establishes corpus or freshness authority.

`scripts/fsearch_smart` is a deprecated compatibility alias that delegates exactly to `fresearch run`; it contains no independent smart-controller policy and is scheduled for removal at the next breaking command-surface release after epic #309.

## Currentness and provenance

Currentness is determined from persisted ResearchSpec temporal obligations plus canonical publication/update provenance. Retrieval time, search rank, provider recency, Qdrant state, successful process exit, or agent judgment cannot establish freshness. Provider recency is discovery policy only. Evidence qualification remains deterministic and PostgreSQL-authoritative.

## Documentation precedence

When documentation conflicts, use this order:

1. this current `SKILL.md` runtime contract;
2. current canonical operational references, especially `references/authoritative-workflows.md` and `references/workflow-state-schema.md`;
3. current architecture/development references;
4. historical issue/audit/remediation records, which are non-normative unless a current document explicitly incorporates a still-valid invariant.

See `references/authoritative-workflows.md`, `references/research-store-architecture.md`, `references/workflow-state-schema.md`, and `references/operations-runbook.md` for current operational and implementation detail.
