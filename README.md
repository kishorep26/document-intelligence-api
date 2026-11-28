# DocAI: Document Intelligence API

Upload a document (PDF or image: invoices, receipts, ID cards, bank statements, generic forms)
and get **validated, structured JSON** back. An LLM reads the document; deterministic code
checks what it read (totals add up, dates are valid, ID checksums pass, required fields are
present), scores confidence from observable signals, and routes anything doubtful to a human
review queue. Results are delivered by polling or by signed webhooks.

> **Status:** the full pipeline, API, worker, review queue, webhooks and web playground run and
> are covered by tests using a deterministic offline provider, including the serverless
> (Vercel) mode. A Groq-backed demo has been deployed on Vercel. The Groq provider has run
> live on part of the eval set (4 of 18 documents, see [Evals](#evals)); the Claude provider has
> only been tested against a mocked HTTP transport, so there are no Claude numbers yet.

This repository started as a 2021 Flask tool for resizing Aadhaar/PAN card photos. That code is
archived in [`legacy/`](legacy/NOTE.md); its resize/compress features were ported into the new
service as `/v1/preprocess/*` endpoints and its Verhoeff/PAN checks into the validators.

## Architecture

```mermaid
flowchart LR
    client[Client / SDK / Playground] -->|POST /v1/documents<br/>API key, Idempotency-Key| api[FastAPI API]
    api -->|original file| store[(Object storage<br/>local disk or S3)]
    api -->|job row = queue entry| pg[(PostgreSQL)]
    worker[Worker] -->|SELECT ... FOR UPDATE SKIP LOCKED| pg
    worker --> store
    subgraph pipeline[Pipeline in worker]
        direction TB
        pre[Preprocess<br/>sniff type, EXIF-rotate,<br/>downscale, PDF text layer] --> cls[Classify<br/>structured output]
        cls --> ext[Extract<br/>per-type Pydantic schema]
        ext --> val[Validate<br/>business rules]
        val --> conf[Confidence score]
    end
    worker --> pipeline
    pipeline -->|vision / PDF input| llm[LLM provider<br/>Claude or fake]
    conf -->|score >= threshold, no errors| done[completed]
    conf -->|otherwise| review[needs_review]
    review -->|approve / correct / reject| api
    worker -->|outbox rows| hooks[Signed webhooks<br/>HMAC-SHA256, retries]
    client -->|GET /v1/jobs/id| api
```

| Concern | Implementation |
|---|---|
| API | FastAPI, Pydantic v2, OpenAPI at `/docs` |
| Auth | API keys (`dai_<prefix>_<secret>`), SHA-256 hashed at rest. Each key is a tenant: it only sees its own documents, jobs and webhooks (there are no per-key permission scopes) |
| Rate limiting | Per-key fixed one-minute window in Postgres (shared across replicas; a client can burst up to 2x the limit across a window boundary), `X-RateLimit-*` + `Retry-After` |
| Idempotency | `Idempotency-Key` header; same key + same request replays the job (200), different request returns 409; race-safe via unique constraint |
| Queue | The `jobs` table, claimed with `FOR UPDATE SKIP LOCKED`. Workers heartbeat a lease; all result writes are fenced on the lease owner, so a reclaimed job is never double-written. Transient LLM errors retry with backoff; a job is failed after `max_attempts` (including crashed workers) |
| Storage | `ObjectStorage` protocol with local-disk and S3-compatible (S3, MinIO, R2) backends |
| LLM | `LLMProvider` protocol; `AnthropicProvider` (default model `claude-opus-5-5`) and a deterministic `FakeProvider` |
| Validation | Pure-Python rules per doc type ([validators.py](src/docai/pipeline/validators.py)) |
| Webhooks | Transactional outbox, `DocAI-Signature: t=..,v1=..` HMAC, backoff from 30 s to 6 h with jitter (12 attempts, about a day), manual redelivery. SSRF guard: the host is resolved once, every address must be public (NAT64/6to4/IPv4-mapped included), and the request connects to that checked IP with Host/SNI set to the original name |
| Observability | structlog JSON logs with request/job ids and trace ids; OpenTelemetry spans per pipeline stage and LLM call (OTLP export when enabled) |
| Migrations | Alembic (async), checked against the models in CI with `alembic check` |

### Why these choices

- **Postgres as the queue** (instead of Redis + arq): job state, results and queue position
  live in one transactional store, so a job can't be "done" in the queue but missing in the
  database. Document jobs spend seconds in an LLM call, so the queue is nowhere near being
  the bottleneck. Swapping in a dedicated broker later only touches `worker/queue.py`.
- **The LLM reads, code checks.** The model is never asked to do arithmetic or checksums.
  Prompts tell it to report only what is printed and to list fields it is unsure about;
  validators then check totals, balances, dates and ID formats.
- **Explainable confidence heuristic.** The score is a hand-weighted mean of four visible
  components (classification confidence, required-field coverage, model-flagged
  uncertainty, validation result). It is not a calibrated probability. Hard rules also force
  review: any validation *error*, or an uncertain required/money field. Reviewers see why an
  item was routed.
- **Webhooks via an outbox.** Delivery rows are written in the same transaction as the job
  status change, so an event is never emitted for a state that was rolled back. Delivery is
  at-least-once with retries for about a day; after that the delivery is marked `failed`
  and can be re-sent with `POST /v1/webhooks/{id}/redeliver`. HTTP calls are made outside
  any database transaction.

### Claude integration

[`anthropic_provider.py`](src/docai/llm/anthropic_provider.py) uses the official `anthropic`
Python SDK:

- PDFs go in as native `document` blocks and images as `image` blocks (no OCR step).
- **Structured outputs** (`output_config.format`) constrain the reply to the
  per-document-type JSON Schema in [`schemas/documents.py`](src/docai/schemas/documents.py).
  `stop_reason` is checked before the JSON is validated: a `max_tokens` stop fails the job as
  truncated, a `refusal` fails it as refused, and output that doesn't match the schema fails
  it with a clear error.
- **No prompt caching.** Classification and extraction send different output schemas, which
  breaks a shared cached prefix, so a cache breakpoint would only add the cache-write
  premium. The document is therefore paid for twice (once per call). Merging the two stages
  into one call (classify-and-extract with a union schema) is the obvious next optimisation.
- `effort` defaults to `medium` for both calls (`DOCAI_ANTHROPIC_EFFORT`).
- Server-side refusal **fallbacks** are on (`fallbacks="default"`), except for Claude Haiku
  5.5, which has none. When a fallback model answers, the per-model `usage.iterations` are
  costed separately; a model missing from the price table is charged at a worst-case rate
  and flagged `cost_is_upper_bound`, so budgets never undercount. If the whole chain refuses,
  the job fails (status `failed`, error says the model declined) and nothing partial is
  returned.
- The SDK's own retries are off (`max_retries=0`), because every retry is billed. 429/5xx and
  connection errors are retried by the job queue with backoff, at most
  `DOCAI_JOB_MAX_ATTEMPTS` times per job; timeouts are not retried. Provider error text is
  logged, never returned to API clients.
- Token usage, latency, request ids and an estimated cost are stored on every job.

### Free demo provider (Groq)

`DOCAI_LLM_PROVIDER=openai_compat` uses any OpenAI-compatible chat-completions API with
image input and strict JSON-schema output; the default is Groq's `qwen/qwen3.8-27b` (vision +
strict structured outputs, per Groq's docs). It exists so the public demo can run on a free
tier. It is a lower-capability fallback: images only (a PDF is sent as its text layer, and a
scanned PDF is rejected), no server-side fallbacks, no caching. Claude remains the primary,
documented provider.

## Quick start

Requirements: Python 3.12, PostgreSQL 14+, Node 20.9+ (for the web app).

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env                          # defaults: fake provider, local storage

createdb docai                                # or point DOCAI_DATABASE_URL elsewhere
alembic upgrade head
uvicorn --factory docai.api.app:create_app --port 8000   # API + docs at /docs
docai worker                                  # in a second terminal

python examples/client.py evals/dataset/invoice_01.pdf   # uses the dev bootstrap key
```

Web playground:

```bash
cp web/.env.example web/.env.local             # set DOCAI_DEMO_API_KEY (same as the API's)
                                               # and DOCAI_COOKIE_SECRET
cd web && npm ci && npm run dev               # http://localhost:3000
```

The API must run with `DOCAI_DEMO_API_KEY` set to the same value. To also get the
review-queue tab locally, set `DOCAI_OPERATOR_API_KEY` in `web/.env.local` to a standard key
(for example the dev bootstrap key). The playground processes jobs inline if the API runs
with `DOCAI_PROCESSING_MODE=inline`; otherwise run `docai worker`.

With Docker (one command, includes Postgres, migrations, API, worker and web):

```bash
docker compose up --build
```

To use Claude, set `DOCAI_LLM_PROVIDER=anthropic` and `ANTHROPIC_API_KEY` in `.env`.
Create real API keys with `docai create-key --name my-app` (prints the key and its webhook
secret once). `DOCAI_BOOTSTRAP_API_KEY` is a dev convenience and should be empty in production.

More request examples: [`examples/curl.md`](examples/curl.md).

## API overview

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/documents` | Upload a file (+ optional `doc_type`, `webhook_url`); returns a job (202) |
| `GET` | `/v1/jobs/{id}` | Job status, extracted data, validation issues, confidence, usage |
| `GET` | `/v1/jobs` | List jobs (filter by `status`, cursor pagination) |
| `GET` | `/v1/jobs/{id}/document` | Original file (for side-by-side review) |
| `DELETE` | `/v1/jobs/{id}` | Delete the job, its document, reviews, deliveries and stored file |
| `POST` | `/v1/jobs/{id}/process` | Serverless mode: claim and process the job inside this request |
| `GET` | `/v1/review` | Jobs waiting for review, lowest confidence first (cursor pagination) |
| `POST` | `/v1/review/{id}` | `approve`, `correct` (`corrected_data` must match the schema *and* pass the business rules) or `reject`; concurrent reviews are serialised |
| `GET` | `/v1/jobs/{id}/webhooks` | Webhook delivery attempts for a job |
| `POST` | `/v1/webhooks/{id}/redeliver` | Send a delivery again |
| `POST` | `/v1/preprocess/resize` / `compress` / `normalize` | Stateless image tools |
| `GET` | `/v1/schemas`, `/v1/schemas/{doc_type}` | Supported types and their JSON Schema |
| `GET` | `/healthz`, `/readyz` | Liveness, readiness (database + storage) |

Webhook events: `job.completed`, `job.needs_review`, `job.failed`, `job.reviewed`.

## Evals

`evals/` holds 18 **synthetic, fictional** labelled documents (invoices, receipts, bank
statements, SPECIMEN ID cards, forms) rendered to PDF (with a text layer) and PNG (pixels
only), including two planted errors: an invoice whose printed total doesn't add up and an
Aadhaar-format number with a bad Verhoeff checksum. No real personal data is used.

```bash
python -m evals.generate                      # re-render dataset + labels.jsonl
python -m evals.run_eval --provider fake      # offline baseline
python -m evals.run_eval --provider anthropic # needs ANTHROPIC_API_KEY (costs money)
python -m evals.run_eval --provider openai_compat  # needs GROQ_API_KEY
```

Every report and results file is labelled with the provider and model that produced it
(`evals/results/<provider>-<model>-<timestamp>.json`). Documents whose pipeline errored count
as failures, and a planted error only counts as caught when its specific rule fired.

The runner reports classification accuracy, field-level accuracy (per type and per input
format), how many documents were routed to review, whether the planted errors were caught,
latency p50/p95, tokens and estimated cost.

The runner retries rate-limited calls (HTTP 429) after the provider's `retry-after` plus
jitter, up to a run-wide wait budget (`--max-total-wait`), and reports retries, total wait
and wall time.

**Offline baseline** (provider `fake`, model `rule-based-v1`, 2026-11-28, all 18 documents):

| metric | value |
|---|---|
| classification accuracy | 0.611 |
| field accuracy, all docs | 0.548 |
| field accuracy, PDF / PNG | 0.986 / 0.000 |
| planted errors caught (routed to review + specific rule fired) | 2/2 |
| p50 latency | ~6 ms |

**Live LLM results: incomplete.** Provider `openai_compat`, model `qwen/qwen3.8-27b` on
Groq's free (`on_demand`) tier, 2026-11-28, n=1 run per document, concurrency 1. Two attempts
were made; both were cut short by Groq's rate limits on an API key shared with another
project (7,000 input tokens per minute, and the 200,000 tokens-per-day cap was exhausted
during the second run). Only these documents completed:

| document | field accuracy | routed to review | notes |
|---|---|---|---|
| invoice_01.pdf (run 1) | 1.00 | no | |
| invoice_01.pdf (run 2) | 0.91 | no | only miss: `vendor_address` (see below) |
| invoice_02.pdf (run 2) | 0.91 | no | only miss: `vendor_address` (see below) |
| receipt_04.pdf (run 1) | 0.80 | yes (`line_items_sum`) | `line_items` and `currency` wrong |
| bank_statement_01.pdf (run 1) | 0.93 | yes (`balance_reconciles`) | 1 of 3 transaction amounts matched |

The other 13 documents (all 7 images, both ID cards in PDF, the forms, the planted-error
invoice) were not processed, so there is **no image-input, ID-card or planted-error result
for any LLM yet**, and no Claude result at all. Observed latency for completed documents was
1.8-3.8 s per document (two calls). Token cost was $0 on Groq's free tier (the run reported
an upper-bound estimate because no Groq price was configured).

What this does and doesn't show:
- The two `vendor_address` misses were a ground-truth bug, not a model error: the synthetic
  invoices print the vendor address but labelled it as absent. The labels are fixed (the
  document files are unchanged), so those two documents would score 1.00 under the
  corrected labels, assuming the model returned the printed address verbatim (the run did
  not store predictions; the runner now does).
- Where the model got numbers wrong, the business rules caught it and routed the document
  to review (`line_items_sum`, `balance_reconciles`), which is the behaviour the pipeline is
  designed for. With one receipt and one statement it is not possible to say whether a
  failure mode (for example unit price vs. line amount, or the sign of debits) is
  systematic; that needs the full run.
- To finish the eval, run it with a dedicated key on a day with unused quota (the 18
  documents need roughly 60K tokens: about 1.4K per PDF and 5.5K per image), or with Claude.

Read the baseline honestly: the fake provider is a regex extractor written against these
synthetic templates and it cannot read images at all, so its PDF score says little about
real-world documents and its PNG score is zero by construction. It exists to make the
pipeline testable offline and to give the LLM a baseline to beat. The dataset is also small
and template-based; real accuracy claims would need a larger, messier, real-world set.

## Development

```bash
ruff check . && ruff format --check .         # lint
mypy                                          # strict typing on src/docai
DOCAI_TEST_DATABASE_URL=postgresql+asyncpg://localhost/docai_test pytest -q
cd web && npm run lint && npm run typecheck && npm run build
```

Integration tests need a Postgres database (they run Alembic migrations, then truncate tables
between tests); without `DOCAI_TEST_DATABASE_URL` they are skipped and only unit tests run.
CI (`.github/workflows/ci.yml`) is set up to run all of the above against a Postgres service
container, plus `alembic check`, the offline eval, `pip-audit`, `npm audit` and Docker
builds. **It has not run yet** (the branch has not been pushed), so treat it as untested.

Upload limits: the API rejects bodies over `DOCAI_MAX_UPLOAD_MB` while streaming (before the
multipart body is buffered or auth runs), caps PDFs at `DOCAI_MAX_PDF_PAGES`, rejects images
over 40 MP or with multiple frames, and runs image/PDF processing in a worker thread with a
timeout. In production, set the same body limit on the reverse proxy (e.g. nginx
`client_max_body_size`) so oversized uploads never reach Python.

The web app installs TypeScript 7 (`@typescript/native`, which provides `tsc`) next to the
TypeScript 6 JavaScript API (`typescript`), because typescript-eslint and Next's build-time
type check still need the JS API that TypeScript 7 doesn't ship.

```
src/docai/
  api/          FastAPI app, dependencies (auth, rate limit), routes
  core/         settings, logging, tracing, API keys, rate limiting
  db/           SQLAlchemy models and session
  llm/          provider protocol, Anthropic provider, fake provider, prompts
  pipeline/     preprocess, validators, confidence, pipeline orchestration
  schemas/      per-document-type extraction schemas, API models
  storage/      local + S3 object storage
  webhooks/     signing, URL safety, outbox delivery
  worker/       Postgres queue and worker loop
migrations/     Alembic
evals/          synthetic dataset generator, scoring, eval runner
examples/       Python client, curl examples
web/            Next.js playground
legacy/         archived Flask app
```

## Deployment

See [docs/deploy.md](docs/deploy.md). Two shapes:

- **Free public demo, all on Vercel:** the FastAPI app (`index.py`) and the Next.js playground
  as two Vercel projects, Neon Postgres (Marketplace), a private Vercel Blob store, and Groq
  or Claude. There is no worker: `POST /v1/jobs/{id}/process` runs the pipeline inside the
  request under the same lease and fencing protocol, an expired lease is reclaimed on the
  visitor's next poll, and a daily cron sweeps stragglers and purges expired data. Demo
  visitors go through the web app's server-side proxy with a restricted demo key, a signed
  cookie limits them to their own jobs, and a daily budget, per-visitor and per-IP quotas,
  sample-result caching and 6-hour retention bound cost and data.
- **Long-running service:** API and `docai worker` from one Docker image on Fly.io, Railway
  or Render (or `docker compose up` locally).

A Groq-backed demo of the Vercel shape is deployed (two projects, Neon, private Blob store).

## Security notes

- API keys are stored hashed; webhook secrets are stored in clear text because the server
  must sign with them (encrypt the column, or move to a KMS, before handling regulated data).
- ID cards contain personal data. Logs never include extracted fields, but `result` JSON and
  the original files are stored; set retention and access controls before real use.
- The playground never holds an API key: its server-side route handlers call the API with
  a restricted demo key, and visitors only reach jobs listed in their signed cookie. The
  optional operator mode (`DOCAI_OPERATOR_API_KEY`, review-queue tab) is for local or
  internal use only.
- Demo data (documents, jobs, reviews, deliveries, files) is deleted after
  `DOCAI_RETENTION_HOURS`; `DELETE /v1/jobs/{id}` removes a job immediately.
