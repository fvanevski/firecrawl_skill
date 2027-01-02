# Acquisition capability boundary

This document describes the **final post-#269 topology**. Migration facades are
not part of the supported package architecture; Git history preserves their
former compatibility rationale.

## Authority

- PostgreSQL owns run lifecycle, acquisition records, idempotency, provenance,
  candidate identity, and corpus persistence state.
- `BLOB_ROOT` owns immutable content-addressed provider/corpus bytes.
- Qdrant is a rebuildable projection and Valkey is transient coordination.
- Acquisition fails closed before provider construction when database/schema,
  privilege, run-state, revision, or blob-root authority is invalid.
- Search discovery never performs an implicit scrape. Candidate extraction is a
  distinct bounded operation.

## Canonical owners

| Responsibility | Final owner |
|---|---|
| Acquisition authority/preflight | `research_store.acquisition.authority` |
| Models | `research_store.acquisition.models` |
| Provider ports | `research_store.acquisition.ports` |
| Search application/persistence policy | `research_store.acquisition.service` |
| Candidate ranking/budget policy | `research_store.acquisition.candidate_ranking` |
| Target classification | `research_store.acquisition.classifier` |
| Direct-scrape application policy | `research_store.acquisition.direct_scrape_application` |
| Bounded Firecrawl search/scrape adapter | `research_store.acquisition.adapters.bounded_firecrawl` |
| Metadata-only search adapter | `research_store.acquisition.adapters.firecrawl_search` |
| Direct Firecrawl scrape adapter | `research_store.acquisition.adapters.firecrawl_scrape` |
| Production service construction | `research_store.composition` |
| Production bounded extraction leaf | `research_store.production_topology` |

The acquisition package initializer is intentionally inert. Application modules
consume ports and do not import concrete adapters. Concrete provider selection
occurs at `composition` or the narrowly constrained `production_topology` leaf.

### Which pages count as evidence

GitHub and GitLab file pages (`/blob/`) are fetched through their raw link,
because the file itself is often missing from the page. The page URL stays the
recorded source, and the link that was fetched is kept as `fetchedURL`.

A page can load with status 200 and still hold no evidence. When its visible text
is at most 1,500 characters, wording that asks for cookies, a security check or
another browser is refused as `anti_bot`, and a page that opens with "404" or
"page not found" is refused as `http_error` with the reason `not_found_page`.
Longer pages are kept, so an article about CAPTCHAs is not mistaken for one.

## Removed compatibility identities

Final topology contains no flat `acquisition_authority.py`,
`acquisition_service.py`, `bounded_acquisition.py`, or `direct_scrape_service.py`,
and no `acquisition.direct_scrape` builder facade. Repository callers must import
the canonical owner above. A repository-internal historical import is not a
reason to recreate a facade.

## Behavioral invariants

Direct scrape ordering remains:

```text
preflight
-> privilege validation
-> persisted invocation/candidate resolution
-> adapter construction
-> provider invocation
```

`AcquisitionService` cannot choose a concrete provider when directly
constructed. `BoundedExtractionStage` consumes `CandidateScrapeAdapter`.
`DirectScrapeService` consumes an injected adapter factory. Existing authority,
idempotency, retry, bounded-timeout, redaction, cancellation, persistence, and
provenance semantics remain behavioral test authority.

## Temporal candidate authority

Issue-307 remediation separates **temporal discovery** from **temporal evidence
authority**. The invariants that bound acquisition are:

- **Provider recency is discovery-only.** A bounded discovery `tbs` window
  narrows *which documents are fetched*. It never qualifies a passage. Exact
  local discovery semantics are persisted independently of the `ResearchSpec`;
  a provider projection may be a coarser non-narrowing superset (`qdr:5d` may
  project to `qdr:w`) or may be left unbounded when no safe provider bound
  exists. Neither case weakens local evidence qualification.
  A self-hosted Firecrawl that searches with SearXNG drops this window unless it
  is patched to pass it on as `time_range`, and some search engines ignore it
  even then. So never read "searched with `tbs`" as "the results are recent".
- **Search source/category routing and metadata passthrough.** Acquisition
  adapters support optional `sources` (e.g., `web`, `news`, `web,news`) and
  `categories` (e.g., `research`) forwarded to Firecrawl `--sources` and
  `--categories`, included in the request envelope and idempotency key when set.
  Search-result `publishedDate`, `engines`, and `score` fields from SearXNG are
  preserved in raw candidate items and `backend_metadata`, with `publishedDate`
  normalized as an explicit provider publication signal before scraping.
