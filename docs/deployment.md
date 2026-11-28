# Deployment preparation

The repository includes a Docker image for a single persistent FastAPI backend. No public deployment is currently configured and this document does not claim a public URL.

## Local Docker

```bash
docker compose up --build
```

The container listens on `0.0.0.0:7860`, runs as a non-root user, has a `/ready` health check, and persists SQLite data under the mounted `./data` directory. The runtime image excludes training and model dependencies by default. It starts in evidence-only mode unless a trusted `risklens-causal-v2` artifact is mounted and model support is installed. To build the optional CPU model image on amd64 Linux, use `docker compose build --build-arg INSTALL_MODEL_CPU=true`; XGBoost documents `xgboost-cpu` as its smaller CPU-only distribution ([official install guide](https://xgboost.readthedocs.io/en/stable/install.html)). Verify the specific artifact against the selected runtime package versions before deployment.

Browser sessions use signed, HTTP-only cookies and separate SQLite databases. Scenario, seed, generator counter, RNG state, and running state are persisted with each generated transaction batch in a single SQLite transaction. Session cookies expire after seven days; inactive database files are pruned after 30 days; the active session database count is capped at 500 by default. A newer session may evict the oldest inactive data at capacity. This isolates demo data but does not authenticate a person, establish authorization, or provide a production tenant boundary.

Retention defaults are explicit and configurable: `RISKLENS_REQUEST_RETENTION_DAYS=30`, `RISKLENS_AUDIT_RETENTION_DAYS=365`, `RISKLENS_RAZORPAY_EVENT_RETENTION_DAYS=365`, and `RISKLENS_RAZORPAY_SNAPSHOT_RETENTION_DAYS=365`. Request and audit rows are pruned on writes; old webhook receipts and payment snapshots are pruned when the next verified event is accepted. Session files are removed at inactivity/capacity cleanup. Configure tighter limits to match the volume and retention policy of the host; this is a bounded demo policy, not a compliance retention schedule.

For HTTPS hosting, set `RISKLENS_SESSION_COOKIE_SECURE=true` and supply a stable random `RISKLENS_SESSION_SECRET` through the host's secret manager. Keep session isolation enabled. Apply a persistent-volume quota and verify reset isolation, expiration, eviction, and cleanup behavior before sharing a live URL. A visitor's session is intentionally disposable after inactivity; do not promise durable case retention.

SQLite is supported only on a durable local volume. `RISKLENS_DATABASE_URL` accepts a SQLite URL; a PostgreSQL URL now fails with an explicit unsupported-adapter error instead of being interpreted as a filename. Do not run this API as a Vercel Function with SQLite on `/tmp`: function instances do not share that storage and it is not durable. Vercel documents the function filesystem as read-only except for temporary `/tmp` storage ([runtime filesystem documentation](https://vercel.com/docs/functions/runtimes#file-system-support)).

## Vercel static frontend with a persistent backend

The supported Vercel shape is a static frontend that proxies same-origin API requests to a separate, persistent FastAPI backend. Vercel documents external rewrites as a reverse-proxy mechanism ([rewrite documentation](https://vercel.com/docs/routing/rewrites)).

1. Deploy the Docker image on a host that supplies a persistent volume mounted at `/app/data`. Configure one backend replica while SQLite and process-local rate limiting are in use.
2. On the backend, set `RISKLENS_DATABASE_URL=sqlite:////app/data/risklens.sqlite3`, `RISKLENS_SESSION_ISOLATION=true`, a stable random `RISKLENS_SESSION_SECRET`, and `RISKLENS_SESSION_COOKIE_SECURE=true`. Set the remaining optional model, LLM, and Razorpay values only if those capabilities are intentionally enabled.
3. Copy `public/vercel.json.example` to `public/vercel.json` and replace `YOUR_BACKEND_HOST` with the backend's actual HTTPS hostname. Do not commit provider secrets in the Vercel project; the static frontend requires no API credentials.
4. Configure Vercel to deploy this GitHub repository with Root Directory `public`, Framework Preset `Other`, no build command, and output directory `.`. Deploy a Preview first, then exercise `/health`, `/ready`, cookies, session isolation, and the complete analyst workflow through the Preview URL.
5. Promote to Production only after the backend volume, stable session secret, Test Mode webhook delivery, and browser journey have been verified.

The repository does not include a usable `public/vercel.json`, backend hostname, Vercel project, or hosted backend. The example intentionally contains a placeholder and must be completed before Vercel deployment. Its API routes are marked `Cache-Control: no-store` because responses can contain session-specific and owner-protected records.

## Hugging Face Spaces

1. Create a new Docker Space and push this repository.
2. Keep the model absent for the public synthetic-only walkthrough, or add a compatible artifact through a private Space storage/mount mechanism permitted by its license.
3. Store the artifact SHA-256 in Space secrets/settings as `RISKLENS_MODEL_SHA256`; set `RISKLENS_MODEL_PATH` to the mounted path. Do not commit model binaries, raw SAML-D, API credentials, or `.env`.
4. Check memory and startup behavior with the exact model build before sharing a URL. The full research dataset is never required at runtime.
5. Keep `/app/data` on a persistent volume. If the platform cannot provide durable local storage, this SQLite-backed deployment is not suitable; implement and verify a shared hosted-database adapter before switching to a serverless or multi-instance backend.

## Remaining production requirements

This demo has no user authentication, role-based authorization, managed database, distributed rate limiting, production-grade retention controls, secrets rotation, formal privacy review, or live financial service integration. Per-browser demo session isolation is not a substitute for authenticated tenant separation. Do not expose it as an operational payment control. A production system would need those controls, model governance, label feedback, deployment rollback, and institution-specific validation.
