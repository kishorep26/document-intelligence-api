# Deploying DocAI

Two supported shapes:

1. **Free public demo on Vercel** (recommended for the portfolio link): the FastAPI app and
   the Next.js playground as Vercel Functions, Neon Postgres from the Vercel Marketplace,
   Vercel Blob for files, and a free LLM tier (Groq) or Claude. Jobs are processed inline,
   within a request.
2. **Long-running service** (Docker, Fly.io / Railway / Render): API and `docai worker` as
   separate processes, any Postgres, S3-compatible storage. See the end of this file.

The Vercel shape below has been deployed once (Groq provider); the long-running shape has not.

## 1. Vercel: design and the limits it is built around

Checked against Vercel's documentation on 2026-11-28:

| Limit (Hobby plan, Fluid compute) | Value | What DocAI does about it |
|---|---|---|
| Function max duration | 300 s (default and max) | Inline processing must finish well inside it: demo page cap 3, LLM timeouts 100 s per call, `maxDuration: 300` set explicitly |
| Request body | 4.5 MB | Uploads capped at 4 MB in the web proxy and `DOCAI_MAX_UPLOAD_MB=4` on the API |
| Python bundle | 500 MB uncompressed | Tests, evals, web, legacy and docs are excluded from the function (`vercel.json` `excludeFiles`) |
| Memory | 2 GB / 1 vCPU | Pixel caps (40 MP decode, 25 MP resize output) and a 2-slot decode limiter per instance |
| Cron | Once per day, ±59 min precision | Cron is only a backstop; abandoned jobs are normally reclaimed by the visitor's next poll |
| Work after the response | Only `waitUntil` in the Node.js SDK; no durable guarantee | Not relied on: processing happens inside an awaited request |

**Processing without a worker.** `POST /v1/jobs/{id}/process` claims the job under the same
lease and fencing protocol as the worker (heartbeated lease, writes fenced on worker id +
attempt) and runs the pipeline inside the request. The playground calls it right after
upload. If the function instance dies (timeout, crash), its lease stops being heartbeated and
expires after `DOCAI_JOB_LOCK_TIMEOUT_S` (90 s on Vercel); the playground re-sends `process`
while it polls, which reclaims the job, up to `DOCAI_JOB_MAX_ATTEMPTS`. The daily cron
(`GET /v1/cron/sweep`, authorised by `CRON_SECRET`) purges expired data, reclaims stale leases
and processes anything left queued.

**One project or two?** Two projects from the same repository: `docai-api` (root directory
`/`) and `docai-web` (root directory `web/`). Vercel Services can host both in one project,
but it is still in beta; two projects use only generally available features, deploy
independently, and keep the LLM key and database credentials out of the web project
entirely. The browser only ever talks to `docai-web`, whose server-side route handlers call
`docai-api` with a restricted demo key.

**Visitor isolation.** The web project stores a visitor id and the visitor's job ids in a
signed, httpOnly cookie (`DOCAI_COOKIE_SECRET`). Its `/api/*` route handlers only allow:
submit (no webhook), process, get, download and delete, and only for job ids in that
cookie. The API enforces the same thing again: the demo key is a `kind=demo` key that cannot
list jobs, review, use the preprocessing tools or webhooks, and only sees jobs carrying the
caller's visitor id. No key is ever sent to the browser and nothing uses `NEXT_PUBLIC_*`.

**Spend and abuse controls.**
- `DOCAI_DAILY_BUDGET_USD`: global daily LLM budget (recorded job costs + a reservation per
  in-flight job). Unknown model prices are counted at a worst-case rate. Checked at submit
  (503 with `Retry-After`) and again before processing (the job fails with a budget message).
- `DOCAI_DEMO_DOCS_PER_VISITOR_PER_DAY` and `DOCAI_DEMO_DOCS_PER_IP_PER_DAY`: paid
  submissions per visitor / per client IP (from Vercel's `x-real-ip`, stored only as a salted
  hash). Cached sample results don't count.
- Sample documents: the first run of each sample is kept as a cache; later clicks copy the
  result and cost nothing.
