# Testing

CI runs on every pull request and every push to `main`. It has two parts, and
the required `Merge gate` check passes only when both do:

- **Lint and types:** `ruff check .`, `ruff format --check .`, `pyrefly check`
- **Tests:** the whole suite, split into four parallel shards

## Run it locally

```bash
pip install -r requirements-ci.txt && pip install --no-deps -e .
scripts/run-tests                          # default suite (unit, contract, integration, acceptance, core whole-run smoke)
scripts/run-tests --all                    # full suite including extended whole_run_fault subprocess matrix
scripts/run-tests tests/unit -k budget     # any pytest arguments
scripts/run-tests --shard 1/4              # one CI shard
```

`tests/integration/test_whole_runs.py` runs the real `fresearch` command against
scripted outside services, and kills it, starts it twice or takes services away.
Its core smoke cases run by default; the extended fault-injection matrix is marked
`whole_run_fault` and runs on demand via `scripts/run-tests --all` or
`scripts/run-tests tests/integration/test_whole_runs.py`.

`scripts/scorecard` asks a fixed list of questions with the real web, models and
live databases, and prints a table. Run it before and after changes that could affect
answers. Pages kept from earlier runs can answer a question without a search, so add
`--fresh` for a fair comparison. That erases the live databases with
`scripts/reset-firecrawl-research` first.

`tests/fixtures/answer_checks.json` holds labelled answers with the passages behind
them: which ones other pages dispute, which may be out of date, and which rest on a
weak source. `scripts/score-answer-check` runs the real check on them with the real
model, and writes to no store. Add `3` to check three answers per call. Its texts are public,
so keep them short, and give made-up pages an `.example` address.

`scripts/run-tests` starts throwaway PostgreSQL and Qdrant containers on
free ports and removes them afterwards. It discards inherited service URLs and
credentials, because tests drop and recreate schemas. Don't point plain `pytest`
at a live store.

A skipped test fails the run: every service is available, so a skip means the
test isn't being run at all.

## Adding tests

- Put tests that need no service in `tests/unit`, and the rest in
  `tests/integration`. New files are picked up automatically.
- Name files after the feature they cover, not the issue or pull request.
- Test behaviour. Don't assert on documentation wording or source text.

## Type checking

`pyrefly check` runs with zero baseline suppressions across `src/` and `scripts/`.
Fix type errors directly rather than adding `# type: ignore` or a baseline file.
