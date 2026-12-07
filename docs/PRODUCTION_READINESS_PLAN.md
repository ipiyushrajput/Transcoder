# Transcoder → production on EC2 behind ALB (local / dev / stg / prd)

## Context
The Transcoder (Flask + React/MUI, FFmpeg) runs today only as a dev setup: Flask's dev server on :5001, a frontend hard-wired to `http://localhost:5001`, a DB password defaulted in code, `CORS *`, no deploy scripts, no env model. It must ship like Rebuffer-Analyzer (StreamLens): one EC2 per environment behind the shared ALB, under a path prefix on `https://tvplus-self-serve-<env>.samsungcloud.tv`, configured only from a git-ignored `.env`, with an `INFRA_REQUEST.md` the infra team can act on.

Decisions taken (from your answers): **UI at `/transcoder/`, API at `/transcoder/api/*`** (RBA layout) · **no login for now** (ALB/WAF allowlist; your username/password+cookie login plugs in later at the same nginx hook) · **one EC2 per env, nginx + backend together** · stg/prd domains assumed `tvplus-self-serve-stg.samsungcloud.tv` / `tvplus-self-serve.samsungcloud.tv` — **to confirm**.

## Ports and paths (the answer for the infra team)

```
Browser ─HTTPS 443─▶ ALB ─HTTP 8090─▶ EC2: nginx ──127.0.0.1:8020──▶ gunicorn (Flask backend)
                                         │                               ├─TCP 3306 ─▶ RDS MySQL
                                         └ serves /transcoder/ (static)  ├─HTTPS/HTTP/RTMP 1935/SRT UDP ─▶ inputs
                                                                         └─HTTPS ─▶ S3, MediaPackage
```
- **Backend 8020** (bound to 127.0.0.1, never in the SG). **Frontend nginx 8090.** Chosen so they never clash with RBA (8010/8080) or Metanalyser (8001) if a host is ever shared.
- SG inbound: TCP **8090 from the ALB SG only**; SSH/SSM for admins. Nothing else.
- ALB: listener rule path **`/transcoder` and `/transcoder/*`** → target group (instances:8090). Health check **`GET /transcoder/healthz` → 200** (answered by nginx alone). Idle timeout 60 s is enough (no WebSockets; all API calls are short). Stickiness not needed with one instance.

| Public path | Served by | Backend path |
|---|---|---|
| `/transcoder/` , `/transcoder/jobs` , `/transcoder/vod` , `/transcoder/live` | nginx (SPA, `try_files … /transcoder/index.html`) | — |
| `/transcoder` | nginx 301 → `/transcoder/` | — |
| `/transcoder/healthz` | nginx `200 ok` (ALB) | — |
| `/transcoder/health` | backend | `/api/health` (DB, ffmpeg, encoders, disk) |
| `/transcoder/api/*` e.g. `/transcoder/api/jobs`, `/transcoder/api/vod/start`, `/transcoder/api/live/update` | backend | `/api/*` (nginx strips `/transcoder`) |
| `/transcoder/api/metrics` | backend | Prometheus text; ALB rule denies outside monitoring CIDR |

Backend routes already live under `/api/...` (`routes/*_bp url_prefix`) and the React router already uses `/transcoder/*` (`App.jsx`, `TranscoderPage.jsx`), so the prefix needs no route rewrites — only base-path plumbing.

## What to adopt from RBA (and what not)
Adopt: env table in code + `.env` override (`app/config.py` ENVIRONMENTS pattern), `.env.example` fully commented, `deploy/prereqs-ubuntu.sh`, idempotent `deploy/install.sh` (system user, `/opt/transcoder`, `/var/lib/transcoder`, keeps existing `.env`, renders nginx snippet, installs unit, restarts), hardened systemd unit (EnvironmentFile mode 600, MemoryMax, ProtectSystem, journald), nginx locations **template** with `${BASE_PATH}`/`${BACKEND}` (works as own site or `--snippet-only` include), `healthz` vs `health` split, Alembic migrations, Makefile, GitHub Actions CI, `docs/INFRA_REQUEST.md` + `docs/PRODUCTION_DEPLOYMENT.md` with a verification checklist, IAM-role S3 (no keys).
Not now: SMS `auth_request` (keep the nginx location shaped so an `auth_request` line can be added later), job leases / multi-instance, WebSockets, Playwright/Chromium, CASCADA/OSB/DRM settings.

