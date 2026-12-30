<!-- @format -->

# Checking and exporting one run

PostgreSQL holds the record of a run and `BLOB_ROOT` holds the page bytes. Two commands read them offline. Neither changes anything, and Qdrant is not consulted.

## Commands

```bash
scripts/research-db integrity 'fr_<uuid>'                      # can the records be trusted?
scripts/research-db export-run 'fr_<uuid>' --output run.json   # the whole record, bounded
scripts/finspect prompts --run 'fr_<uuid>' [--stage NAME]      # what the model was asked and answered
```

`integrity` (also `scripts/frun integrity`) prints its verdict as `integrity-v2` JSON. It exits 1 for `failure`, 75 if PostgreSQL or `BLOB_ROOT` cannot be used, and otherwise 0. `export-run` writes `export-run-v2`. It leaves out the transaction time, so the same stored state gives the same bytes.

## Model prompts

Each row in `semantic_calls` keeps the system and user prompt that were sent, in `request`. A retry adds a correction to the user prompt; that text is kept with the attempt. `finspect prompts` puts them together for each attempt, next to the answers and errors. `matches_recorded_hash` compares the prompt with the hash taken when it was sent. It is `null` for calls from before prompts were stored.

Secrets are removed once, before a prompt is sent, and the text is stored as it was sent:

- **The tool's own credentials** are always removed: the value of every setting whose name ends in `KEY`, `TOKEN`, `SECRET` or `PASSWORD`, and the password in every address, if it has at least 8 characters. This covers the forms that JSON and web addresses give them, and the correction that a retry adds. A credential that is an ordinary word, such as the database password `postgres`, is therefore removed from every page about that subject. Use a password that is not a word.
- **Secrets in the text of a page** are removed by pattern, as far as they can be recognised: values that follow a telling name (such as `password`, `client_secret`, `HF_TOKEN`), also in quotes and in JSON; passwords in addresses; `Authorization` and `Cookie` headers; private key blocks; and keys with a well-known shape (such as `sk-…` or `ghp_…`). A secret without such a name or shape stays in the prompt.

## One PostgreSQL snapshot

Every export is assembled inside one `REPEATABLE READ, READ ONLY` PostgreSQL transaction. The artifact reports the transaction isolation/read-only mode. All lifecycle, provenance, membership, job, synthesis, and terminal-decision sections therefore describe one consistent database snapshot rather than a sequence of independently changing observations.

The exact index census additionally uses the existing single-statement `census_index_jobs()` production seam. It is supplied only the checkpoint/sealed completion membership and persisted index-definition fingerprint. The census never uses Qdrant point counts to classify completion.

## Bounded section envelope

Potentially large collections use this envelope:

```json
{
  "exact_count": 1376,
  "items_limit": 50,
  "items": [],
  "sha256": "<deterministic digest of the complete safe row stream>",
  "truncated": true
}
```

`exact_count` is exact even when `items` is truncated. `sha256` covers the complete recursively redacted/bounded row stream in deterministic query order. Nested lists are separately bounded at 25 entries and long strings at 2,000 characters; their envelopes retain exact length/count plus deterministic SHA-256. The default limits are emitted in the artifact.

The artifact includes bounded run-scoped sections for lifecycle transitions, terminal decisions, execution-mode history, promotion subjects/events, checkpoint observations, invocations, search plans/queries/responses/candidates/occurrences, retrieval events, run assets, sources, snapshots, documents/derivations/blocks/chunks, ingestion batches/assets, semantic calls/artifacts, synthesis stages, evidence packets, claims/evidence links, exact index jobs/manifests/leases/relevant heartbeats, and referenced blob metadata.

## Secret and filesystem redaction

Redaction is recursive across the complete artifact, not limited to duplicate blob-reference fields. Common credential-bearing mapping keys, query parameters, assignments, Bearer tokens, URI user-info passwords, and user home-directory paths are sanitized before hashing or serialization. This includes `asset_snapshots.raw_blob_uri`, nested JSON metadata, error/diagnostic text, lease-related metadata, and semantic/search records.

Tests seed credentials in addresses and in nested data, and assert that the file does not contain them.

## Exact run membership and indexing

For post-0040 runs, the active `run_asset_membership_seals` row and ordered `run_asset_membership_members` are the exact completion-membership authority. The export verifies asset/chunk counts and compares the active seal's exact chunk set to its bound indexing checkpoint. Index jobs, manifests, leases, and relevant heartbeats are selected only for that exact set.

