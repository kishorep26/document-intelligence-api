# Deploying DocAI

Nothing here has been deployed yet; this is the intended path. One Docker image (the root
`Dockerfile`) runs both processes:

| Process | Command | Scales on |
|---|---|---|
| API | default `CMD` (uvicorn on port 8000) | request rate |
| Worker | `docai worker` | queue depth / LLM latency |
| Migrations | `alembic upgrade head` | run once per release |

Shared dependencies: PostgreSQL 14+ and S3-compatible object storage
(`DOCAI_STORAGE_BACKEND=s3`). Local-disk storage only works when API and worker share a disk,
so it is for development only.

## Fly.io (API + worker)

```toml
# fly.toml (sketch)
app = "docai"
[build]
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

```bash
fly launch --no-deploy
fly postgres create && fly postgres attach <pg-app>       # or Neon / Supabase / RDS
fly storage create                                         # Tigris (S3-compatible)
fly secrets set DOCAI_DATABASE_URL=postgresql+asyncpg://... \
  DOCAI_STORAGE_BACKEND=s3 DOCAI_S3_BUCKET=... DOCAI_S3_ENDPOINT_URL=... \
  AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=... \
  DOCAI_LLM_PROVIDER=anthropic ANTHROPIC_API_KEY=... \
  DOCAI_CORS_ORIGINS='["https://<your-web>.vercel.app"]' DOCAI_ENV=prod
fly deploy && fly scale count api=2 worker=1
```

Note `postgresql+asyncpg://` in the URL (providers usually hand out `postgres://`).

## Railway / Render

Create two services from the same repo and Dockerfile: `api` (default command, health check
`/readyz`) and `worker` (start command `docai worker`, no public port). Add a managed
Postgres, set the same environment variables, and run `alembic upgrade head` as a pre-deploy
command on the API service.

## Web on Vercel

Import the repo, set the **root directory** to `web/`, and set
`NEXT_PUBLIC_DOCAI_API_URL=https://<api-host>`. Add the Vercel domain to
`DOCAI_CORS_ORIGINS` on the API. The playground asks for an API key in the browser, so treat
the deployed playground as an internal tool, or put it behind Vercel authentication.

## Production checklist

- Leave `DOCAI_BOOTSTRAP_API_KEY` empty; create keys with `docai create-key`.
- Keep `DOCAI_WEBHOOK_ALLOW_PRIVATE_HOSTS=false` (SSRF protection).
- Turn on tracing: `DOCAI_OTEL_ENABLED=true` plus `OTEL_EXPORTER_OTLP_ENDPOINT` /
  `OTEL_EXPORTER_OTLP_HEADERS` for Honeycomb, Grafana Cloud, Datadog, etc.
- Set object-storage lifecycle rules and a job/result retention policy (ID documents are PII).
- Size worker concurrency to your Anthropic rate limits; transient 429/5xx are retried with
  backoff, and `DOCAI_JOB_MAX_ATTEMPTS` caps retries.