- Retention: `DOCAI_RETENTION_HOURS` (6) deletes documents, jobs, reviews, webhook deliveries
  and blobs; runs opportunistically on submit (at most every 5 minutes per instance) and in
  the daily cron. Visitors can delete their own documents at any time.
- `DOCAI_ENV=prod` refuses to start with a bootstrap key configured.

## 2. Vercel: step by step (Vercel CLI)

Prerequisites: `npm i -g vercel` (or `npx vercel@latest`), `vercel login`.

### 2.1 API project (`docai-api`)

```bash
cd <repo root>
vercel link --project docai-api          # create the project; root directory is the repo root

# Storage, through the Vercel Marketplace / Storage tab:
vercel integration add neon              # Neon Postgres (free tier); injects DATABASE_URL etc.
vercel blob create-store docai-files --access private --yes   # Vercel Blob, linked to the project
```

If the CLI subcommands differ in your CLI version, add Neon and a **private** Blob store from
the project's Storage tab in the dashboard; both inject their environment variables into the
project.

Environment variables (Production; add Preview too if you deploy previews):

| Variable | Value | Notes |
|---|---|---|
| `DATABASE_URL` | injected by Neon | Use the **pooled** connection string (host contains `-pooler`); DocAI rewrites `postgres://` and `sslmode` for asyncpg |
| `BLOB_READ_WRITE_TOKEN` or `BLOB_STORE_ID` | injected by Blob | The SDK uses either |
| `DOCAI_ENV` | `prod` | |
| `DOCAI_PROCESSING_MODE` | `inline` | |
| `DOCAI_DB_NULL_POOL` | `true` | No client-side pool in serverless; Neon's pooler pools |
| `DOCAI_STORAGE_BACKEND` | `vercel_blob` | |
| `DOCAI_LLM_PROVIDER` | `openai_compat` (free, Groq) or `anthropic` | |
| `GROQ_API_KEY` | your Groq key | if `openai_compat` |
| `DOCAI_OPENAI_COMPAT_PRICE_IN` / `_OUT` | `0` / `0` on Groq's free tier, else the model's price | unset = budgeted at worst case |
| `ANTHROPIC_API_KEY` | your key | if `anthropic` |
| `DOCAI_ANTHROPIC_MAX_TOKENS` | `4096` | keeps calls short |
| `DOCAI_ANTHROPIC_TIMEOUT_S` | `100` | two calls must fit in 300 s |
| `DOCAI_DEMO_API_KEY` | `dai_web_<random>` (e.g. `dai_web_$(openssl rand -hex 24)`) | same value goes to the web project |
| `CRON_SECRET` | random string | Vercel Cron sends it as `Authorization: Bearer ...` |
| `DOCAI_DAILY_BUDGET_USD` | e.g. `1` | |
| `DOCAI_DEMO_DOCS_PER_VISITOR_PER_DAY` | `5` | |
| `DOCAI_DEMO_DOCS_PER_IP_PER_DAY` | `15` | |
| `DOCAI_RETENTION_HOURS` | `6` | |
| `DOCAI_MAX_UPLOAD_MB` | `4` | below Vercel's 4.5 MB body limit |
| `DOCAI_MAX_PDF_PAGES` | `3` | keeps a job well inside 300 s |
| `DOCAI_JOB_LOCK_TIMEOUT_S` | `90` | |
| `DOCAI_JOB_HEARTBEAT_S` | `20` | |
| `DOCAI_CORS_ORIGINS` | `[]` | the browser never calls the API directly |

```bash
vercel env add DOCAI_ENV production            # repeat for each variable above
vercel env pull .env.vercel                     # local copy, for running migrations (never commit)

# Run migrations against Neon from your machine, using the *direct* (non-pooler) URL that the
# Neon integration also provides (DATABASE_URL_UNPOOLED); DDL through pgbouncer is avoided.
DOCAI_DATABASE_URL="$(grep '^DATABASE_URL_UNPOOLED=' .env.vercel | cut -d= -f2- | tr -d '\"')" \
  alembic upgrade head

vercel deploy --prod
```