## Where the Transcoder lags (gap list, by severity)
**Blockers**
1. `database.py` defaults `DB_PASS="Piyush@23"`, `DB_USER=root` — a real credential in code and git history. Remove defaults, load `.env`, **rotate that password**. `init_db()` also `CREATE DATABASE` as root → must work with a least-privilege `transcoder` user on a pre-created DB.
2. `common_routes._serialize_job` returns `mediapackage_password` to the browser, and Copy Config/clone carry it. Stop returning it (write-only; keep value on edit if blank).
3. `app.py`: Flask dev server, `CORS(origins="*")`, `PORT` 5001, relative `logs/`. → gunicorn **1 worker, N threads** (job registry is in-process), CORS from env table, absolute data dir.
4. Frontend `api/transcoder.js` hard-codes `http://localhost:5001`; `vite.config` has no `base`. → `base=/transcoder/`, API base `${BASE}api`, dev proxy strips prefix (copy RBA `vite.config.ts` logic).
5. User-supplied `local_path` lets anyone write FFmpeg output anywhere the service user can (`vod_transcoder`/`live_transcoder` output_dir). → confine to `TRANSCODER_OUTPUT_ROOT` (reject `..`/absolute escapes); default destination in deployed envs = S3.
6. SSRF: `/api/probe`, HLS master fetch (`hls_input.py`) and FFmpeg inputs can reach `169.254.169.254`/VPC hosts. → block link-local/metadata & private ranges for HTTP(S) inputs (configurable allowlist); require IMDSv2.

**Correctness in production**
7. Restart loses everything: `_vod_jobs`/`_live_channels` are memory-only, so DB rows stay `RUNNING` forever and FFmpeg children are orphaned. → on startup reconcile: RUNNING VOD → `FAILED("interrupted by restart")`; RUNNING LIVE → restart from persisted config (`TRANSCODER_RESUME_LIVE=true`) or mark STOPPED. systemd `KillMode=control-group` so children die with the service.
8. Schema changes via ad-hoc `_run_light_migrations` → Alembic baseline (current models) + migration for future columns; `/api/health` reports drift.
9. `s3_uploader.build_s3_client` accepts access keys → IAM instance role only; bucket/prefix/region/CloudFront domain from `.env`; playback URL built from CloudFront domain.
10. Temp encodes in `tempfile` (`/tmp`) — large; with `PrivateTmp` they land on root disk. → `TRANSCODER_WORK_DIR=/var/lib/transcoder/work`, cleanup on start, disk-space check before a job.
11. `ffmpeg`/`ffprobe` from PATH, hard-coded → `FFMPEG_PATH`/`FFPROBE_PATH`; health reports version + AV1 encoders.
12. Concurrency unbounded (ThreadPoolExecutor 4 VOD / 10 live, unchecked) → `MAX_VOD_JOBS`, `MAX_LIVE_CHANNELS` from env, 429 when full.

**Operability**
13. Logs: plain text to `logs/transcoder.log` + per-channel files. → JSON to stdout (journald/CloudWatch); per-channel FFmpeg logs under `/var/lib/transcoder/logs` with size cap/rotation and retention.
14. Health only `/health` static → `/api/health` (DB ping, ffmpeg, encoders, disk free, schema), `/api/metrics` (running jobs/channels, failures).
15. No CI, no lint → GitHub Actions: pytest (sqlite, already supported), `npm ci && npm run build`; ruff.
16. Pin Python 3.12, Node 22; `pydantic` listed but unused; remove dev-only deps from runtime.

