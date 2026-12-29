# Pipeline audit, 28 December 2026

The skill was run from start to finish against throwaway PostgreSQL, Qdrant,
Valkey and blob storage, with the real Firecrawl, search engines and local
models. The code was `main` at `c633dbaa` plus pull requests #406 and #407.

## Result

Seventeen ordinary questions were asked while every service was working:

| Outcome | Runs |
|---|---|
| Completed with a right, supported answer | 9 |
| Completed, but wrong, incomplete or self-contradictory | 3 |
| Failed | 5 |

**When one round of page reading is enough, the skill usually works. When it
needs a second round, it always fails.** Across the whole exercise, all 15
completed runs used one round, and all 6 runs that indexed a second round of
pages failed.

What worked well: splitting questions, sharing pages between them, exact-source
questions, citations (29 of 30 checked claims contained only numbers found in the
cited passage), blocking and resuming after an embedding outage, and running
without Valkey.

## Findings

Severity: **1** loses runs or gives wrong answers, **2** misleads or wastes work,
**3** is a smaller gap.

### Runs that fail

| # | Sev. | Finding | Cause |
|---|---|---|---|
| F1 | 1 | Every follow-up round fails with "completion membership is sealed". Examples: Intel's CEO, the Node.js LTS version, Canada's population. | The first `indexing` stage seals the evidence set. `reopen_completion_membership` exists in `asset_promotion_seal.py`, but nothing in `src` calls it. |
| F2 | 1 | Two processes continuing one healthy run make it fail permanently. | Losing the race raises a stale-revision error, which is recorded as a failed run instead of a harmless conflict. |
| F3 | 1 | A run killed while reading pages can fail for good when continued: "duplicate ingestion result ordinal". | `ingestion_batch_semantics.py` uses each search's own result number as the page number. Likely cause: two searches both supply number 1 when the pages are replayed. |
| F4 | 1 | Another killed run stays blocked with only `'run_id'` as the message. | When a coverage event already exists, `postgres_coverage.py` returns it without `run_id`, which `CoverageEvent.from_mapping` requires. |
| F5 | 1 | One invalid planner reply fails the whole run. | The model put the ID of one of the spec's completion criteria in the claim field. The spec had no claims, so no ID was valid there. The reply was asked for again up to three times and came back the same. It depends on the question's own IDs, so the same question fails every time. |
| F6 | 2 | A Qdrant outage blocks a run. | Indexing must finish before an answer is prepared, although answers are chosen from PostgreSQL text. Runs completed with no active vector index at all. |

### Answers that mislead

| # | Sev. | Finding | Cause |
|---|---|---|---|
| A1 | 1 | "Saturn has 18 confirmed moons", from an old press kit, was marked complete. NASA lists 293. | The better pages timed out (A2). Nothing asks whether a changing fact comes from a current source. |
| A2 | 1 | Eight of ten pages in that run timed out, including NASA and Wikipedia. | The 10 s "first byte" limit is really a limit on the whole page, because the Firecrawl CLI prints nothing until it has finished. The skill then asks again, while Firecrawl may still be working on the first request. One slow page delays the pages read alongside it. |
| A3 | 1 | Contradictory claims are both reported as "supported". The Kubernetes answer says service class does not decide eviction order, and also that it comes first. | Each claim is checked against its own passage only. Claims are never compared. |
| A4 | 1 | The "primary or controlling source" requirement means little. The model gave that label to a hosting company's blog and to an unrelated GitHub repository. | The model labels its own sources and code accepts the label. |
| A5 | 2 | The latest Python was given as 3.15; the current release was 3.15.3. | One passage per question, with no check that it answers at the detail asked. |
| A6 | 2 | A broad comparison was answered from one vendor page. | One claim and one passage per question, whatever its breadth. |
| A7 | 2 | A repeated question came back partial during a search outage, although the corpus held the answer. | The retained search sends the whole question to PostgreSQL, which requires every word to match, including "what" and "the". |

### Results that hide what happened

| # | Sev. | Finding | Cause |
|---|---|---|---|
| R1 | 1 | With Firecrawl unreachable or blob storage unusable, the run ends as "partial", as if it had searched and found little. | Search errors become "no candidates". The real error is only in the database. |
| R2 | 1 | A `self_synthesized` run completes, but neither `run` nor `result` returns the report. | The draft is stored in `synthesis_stages`; the public result has no field for it. |
| R3 | 2 | Some partial results lose their handoff with `'coverage_item_id'`. | The fallback in `handoff.py` reads `coverage_item_id` and `status`; the events hold `item_id` and `new_status`. |
| R4 | 2 | `research-db integrity` reports failure for a good default run. | It expects synthesis stages, which `host_handoff` skips by design. |
| R5 | 3 | Supported claims still say "pending evidence binding". | The text is set before binding and never updated. |
| R6 | 3 | With PostgreSQL down, the command prints a traceback instead of the documented result. | The error is not among those the command converts. |
| R7 | 3 | Model prompts are stored only as hashes. | A bad decision has to be reconstructed to be studied. |

### Deployment

| # | Sev. | Finding |
|---|---|---|
| D1 | 1 | The live indexing service still runs from the old clone, 14 commits behind `main`. |
| D2 | 2 | The Firecrawl host name stopped resolving to the local server during the exercise, so every search failed. |
| D3 | 2 | Firecrawl drops the date filter before calling SearXNG, so recency searches are not narrowed. SearXNG itself supports it. The skill still checks dates afterwards. |
| D4 | 3 | The exercise left 269 unreferenced blobs. Nothing cleans them up. |

The causes of F5, A2 and A7 were corrected after further checks. The work is planned in
[#409](https://github.com/fvanevski/firecrawl_skill/issues/409).

## Why the tests did not catch this

The suite has over 3,000 tests and they all pass. They mostly use one round of
pages, one process, and a stand-in model that always answers. Follow-up rounds,
killed runs and disagreeing sources are where the skill fails, and no test takes a
whole run through them.

## Proposed phase

Each step should start with a failing whole-run test for its findings.

1. **Runs finish.** F1 first: it caused four of the five failures. Then F2 to F5.
   *Done when* follow-up rounds complete, and runs killed at each stage and then
   resumed all finish or give a clear reason.
2. **Results tell the truth.** R1 to R4 and R6. *Done when* each service, taken
   down in turn, is named in the result, and a requested report is returned.
3. **Answers can be trusted.** Compare claims and report disagreements (A3), have
   code decide source authority (A4), require current sources for changing facts
   (A1), wait for slow pages instead of asking twice (A2).
4. **Answers are deep enough.** Several passages per question (A5, A6), and better
   retained search (A7).
5. **Fewer moving parts.** Decide whether vector indexing should stay in the path
   of an answer (F6).

Keep the seventeen questions as a repeatable scorecard. The baseline is 9 of 17.
D1 and D2 are quick fixes outside this repository and should come first.

## Limits of this audit

- Each question ran once, and web results vary, so the score is approximate.
- The runs used two lanes at a time, which may have added to the timeouts in A2.
- Approvals were not exercised: the ambiguous and curated runs paused correctly
  and were left there, because approvals need a person's decision.
- A page containing instructions to the model was prepared, but its run stopped
  before the model read it. Resistance to such pages is untested.
- The manual `frun` workflow, backups and restores, and long reports were not run.
