# Bounded candidate extraction and suitability preflight (issue #216)

Issue #216 / audit finding RC-07 separates search discovery from candidate
provider extraction. The objective is not merely to reject bad content before
corpus ingestion: a slow or empty candidate must also be unable to hold the
provider/extraction path for the approximately 609-second failure observed in
the audited run.

## Authority and lifecycle boundary

PostgreSQL remains authoritative for run lifecycle, candidate identity,
extraction attempts, and exact completion membership. `BLOB_ROOT` remains the
immutable payload/content store and Qdrant remains a rebuildable projection.
The bounded provider layer does not use Qdrant, presentation exports,
or provisional synthesis as lifecycle or completion evidence.

The production path is deliberately split:

1. `firecrawl search` performs discovery only. It does **not** use
   `--scrape`/`--scrape-formats`.
2. Acquisition persists the authoritative search response and candidate
   identities, then schedules candidates for extraction.
3. Extraction creates an extraction-attempt record and performs bounded
   `firecrawl scrape` provider sub-attempts for one candidate.
4. URL suitability is checked before the child process is launched. Response
   status, source content type, usable markdown/text, and challenge/interstitial
   signatures are checked before blob writes or corpus ingestion.
5. Only suitable content is admitted to `CorpusService.ingest_batch()`.

This separation is restart-safe. If a process stops after discovery but before
candidate extraction completes, the persisted candidate identities can be
reconstructed and the provider operation can be rerun under the same bounded
policy. No historical extraction success or provenance is inferred.

## Time limit

A page gets one time limit, which all its retries share. A page that runs out of time
is not requested again: Firecrawl prints nothing until it has finished, so a second
request would only repeat the wait. Up to four pages are read at once, and each is
saved as soon as it has been read.

| Variable | Default | Meaning |
|---|---:|---|
| `FIRECRAWL_EXTRACTION_CANDIDATE_TIMEOUT_SECONDS` | `40` | Limit for one page or one search, including retries. |
| `FIRECRAWL_EXTRACTION_TRANSIENT_RETRIES` | `2` | More attempts after a dropped connection or a temporary HTTP error. |
| `FIRECRAWL_EXTRACTION_EMPTY_RETRIES` | `0` | More attempts for a page without text. |

Keep the limit above 30 seconds. Firecrawl opens a page in its browser first. If the
page never finishes loading there, Firecrawl downloads it plainly after 30 seconds,
and that often works.

Invalid values are refused. When the limit is reached, the Firecrawl command and
everything it started are stopped before the next step. The command has no option to
give Firecrawl a limit, so Firecrawl itself may work on the page a little longer.

### Settings of a self-hosted Firecrawl

Two settings decide whether one page can hold up the others:

- `USE_GO_MARKDOWN_PARSER=true` for the API. Without it, Firecrawl converts pages to
  text with a slow fallback that blocks the whole API. One long Wikipedia page took
  26 seconds instead of 0.1.
- `MAX_CONCURRENT_PAGES` of at least 4 for the Playwright service.

## Pages that refuse Firecrawl

Some sites turn Firecrawl's browser away. A second service can read part of them: any
service with the FlareSolverr API. It opens the page in a real browser
and returns the HTML, and Firecrawl converts that to text.

| Variable | Default | Meaning |
|---|---:|---|
| `PAGE_FALLBACK_URL` | empty | Address of the service, for example `http://127.0.0.1:8191/v1`. Empty turns it off. |
| `PAGE_FALLBACK_EXCLUDE` | built-in forum list | Sites never to read this way, separated by commas (extends built-in `DEFAULT_EXCLUDED_HOSTS`: `stackoverflow.com`, `serverfault.com`, `superuser.com`, `stackexchange.com`, `quora.com`). A site covers the hosts below it, and pages that lead there. |
| `PAGE_FALLBACK_TIMEOUT_SECONDS` | `12` | Limit for one page, on top of the page's own limit. A service that stops in the middle of its reply can take twice as long. A host that fails fallback once is skipped for the rest of the run. |

- A page goes there once, and only after HTTP 403, a challenge page, or when none of
  Firecrawl's own ways of reading worked. Pages that are missing or too slow do not.
- The reply is judged like any other page. It is also refused when it is very short,
  because blocked sites often answer with a brief notice and a normal status, or when
  it shows a PDF.
- If the service fails, is down or sends something that cannot be read, the page stays unread for its first reason, and the
  record says that the other service failed too.
- A page read this way is stored with the method `browser_capable`.
- It is used by research runs. `fscrape` reads pages with Firecrawl only.

## What is not read

- A page with more than 10 million characters is refused with the reason code
  `page_too_long`. The longest real page seen so far has 4.4 million.
- Firecrawl returns the main content of a page. Facts shown only in a side panel, such as
  the licence on an npm package page, are not stored. Other pages usually state them too.
  Storing whole pages would make many of them two to four times as long.

## Failure and retry matrix

| Preflight outcome | Retry policy | Downstream action | Durable extraction failure class |
|---|---|---|---|
| `suitable` | none | Proceed to immutable blob/corpus ingestion | `none` on success |
| `empty_content` | `FIRECRAWL_EXTRACTION_EMPTY_RETRIES` (default 0) | Stop candidate work | `empty_content` |
| `anti_bot` | none | Stop candidate work | `anti_bot` |
| `unsupported_content_type` | none | Stop candidate work | `unsupported_format` |
| non-transient HTTP error | none | Stop candidate work | `http_error` |
| transient HTTP/transport failure | bounded by the retry count and the page's time limit | Retry; fail after exhaustion | `network` |
| `page_timeout` | none | Stop the command and everything it started | `timeout` |
| malformed provider response | none | Fail closed | `malformed` |
| non-transient provider execution error | none | Fail closed | `internal` |

The in-memory preflight name `unsupported_content_type` intentionally maps to
the pre-existing PostgreSQL enum value `unsupported_format`. No schema change
is required and no incompatible enum value is written.

Retries of one page still produce one durable outcome. Transport telemetry lists them
in `provider_sub_attempts`.

## Anti-bot detection

Challenge detection uses challenge-specific phrases and combinations such as
“verify you are human”, CAPTCHA instructions, or a Cloudflare/hCaptcha/
reCAPTCHA/Turnstile term near a challenge/verification/security marker. Generic
research prose containing terms such as “bot detection”, “Cloudflare”,
“interstitial”, or “turnstile” is not rejected merely because the term appears.

## Audit persistence and redaction

Terminal preflight outcomes create or complete a PostgreSQL
`extraction_attempts` record with:

- `exit_status` distinguishing cancellation from failure;
- the existing durable `failure_class` taxonomy;
- `backend_status` containing the preflight stage and reason code;
- `start_time`/`end_time` around the provider operation when available; and
- a bounded `error_message` containing failure class, reason code, failure
  stage, elapsed seconds, cancellation state, and sanitized reason text.

Diagnostic text passes through token/API-key/bearer redaction before
persistence. Rejected candidates do not write raw/normalized content blobs and
do not enter corpus ingestion.