A pre-0040/compatibility checkpoint may provide exact checkpoint entity IDs without an asset-membership seal. The artifact can still census those persisted IDs, but the membership diagnostic is explicitly `inconclusive` with reason `legacy_checkpoint_without_asset_membership_seal`; it never fabricates historical promotion provenance.

No run membership exists merely because a source has a registered domain, a document exists globally, or a Qdrant point is present. Unrelated runs sharing sources, workers, or index definitions are excluded from the per-run job/lease evidence.

## Terminal decision and late completion evidence

The latest persisted `terminal_decisions.state_census` is preserved verbatim (subject to recursive redaction/bounding) as the authoritative evidence of what the terminal command knew. Later job completion timing is separately derived only from the exact run membership and persisted index fingerprint.

For each exact-member job completed after the terminal decision, the artifact records bounded job timing and exact counts. `spanning_terminal_decision_exact_count` counts jobs whose persisted `started_at <= terminal_decision.created_at < completed_at`.

The historical terminal census stores class counts and bounded representatives, not a guaranteed complete ID list for every running-live member. Therefore the artifact **does not infer** which later job IDs must have been among a historical `running_live` count. `historical_identity_correlation` is explicitly `inconclusive` with reason `terminal_census_does_not_persist_full_running_live_id_set`. This preserves the audited root cause without inventing provenance.

The audited 1,376-member scenario is covered at both layers: the exact census regression constructs 1,344 `complete` plus 32 `running_live` members with zero `claimable`; the integrity regression persists that exact terminal census and proves the offline artifact preserves it. A separate PostgreSQL production-seam regression demonstrates a real running-live member at terminal decision that later completes.

## What `integrity` checks

Each domain has a `status`, a machine-readable `reason_code`, and details. `export-run` contains the same domains, except `stored_pages`.

- `completion`: runs the check that a run must pass to complete again, on the stored evidence. A completed or partial run must also still give the digests that were stored when it ended (see [completion-provenance.md](completion-provenance.md)). A failed or cancelled run returns no evidence, so this does not apply to it. A run that has not ended is `inconclusive`, and so is a run that ended before the digest of all its evidence was stored. `fresearch result` uses the same check and returns no result if it fails.
- `stored_pages`: every page and provider response must exist in `BLOB_ROOT` with the right hash. Every sealed passage and its page must still be in PostgreSQL, the text must match its stored hash, and a cited passage must still read as it was cited.
- `membership`: the locked set of pages has the recorded counts and agrees with its index checkpoint. An old checkpoint without a lock is `inconclusive`.
- `indexing`: uses the exact PostgreSQL census. Work that the worker will still finish is `pending`; dead, missing or inconsistent work is a `failure`. For an old run with an index checkpoint, any unfinished work is a `failure`.
- `terminal_decision`: a `failure` if the census stored with the decision has unfinished index work. A locked run without a checkpoint did not wait for the index, and passes.
- `search_provenance`: searches from old versions with an unresolved origin are `inconclusive`.

These changes are not found: a source address changed in its own table (the result returns the address stored with the evidence, which is checked), and deleted records of model calls. If the digest itself or the final transition is deleted, the verdict is `inconclusive`, as for a run from before there was a digest.

`not_applicable` means that the run ended before it had anything to check there. The overall status is `failure` if any domain failed, else `inconclusive` if any is, else `pass`. `pending` index work does not change it, because an answer does not depend on the index.

Old runs that wrote a report stored the digest of that report, so only their page digest is compared.

## Qdrant reconciliation boundary

The offline export records the persisted index definition, PostgreSQL manifest totals, and cached point-count observations when available. Its reconciliation status is intentionally `inconclusive` with `authoritative_for_completion=false` because it does not perform a live Qdrant read. Operators may run the normal reconciliation tooling separately, but neither live nor cached Qdrant point counts become lifecycle or exact-membership authority.

## Verification matrix

Issue-specific validation is in `tests/integration/test_whole_runs.py` (good and damaged runs, prompts) and `tests/integration/test_explicit_export_reproducibility.py`, with exact census classification in `tests/unit/test_index_census.py`. Required repository validation remains:

```bash
rtk proxy ruff check .
rtk proxy ruff format --check .
rtk proxy env PYTHONDONTWRITEBYTECODE=1 \
  pytest -q -p no:cacheprovider tests/
```

PostgreSQL integration coverage specifically verifies supported schema versions, v1/v2 reproducibility, read-only repeatable-read execution, section bounds and exact counts, cross-run isolation, full-artifact redaction, persisted execution-mode history, exact running-live/later-completion evidence, and the audited 1,344+32 terminal census.