## Implementation plan (phased)
**Phase 1 — config & secrets** (`backend/config.py` new; `app.py`, `database.py`, `s3_uploader.py`, `av1_utils.py`, transcoders, routes)
- `config.py`: `ENVIRONMENTS = {local, dev, stg, prd}` each `{origin, cors_origins}`; dev = `https://tvplus-self-serve-dev.samsungcloud.tv`, stg/prd as assumed. `TRANSCODER_ENV` selects; unknown value refuses startup. Settings read via `python-dotenv` from `backend/.env` (already in requirements) — one `get_settings()` used everywhere instead of `os.getenv`/literals.
- `backend/.env.example` (commented, RBA style): `TRANSCODER_ENV, TRANSCODER_HOST=127.0.0.1, TRANSCODER_PORT=8020, TRANSCODER_BASE_PATH=/transcoder, TRANSCODER_PUBLIC_ORIGIN, TRANSCODER_CORS_ORIGINS, DB_HOST/PORT/USER/PASSWORD/NAME, DB_POOL_SIZE, TRANSCODER_DATA_DIR, TRANSCODER_WORK_DIR, TRANSCODER_OUTPUT_ROOT, TRANSCODER_LOG_DIR, FFMPEG_PATH, FFPROBE_PATH, MAX_VOD_JOBS, MAX_LIVE_CHANNELS, TRANSCODER_RESUME_LIVE, S3_BUCKET, S3_PREFIX, S3_REGION, CLOUDFRONT_DOMAIN, MEDIAPACKAGE_*` (no AWS keys), `INPUT_ALLOW_PRIVATE_HOSTS=false`.
- Fix gaps 1, 2, 3, 9, 11, 12.

**Phase 2 — serving under `/transcoder/`** (`frontend/vite.config.js`, `frontend/src/api/transcoder.js`, `App.jsx`)
- `VITE_BASE_PATH` default `/transcoder/`; `BrowserRouter basename` from it; API base `/transcoder/api`; dev proxy `/transcoder/api → 127.0.0.1:8020/api`.
- Gunicorn entry `backend/wsgi.py` (`create_app()`), `gunicorn -w 1 --threads 16 -b 127.0.0.1:8020`.

**Phase 3 — robustness** (gaps 5, 6, 7, 8, 10, 13, 14): output-root confinement, SSRF guard shared by `input_validator.py` + `hls_input.py`, startup reconcile, Alembic (`backend/alembic/` baseline), JSON logging, `/api/health`, `/api/metrics`.

**Phase 4 — deploy kit** (copy RBA structure, renamed): `deploy/prereqs-ubuntu.sh` (Python 3.12, Node 22, nginx, ffmpeg with libx264/libx265/libsvtav1/libaom/librav1e, mysql-client), `deploy/install.sh` (`--base-path`, `--snippet-only`, user `transcoder`, `/opt/transcoder`, `/var/lib/transcoder`, port-in-use check incl. 8001/8010/8080), `deploy/transcoder-backend.service`, `deploy/transcoder-frontend.nginx.conf` (:8090 + `/healthz`), `frontend/nginx/transcoder-locations.conf.template` (RBA template minus auth/ws; `client_max_body_size 16m` for ESAM XML; `proxy_read_timeout 120s`), `Makefile` (`dev`, `test`, `build`, `serve`, `migrate`), `.github/workflows/ci.yml`.