The function is `index.py` (FastAPI `app`), configured in `vercel.json` with
`maxDuration: 300`, the excluded files, and the daily cron. `.vercelignore` keeps local
secrets (`credentials.json`, `.env*`), the legacy app and the `web/` folder out of the upload.

Check: `curl https://<api>.vercel.app/readyz` returns `{"status":"ok",...}`.

### 2.2 Web project (`docai-web`)

```bash
cd web
vercel link --project docai-web          # root directory: web/
vercel env add DOCAI_API_URL production         # https://<api project>.vercel.app
vercel env add DOCAI_DEMO_API_KEY production    # same value as the API's DOCAI_DEMO_API_KEY
vercel env add DOCAI_COOKIE_SECRET production   # openssl rand -base64 48
vercel env add DOCAI_RETENTION_HOURS production # 6
vercel deploy --prod
```

Never set `DOCAI_OPERATOR_API_KEY` on a public deployment: it turns on the review-queue tab
for anyone who can reach the site.

### 2.3 What you need to supply

- A Vercel account (Hobby is enough).
- Neon Postgres via the Vercel Marketplace (free tier; compute scales to zero).
- A private Vercel Blob store (free tier).
- One LLM key: a Groq API key for the free demo, or an Anthropic API key for Claude.
- Random secrets: `DOCAI_DEMO_API_KEY`, `DOCAI_COOKIE_SECRET`, `CRON_SECRET`.

### 2.4 Known gaps

- Groq's free tier is shared per organisation: about 7,000 input tokens per minute and
  200,000 tokens per day for `qwen/qwen3.8-27b`. An image document uses about 5.5K tokens,
  so the demo handles only a handful of image uploads per minute, and once the daily cap is
  used, jobs wait (shown as "busy, retrying in Ns") until Groq's reset. Use a key dedicated
  to the demo.
- Groq's vision models read images but not PDFs: PDFs are sent as their text layer, and a
  scanned PDF fails with a clear message. Claude reads both natively.
- The daily cron is the only scheduled cleanup on Hobby; retention otherwise depends on
  traffic (opportunistic purge on submit). With no traffic, data can outlive the window by up
  to a day.
- The budget check is not transactional across concurrent requests; overshoot is bounded by
  (concurrent requests x one job's cost).

## 3. Long-running service (Docker, Fly.io / Railway / Render)

One image (root `Dockerfile`) runs both processes:

| Process | Command | Scales on |
|---|---|---|
| API | default `CMD` (uvicorn on port 8000) | request rate |
| Worker | `docai worker` | queue depth / LLM latency |
| Migrations | `alembic upgrade head` | run once per release |

Leave `DOCAI_PROCESSING_MODE=worker` (default). The API then never builds an LLM client, so
the LLM key only needs to be set on the worker. Use S3-compatible storage
(`DOCAI_STORAGE_BACKEND=s3`); local-disk storage only works when API and worker share a disk.

```toml
# fly.toml (sketch)
app = "docai"
[deploy]
  release_command = "alembic upgrade head"
[processes]
  api = "uvicorn --factory docai.api.app:create_app --host 0.0.0.0 --port 8000 --no-access-log --proxy-headers"
  worker = "docai worker"
[[services]]
  processes = ["api"]
  internal_port = 8000
  [[services.http_checks]]
    path = "/readyz"
```

On Railway or Render, create two services from the same Dockerfile (`api` with the default
command and health check `/readyz`; `worker` with `docai worker` and no public port), add a
managed Postgres, and run `alembic upgrade head` as a pre-deploy command. Put a reverse proxy
body limit equal to `DOCAI_MAX_UPLOAD_MB` in front of the API.

Production checklist: no bootstrap key (`DOCAI_ENV=prod` enforces it), keep
`DOCAI_WEBHOOK_ALLOW_PRIVATE_HOSTS=false`, enable tracing with `DOCAI_OTEL_ENABLED=true` and
the standard `OTEL_EXPORTER_OTLP_*` variables, and set a retention policy.
