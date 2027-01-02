# Authoritative workflows

This document defines current operational examples. `SKILL.md` is the active runtime contract. Historical issue/remediation documents are non-normative when they conflict with this file or `SKILL.md`.

## Canonical autonomous research

The normal agent supplies a high-level objective and lets application code own progression:

```bash
scripts/fresearch run "Research objective"
```

Persist the returned public `fr_<uuid>` only. Follow the typed disposition rather than free-text guidance:

```bash
scripts/fresearch continue fr_<uuid>
scripts/fresearch status fr_<uuid>
scripts/fresearch result fr_<uuid>
```

Do not insert low-level lifecycle operations between those commands. The controller performs retained-first review, bounded acquisition when required, evidence preparation, coverage evaluation, and completion progression through application services.

A terminal partial result remains partial and has `objective_satisfied=false`. Process exit `0` is not evidence that the objective was satisfied.

Passages selected in the retained review stay in play after acquisition: the final evidence step ranks them together with the newly fetched pages. A retained copy is left out when the run fetched the same page again or when a person rejected it.

When claim checking identifies missing official citations, follow-up searches use
the publisher's host or the named GitHub or GitLab repository. If no repository
is identified on a shared code host, the follow-up uses the owner's name and
question terms. Questions sharing a scope take turns contributing search terms
when the remaining search budget requires a combined query.

Comparisons with three or more questions and a primary-source requirement can
keep two searches for follow-up when the run has room for three acquisition
rounds. This leaves room to resolve a missing answer and then search for its
official source if claim checking still finds a gap. Earlier rounds also leave
room to read a page for each remaining follow-up when the page cap permits it.

## One process at a time

`fresearch` holds a run while it works on it (`run_hold.py`). A second `continue`
waits up to 2 seconds, then changes nothing and returns `continue_automatic` with
`action_kind` `wait`; `status` says the same. `frun finish` takes the same hold while it
checks the evidence of a curated run
and stops with an error if another process has it. Other `frun` commands, such as
`cancel`, `annotate`, or `finish --outcome partial` on an autonomous run, do not take the
hold: they can write while another process holds the run.

- **The holder is killed.** The hold is a PostgreSQL session lock, so it ends with the
  process and the next `continue` takes over at once. If the holder's machine vanished
  from the network, PostgreSQL drops the hold after about a minute.
- **The holder loses its database connection.** It can no longer save
  anything, and it also returns `wait`.
- **Another command changes the run meanwhile**, such as `frun cancel`. The holder stops
  and returns `blocked`, or the result if the run has ended. It does not mark the run
  failed.

## When a service is down

If Firecrawl, the model, blob storage or PostgreSQL cannot be used, the run stops where
it is (`outage.py`). The command returns `blocked` with `action_kind`
`restore_service`, names the service and exits with 75. The stop is treated like a kill:
nothing is recorded as a finding, no attempt limit is used up, and `continue` goes on
from the same place. If PostgreSQL was down before the run was created, `run_id` is null.

- **Searches.** The run stops if no search of a round works because Firecrawl cannot be
  reached, gives a gateway error or does not answer in time, or refuses us (401, 402,
  429). It also stops, at most twice, if Firecrawl rejects every search of the first
  round. If only some fail, or a later search is rejected by a working Firecrawl, the run
  goes on and the result lists them under `limitations`.
- **Pages.** One unreadable page is not an outage. The run stops if Firecrawl cannot be
  reached. No reply in time, a gateway error (502, 503, 504) or a dropped connection may
  also be the page's own fault. That stops the run, at most twice, only if it happens to
  every page of the round. After that the pages count as unreadable. If something is
  still missing at the end, the result names the pages that could not be read.
  For discovered pages, one URL per domain probes Firecrawl and, when eligible,
  PageFallback before the other URLs on that domain start. If the probe leaves a
  page-level HTTP 403 or 429, subsequent discovered URLs on that domain are
  recorded as `domain_scrape_blocked` without fetching them. A successful probe
  lets sibling pages run in parallel. Explicitly required URLs get their own
  attempt, and Firecrawl service outages still follow the rules above.
- **The model.** No reply after three tries is an outage. A refused request (HTTP 400, 413
  or 422) or an unusable answer is not. An unusable answer about the evidence returns
  `blocked` with exit code 1, and `continue` asks again. After two such stops the run goes
  on without it: it searches the web if it was reading stored pages, and otherwise ends as
  `partial` and says why.
- **Qdrant and the embedding service** are not needed for an answer
  (`evidence-lock.md`).

The limits of two are in `run_pauses.py`. A service that cannot be reached at all has no
limit.