- **Candidate admission is response-scoped and immutable.** First execution
  evaluates temporal authority against the exact persisted
  `search_response.responded_at` and persists one
  `acquisition.temporal_admission` event keyed to that response. An idempotent
  replay reuses that event snapshot; it never re-evaluates the older response
  against a canonical candidate row that a later response may have updated.
- **Publication and update provenance are distinct.** Explicit
  `datePublished`/publication metadata may establish publication authority.
  Explicit `dateModified`, update metadata, bounded page-visible `Updated`/`Last
  updated` markers, and HTTP `Last-Modified` are retained as update/modification
  signals, never publication signals. `Last-Modified` remains identified as an
  HTTP-header signal rather than being upgraded to stronger page metadata.
- **A date written on the page counts when it has a label.** If a page gives no
  date in a stricter form, a line that starts with `Published`, `Released`,
  `Release date`, `Updated`, `Last updated`, `Last modified` or `Date modified`
  and a full date is read (source `page_text_label`). Two different dates under
  the same kind of label leave the page undated, and so does a date inside a
  sentence. A publication or release date counts only within the first ten lines
  of text; further down it belongs to another article or to a product. `Released`
  and `Release date` do not count in a table either.
  A labelled date gives way to any other date for the page.
- **Cross-source disagreement fails closed by instant, not text.** Candidate,
  request, and document publication/update observations are reconciled without
  precedence guessing. Equivalent aware timestamp strings with different UTC
  offsets corroborate one canonical UTC instant while retaining their raw
  provenance. Genuinely distinct instants, an explicit invalid signal, or a
  previously known explicit conflict produce unknown authority plus
  conflict/invalid provenance; a later valid signal does not erase the conflict.
- **Live-blog/post temporal evidence remains granular.** Nested JSON-LD entries
  are traversed under hard bounds and their per-entry publication/update
  provenance is retained in `structured_temporal_segments`. Conflicting post
  timestamps are not collapsed into a fabricated page-level timestamp. The
  existing corpus/chunk model does not invent a chunk timestamp when the source
  does not expose a deterministic chunk-to-post binding.
- **Generic dates remain hints only.** Provider-generic `date`, URL-embedded
  dates, retrieval time, and discovery recency never become publication or
  update authority merely because they parse as dates.
- **Semantic basis controls pre-scrape admission.** An old publication plus a
  recent authoritative update can satisfy a freshness-oriented candidate check,
  while that same candidate remains ineligible for a strict publication window.
  Known ineligible candidates are skipped before scrape budget is consumed;
  unknown candidates may remain bounded investigative candidates but cannot
  satisfy required temporal coverage until authority exists.
- **LLM triage cannot override deterministic ineligibility.** Candidate cards may
  expose bounded deterministic temporal assessment for relevance/source
  suitability reasoning. A model decision cannot resurrect an `ineligible`
  candidate.
- **No automatic scope relaxation.** When authoritative passages cannot satisfy
  a persisted `ResearchSpec`, coverage diagnostics classify the gap and never
  mutate the spec. `automatic_scope_relaxation` is always `False`; relaxing the
  temporal scope requires a persisted `ResearchSpec` revision, not an evidence
  waiver or in-run widening.

Canonical owners are `research_store.temporal_candidate` (bounded explicit
signal extraction and normalization), `research_store.temporal_corpus`
(cross-source reconciliation and ingestion provenance),
`research_store.candidate_temporal_policy` (ResearchSpec-based candidate
assessment), `research_store.temporal_coverage` (typed gap diagnostics), and
`research_store.plan_recency` (discovery-only recency planning).

## Validation

Final acceptance requires:

1. physical absence of the migration facades;
2. AST/reference census showing no source/test/operator import or dynamic patch
   target points at them;
3. focused acquisition authority/service/fsearch/fscrape tests;
4. package/wheel isolation without `scripts/` runtime modules;
5. changed-scope and full-project Pyrefly with no baseline/config weakening;
6. response A -> candidate mutation by response B -> replay A stability under
   repository-sanctioned disposable PostgreSQL; and
7. disposable PostgreSQL/Qdrant validation through
   `scripts/disposable-test-services`, never persistent personal services.

See `references/issue-269-final-cleanup.md` for the exact handoff and deletion
ledger, and `references/audit-remediation-307.md` for the temporal smart-search
acceptance map.