**Phase 5 — docs**: `docs/INFRA_REQUEST.md` (structure of RBA's: §0 ports/paths/SG table, §1 compute, §2 ALB, §3 RDS, §4 S3, §5 IAM, §6 CloudFront, §7 monitoring/logs, §8 outbound, §9 values to send back), `docs/PRODUCTION_DEPLOYMENT.md` (install, upgrade, operate, verify), README env/ports table.

### INFRA_REQUEST content that differs from RBA
- Compute: transcoding is CPU-bound → **c7i.4xlarge (16 vCPU/32 GB)** dev may be c7i.2xlarge; Ubuntu 24.04; **gp3 300 GB** at `/var/lib/transcoder` (work dir for clip encodes + live segments); IMDSv2.
- RDS MySQL 8.0, DB `transcoder` (utf8mb4), user `transcoder` `ALL ON transcoder.*`, `max_allowed_packet=64M` (ESAM XML in LONGTEXT). Separate DB per env.
- S3 output bucket per env, CloudFront in front for playback **with CORS for players** (HLS fetched by browsers/TVs); lifecycle on `live/` prefix.
- IAM: S3 put/get/list/delete on bucket prefix; `mediapackage` ingest is HTTP auth (no IAM); SSM + CloudWatch agent.
- Outbound: any HTTPS/HTTP (inputs, subtitles, ESAM), **TCP 1935** (RTMP pull/push), **UDP SRT ports** (if SRT inputs are used — ask infra for the range), MediaPackage ingest endpoints, S3 (gateway endpoint), package mirrors at install time.
- Monitoring: `/transcoder/api/metrics`; alerts on failed jobs, disk >80 %, host CPU, health non-200.
- Values back: ALB DNS per env, RDS endpoint/user (password via Secrets Manager), S3 bucket/region/prefix, CloudFront domain, instance names.

## Files to modify / add (representative)
Modify: `transcoder/backend/app.py`, `database.py`, `s3_uploader.py`, `vod_transcoder.py`, `live_transcoder.py`, `input_validator.py`, `hls_input.py`, `routes/common_routes.py`, `routes/vod_routes.py`, `routes/live_routes.py`, `requirements.txt`; `transcoder/frontend/vite.config.js`, `src/App.jsx`, `src/api/transcoder.js`.
Add: `transcoder/backend/config.py`, `wsgi.py`, `.env.example`, `alembic/`, `logging_setup.py`, `routes/health_routes.py`, `net_guard.py`; `deploy/*`, `frontend/nginx/transcoder-locations.conf.template`, `Makefile`, `.github/workflows/ci.yml`, `docs/INFRA_REQUEST.md`, `docs/PRODUCTION_DEPLOYMENT.md`.
Reuse: RBA `deploy/install.sh`, `rba-backend.service`, `streamlens-locations.conf.template`, `vite.config.ts` prefix logic, `config.py` `Environment`/`ENVIRONMENTS` pattern (as templates, adapted, not imported).

## Verification
- `pytest` (existing 48 + new: config env selection/unknown env refusal, no default password, CORS per env, `mediapackage_password` absent from API, output-root escape rejected, SSRF guard blocks 169.254.169.254/10.x, startup reconcile marks orphaned RUNNING rows, health endpoint).
- `npm run build` with `VITE_BASE_PATH=/transcoder/`; assets reference `/transcoder/assets/…`.
- Local end-to-end in this container: nginx + gunicorn via `install.sh` on Ubuntu (or `make serve`): `curl :8090/transcoder/healthz` → ok; `curl :8090/transcoder/api/jobs` → JSON; `curl :8090/transcoder/jobs` → index.html; `curl :8090/transcoder` → 301; run a short VOD job and a looping live channel through `/transcoder/api/*` and play the output.
- `systemctl restart transcoder-backend` during a live channel → channel resumed (or marked STOPPED), no `RUNNING` ghosts, no orphan ffmpeg (`pgrep ffmpeg`).
- Deployed dev checklist (in PRODUCTION_DEPLOYMENT.md): `https://tvplus-self-serve-dev.samsungcloud.tv/transcoder/healthz`, `/transcoder/health` all checks ok, a job writes to S3 and plays via CloudFront.

## Deliverable order
Phase 5's `INFRA_REQUEST.md` can be written first (it depends only on the decisions above) so infra can start in parallel; Phases 1–4 follow on branch `claude/transcoder-vod-live-platform-Osi7h`, one commit per phase.