The signal is a `BaseException`, so that no broad `except Exception` can turn an outage
into a result. It is raised only in `fresearch` and in the curated `frun` commands, which
print `ERROR:` with the service and also exit with 75. Every other `frun` and `research-db`
command does the same if PostgreSQL cannot be reached.

## The result

```bash
scripts/fresearch result fr_<uuid>
```

`result` returns a `research-handoff-v2` for every completed or partial run, also for
one that was started with `frun`. It only reads. `handoff.py` builds it:

- **Claims, passages and bindings** come from the latest evidence packet, with the
  coverage snapshot that was sealed with it. A run that ended before any evidence was
  checked has none, and says so in `limitations`.
- **`unresolved_items`** lists every question and requirement that is not satisfied, with
  its text and what is missing.
- **`authority`** gives the packet and coverage hashes. For a completed run the records
  behind them are verified again (`completion-provenance.md`); if that fails there is no
  handoff and the run is reported as blocked.

The skill does not write reports. The agent that asked writes its answer from the
claims. (Until December 2026 `--delivery-mode self_synthesized` had the local model write
one. Such runs can still be read, and an unfinished one finishes without a report.)

## Operator actions

When the directive is `operator_action_required`, inspect the returned public action:

```bash
scripts/fresearch action oa_<uuid>
```

Only a run started with `--curated` asks for one: a person chooses the pages it may use.

```bash
scripts/fresearch curate oa_<uuid> --retain <subject-uuid> --reject-rest --reason "curated evidence" --authorized-by "operator"
```

Then continue the run. Nothing else waits for a person:

- **Unclear wording.** The model takes the most likely meaning. What it assumed is listed under `objective_authority` in the handoff.
- **Dates.** The model copies the period from the question and the program works out the dates from today's date. Dates in a question are one of: published in a period, published or updated in a period, an event in a period, or the state on a day. Only the first two limit which pages count. A question cannot ask for a publication period and a separate update period at once; use two questions.
- **No page with a date in the period, or a named page that cannot be used.** The run ends `partial` after its last round, and the handoff's `limitations` give the reason.
- **Limits on pages considered and pages read.** Going over one fails; there is no exception to approve.

To change an objective, start a new run. A question that an older version left waiting is closed as `superseded` by the next `continue`, and the run goes on.

## Continuing after an interruption

A new run and an interrupted one take the same path. `fresearch continue` looks at
the run's saved state and does what is left:

| Stopped while | What happens on continue |
|---|---|
| Searching | Searches already answered in this round are read back, not repeated. The pages are chosen once, from all of them. |
| Reading pages | The saved page selection is the list of work. Pages with a finished attempt are skipped, whether they were stored or unreadable. |
| Preparing evidence | It is prepared again from the start, until an `evidence.prepared` event says it is done for this lock. |
| Waiting for the model | It is asked again under a new key. The interrupted call is marked `cancelled` when the run ends. |
| Finishing | The evidence is kept, and only the last steps are repeated. |

Everything about one page (its attempt, its text, its index jobs and its coverage
events) is saved in one transaction, so a page is stored whole or not at all. Only
the page being read or saved when the run stopped can be fetched twice.

A run and its settings are also created together, so every run that exists can be
continued.

## Retained-only and curated research

Use high-level policy at run creation rather than outer-agent lifecycle choreography:

```bash
scripts/fresearch run --retained-only "Research objective"
scripts/fresearch run --curated "Research objective"
```

Retained-only never opens provider acquisition. Curated mode pauses at the durable `oa_` selection boundary and controller-owned progression resumes after the human submission.

## Specialist direct acquisition

`frun`, `fsearch`, `fscrape`, `finspect`, `research-db`, and `candidate-budget` remain supported specialist/operator/debug surfaces. They are not the canonical autonomous workflow and are intentionally omitted from normal agent choreography here. Consult the dedicated lifecycle/runbook references before using them for explicit low-level integration work.

Direct Firecrawl MCP/SDK/raw-HTTP/provider calls are never an alternate authoritative skill path.

## Projection recovery

Qdrant is rebuildable and cannot become workflow/corpus authority. For an operator-directed projection rebuild:

```bash
scripts/research-db index-build --current-config --all
python3 scripts/drain_index_jobs.py --batch-size 64
scripts/research-db reconcile-qdrant
scripts/research-db index-activate <index-id>
```

Verify PostgreSQL job/manifest completion before activation.

## Authority summary

- PostgreSQL: workflow, provenance, specs/plans, decisions, evidence membership, claims/bindings, durable jobs.
- `BLOB_ROOT`: immutable payload bytes.
- Qdrant: rebuildable vector projection.
- Currentness: ResearchSpec obligations plus canonical publication/update provenance, never retrieval time or agent judgment.
