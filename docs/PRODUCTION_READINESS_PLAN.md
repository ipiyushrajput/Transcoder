# Transcoder → production on EC2 behind ALB, with the StreamLens (Signal Clarity) UI

> **Status: all six phases are implemented** on branch `claude/transcoder-vod-live-platform-Osi7h`
> (one commit per phase). Operator guide: [`PRODUCTION_DEPLOYMENT.md`](PRODUCTION_DEPLOYMENT.md);
> infra request: [`INFRA_REQUEST.md`](INFRA_REQUEST.md).


## Context
The Transcoder (Flask + React/MUI, FFmpeg) runs today only as a dev setup: Flask's dev server on :5001, a frontend hard-wired to `http://localhost:5001`, a DB password defaulted in code, `CORS *`, no deploy scripts, no env model, and a dark MUI UI that looks nothing like our other tool. It must ship like Rebuffer-Analyzer (StreamLens): one EC2 per environment behind the shared ALB, under `/transcoder/` on `https://tvplus-self-serve-<env>.samsungcloud.tv`, configured only from a git-ignored `.env` — and it must **look and behave like StreamLens**: light Signal Clarity design, collapsible dark navigation rail with VOD / Live / Jobs, the same buttons, chips, cards and type.

Decisions taken:
- **UI at `/transcoder/`, API at `/transcoder/api/*`** (RBA layout).
- **No login for now.** Access is limited at the ALB/WAF; your own username/password + cookie login plugs in later at the nginx hook.
- **One EC2 per environment**, with nginx and the backend on it together.
- **stg/prd domains assumed** `tvplus-self-serve-stg.samsungcloud.tv` / `tvplus-self-serve.samsungcloud.tv` — **to confirm**.
- **UI rebuilt on StreamLens's own stack** (Tailwind + its tokens and components; MUI removed).
- **UI rebuild comes before the deploy kit**, so dev's first deployment already has the new UI.

Already delivered on branch `claude/transcoder-vod-live-platform-Osi7h`: `docs/INFRA_REQUEST.md` (ports, ALB, SG, EC2, RDS, S3, IAM, CloudFront, monitoring, values back) and the earlier version of this plan.

## Ports and paths (unchanged — already in INFRA_REQUEST.md)
```
Browser ─HTTPS 443─▶ ALB ─HTTP 8090─▶ EC2: nginx ──127.0.0.1:8020──▶ gunicorn (Flask)
                                                                     ├─3306 ▶ RDS · 443 ▶ S3/MediaPackage
                                                                     └─HTTP(S)/RTMP 1935/SRT UDP ▶ inputs
```
- **Ports:**
  - nginx **8090**, reachable from the ALB SG only.
  - Backend **8020**, on loopback, not in the SG.
  - Neither clashes with RBA (8080/8010) or Metanalyser (8001).
- **ALB:**
  - Rule `/transcoder` + `/transcoder/*` → target group :8090.
  - Health check `GET /transcoder/healthz`.
  - Idle timeout 60 s; no stickiness.
- **Paths nginx serves:**
  - UI: `/transcoder/`, `/transcoder/jobs`, `/transcoder/vod`, `/transcoder/live`.
  - API: `/transcoder/api/*` → backend `/api/*` (prefix stripped). Example: `/transcoder/api/jobs`.
  - Backend health: `/transcoder/health` → `/api/health`.
  - Metrics: `/transcoder/api/metrics`, monitoring network only.

## Gaps found (severity order)
1. **DB password in code and git history.** `database.py` defaults to `DB_PASS="Piyush@23"` with user `root`. Rotate it. `init_db()` also needs root for `CREATE DATABASE`.
2. **Password leaks to the browser.** `_serialize_job` returns `mediapackage_password`, and Copy Config/Clone carry it.
3. **Not ready to run behind a proxy:**
   - Flask dev server;
   - CORS open to every origin (`*`);
   - frontend hard-wired to `localhost:5001`;
   - no base path.
4. **Two holes in job inputs:**
   - unrestricted `local_path` output (writes anywhere the service user can);
   - SSRF via probe, HLS master fetch and FFmpeg inputs (can reach `169.254.169.254` and VPC hosts).
5. **A restart orphans jobs.**
   - RUNNING rows stay RUNNING forever;
   - FFmpeg children keep running with nothing tracking them.
6. **Missing production plumbing:**
   - schema changes go through an ad-hoc column patcher, not Alembic;
   - S3 takes access keys instead of the IAM role;
   - work files go to `/tmp`;
   - `ffmpeg`/`ffprobe` paths are hard-coded;
   - no cap on concurrent jobs;
   - plain-text logs;
   - no health or metrics endpoints;
   - no CI.
7. **UI doesn't match StreamLens.**
   - dark MUI theme with a top tab bar;
   - fonts, colours, buttons, chips and density all differ;
   - no navigation rail;
   - no shared health indicator.

## Phases

### Phase 1 — Config & secrets
- New `backend/config.py`, copying RBA's `Environment`/`ENVIRONMENTS` pattern from `app/config.py`:
  - `local` / `dev` / `stg` / `prd`, each with its origin and CORS origins;
  - `TRANSCODER_ENV` selects the row; an unknown name refuses startup.
- `get_settings()` loads `backend/.env` via python-dotenv and replaces every `os.getenv` and literal.
- New `backend/.env.example`, commented like RBA's. Keys:
  - environment and service: `TRANSCODER_ENV`, `TRANSCODER_HOST=127.0.0.1`, `TRANSCODER_PORT=8020`, `TRANSCODER_BASE_PATH=/transcoder`, origins;
  - database: `DB_*`;
  - directories: data, work, output-root and log dirs;
  - tools: `FFMPEG_PATH`, `FFPROBE_PATH`;
  - limits: `MAX_VOD_JOBS`, `MAX_LIVE_CHANNELS`, `TRANSCODER_RESUME_LIVE`;
  - storage and output: `S3_BUCKET/PREFIX/REGION`, `CLOUDFRONT_DOMAIN`, `MEDIAPACKAGE_*`;
  - input guard: `INPUT_ALLOW_PRIVATE_HOSTS=false`.
- Fixes gaps 1, 2, 9 and 11–12:
  - remove the password default; no root needed;
  - stop returning the password (write-only; blank on edit keeps the stored value);
  - S3 through the IAM role only;
  - FFmpeg/FFprobe paths from config;
  - concurrency caps answer 429 when full.

### Phase 2 — Serving under `/transcoder/`
- `backend/wsgi.py` exposes `create_app()`.
- Run with `gunicorn -w 1 --threads 16 -b 127.0.0.1:8020`. One worker, because the job registry lives in that process.
- CORS comes from the environment row.
- Frontend:
  - `VITE_BASE_PATH` defaults to `/transcoder/`;
  - router basename and API base `/transcoder/api` come from it;
  - the Vite dev proxy strips the prefix (logic from RBA's `vite.config.ts`).

### Phase 3 — Robustness
- Confine output to `TRANSCODER_OUTPUT_ROOT`; reject paths that escape it.
- New `net_guard.py`, shared by `input_validator.py` and `hls_input.py`. Blocks link-local, metadata and private ranges unless allowed.
- Startup reconcile:
  - orphaned VOD rows → `FAILED("interrupted by restart")`;
  - live channels → restarted from the persisted config, or STOPPED;
  - systemd `KillMode=control-group`, so FFmpeg dies with the service.
- Alembic baseline from the current models; `/api/health` reports schema drift.
- Encode work files move to `/var/lib/transcoder/work`, with startup cleanup and a disk-space check.
- Logging:
  - JSON to stdout;
  - per-channel FFmpeg logs under `/var/lib/transcoder/logs`, capped and rotated.
- `/api/health` checks DB, ffmpeg, AV1 encoders, disk and schema.
- `/api/metrics` reports job and channel counts and failures.

### Phase 4 — UI rebuild on Signal Clarity (StreamLens stack)
**Foundation.** Add Tailwind, PostCSS and TypeScript; remove `@mui/*` and `@emotion/*`. Copy these StreamLens files verbatim, as the source of truth:
- `tailwind.config.js` → `frontend/tailwind.config.js` (palette, type scale, radii, shadows, spectrum gradient);
- `src/theme/index.css` → `frontend/src/theme/index.css`. Classes: `.card`, `.card-header`, `.btn` / `-primary` / `-accent` / `-ghost` / `-quiet` / `-sm`, `.chip-*`, `.input`, `.input-mono`, `.field-label`, `.table`, `.table-hover`, `.mono`, `.section-title`, `.panel-hidden`;
- `src/components/ui/index.tsx` → `frontend/src/components/ui/index.tsx`. Primitives: `cx`, `Card`, `CardHeader`, `EmptyState`, `MetricTile`, `LiveChip`, `ProgressBar`, `SegmentedControl`, `Tabs`, `Field`, `Stepper`, `Spinner`, `InlineAlert`, `CopyButton`, `Pagination`;
- `src/components/ui/icons.tsx` (adds Transcoder icons: VOD, Live, Jobs);
- `src/components/layout/Sidebar.tsx` and `PageHeader.tsx`.

The `CascadaModal.tsx` dialog pattern becomes a shared `Modal`.

**Shell (`App.tsx`).**
- Light page ground (`surface.sunken`) with white cards.
- Fixed dark rail on the left, as in StreamLens:
  - brand mark, "Transcoder / Samsung TV Plus";
  - nav **VOD**, **Live**, **Jobs**;
  - active item gets the pink accent bar;
  - **collapse/expand arrow** at the bottom, 232 ↔ 72 px, remembered in localStorage, auto-collapsed under 1024 px;
  - health pill at the bottom, fed by `/api/health` (ffmpeg / AV1 / DB degraded).
- Every page opens with `PageHeader`: title, subtitle, status and actions on the right.
- Routes stay real URLs (`/transcoder/vod|live|jobs`). Server data moves to `@tanstack/react-query` as in StreamLens: jobs and job details refetch on mount and on window focus. This replaces the `location.key` remount, while forms keep their state when you switch tabs.

**Screens (behaviour unchanged, re-skinned and restructured).**
- **VOD** — four numbered **collapsible cards**, each with a chevron:
  - 1 Input — type, URL with Validate, clips stepper, subtitles;
  - 2 Output — destination with `SegmentedControl` LOCAL/S3, HLS settings;
  - 3 Video & Audio — template select plus a ladder table; AV1 library, preset and container appear inline when AV1 is chosen;
  - 4 ESAM.
  - Validation errors sit at the top as `InlineAlert`.
  - Actions in the header: **Start Transcoding** (`btn-primary`, Samsung blue), Reset (`btn-ghost`).
- **Live** — same card layout: Input with Loop input, Output (HLS/RTMP; LOCAL/S3/MediaPackage), Video & Audio.
  - Edit mode shows an "Editing <id>" chip and an **Update & Restart** button.
  - Stop Channel uses `btn-accent` (TV Plus pink).
- **Jobs**:
  - `MetricRow` tiles: Running, Live on air, Completed today, Failed;
  - filters as `SegmentedControl` (type) and status chips;
  - `.table.table-hover` with paging. Job IDs, URLs and timestamps in mono.
  - Status chips: RUNNING blue, COMPLETED clean green, FAILED pink, STOPPED violet, PENDING neutral. The word always appears too, so colour is never the only signal.
  - VOD rows show a `ProgressBar`; live rows show `LiveChip` "In Progress" plus uptime.
  - Row actions as icon buttons with titles: Details, Logs, Clone, Edit (Live), Stop, Delete.
  - Details and Logs open in `Modal`. Logs use the `.manifest-pane` mono panel. Copy Config uses `CopyButton`.
- **Rules carried over from StreamLens's CLAUDE.md:**
  - no colour outside the palette;
  - the spectrum gradient only for high-significance moments (not used for routine UI);
  - monospace only for machine evidence;
  - One UI Sans → SamsungOne → Inter font stack.
- Tooling: `npm run build` = `tsc --noEmit && vite build`; ESLint and Vitest configs copied from StreamLens.
- Vitest tests for:
  - the prefill builders;
  - status-chip mapping;
  - rail collapse persistence.

### Phase 5 — Deploy kit (adapted from RBA, renamed)
- `deploy/prereqs-ubuntu.sh` installs Python 3.12, Node 22, nginx, mysql-client, and FFmpeg with x264, x265, svtav1, aom and rav1e.
- `deploy/install.sh`:
  - supports `--base-path` and `--snippet-only`;
  - creates user `transcoder` and installs to `/opt/transcoder`, with data in `/var/lib/transcoder`;
  - checks the ports first and refuses 8001, 8010 and 8080;
  - keeps an existing `.env`;
  - runs migrations and restarts.
- `deploy/transcoder-backend.service`: hardened like `rba-backend.service`, plus `KillMode=control-group`.
- `deploy/transcoder-frontend.nginx.conf`: listens on :8090, with `/healthz`.
- `frontend/nginx/transcoder-locations.conf.template`: RBA's template without auth or WebSocket blocks. It keeps a commented `auth_request` slot for your future login; `client_max_body_size 16m`.
- `Makefile` and `.github/workflows/ci.yml`: pytest on sqlite; frontend lint, typecheck, test and build.

### Phase 6 — Docs
- `docs/PRODUCTION_DEPLOYMENT.md`: install, upgrade, operate, verification checklist.
- Refresh `docs/INFRA_REQUEST.md` if anything changed.
- README: environments and ports table; a UI section pointing to Signal Clarity.

Each phase is one commit on `claude/transcoder-vod-live-platform-Osi7h`, made as `ipiyushrajput`.

## Critical files
- **Backend, modify:**
  - `transcoder/backend/app.py`, `database.py`, `s3_uploader.py`;
  - `vod_transcoder.py`, `live_transcoder.py`, `input_validator.py`, `hls_input.py`;
  - `routes/common_routes.py`, `routes/vod_routes.py`, `routes/live_routes.py`;
  - `requirements.txt`.
- **Backend, add:** `config.py`, `wsgi.py`, `.env.example`, `net_guard.py`, `logging_setup.py`, `routes/health_routes.py`, `alembic/`.
- **Frontend, replace:** every file under `transcoder/frontend/src/components/` (MUI → Signal Clarity TSX); `App.jsx` → `App.tsx`; `main.jsx`; `api/transcoder.js` → `api/client.ts`; delete `theme/theme.js`.
- **Frontend, add:** `tailwind.config.js`, `postcss.config.js`, `tsconfig.json`, `src/theme/index.css`, `src/components/ui/*`, `src/components/layout/*`.
- **Repo, add:** `deploy/*`, `Makefile`, `.github/workflows/ci.yml`, `docs/PRODUCTION_DEPLOYMENT.md`.
- **Reuse from StreamLens** (`/home/user/ipiyushrajput/rebuffer-analyzer`):
  - frontend tokens and components: `frontend/tailwind.config.js`, `src/theme/index.css`, `src/components/ui/index.tsx`, `ui/icons.tsx`, `layout/Sidebar.tsx`, `layout/PageHeader.tsx`, `vite.config.ts`;
  - deploy files: `deploy/install.sh`, `deploy/rba-backend.service`, `frontend/nginx/streamlens-locations.conf.template`;
  - backend config pattern: `backend/app/config.py`.

## Verification
**Backend**
- `pytest`: the existing 48 tests plus new ones for:
  - env selection and unknown-env refusal;
  - no default password;
  - CORS per environment;
  - password never returned;
  - output-root escape rejected;
  - SSRF guard;
  - restart reconcile;
  - health endpoint.

**Frontend**
- `npm run build` (typecheck, then build) with `/transcoder/` asset paths.
- Vitest suite passes.
- No `@mui` import left (grep).

**Visual** — Playwright, which is preinstalled:
- screenshot VOD, Live and Jobs, rail expanded and collapsed;
- compare side by side with StreamLens screenshots: palette, rail, header, cards, buttons and chips match;
- check that collapsible cards and the rail arrow work, and that the collapse state survives a reload.

**End to end in this container** (gunicorn + nginx through `install.sh`, or `make serve`):
- `:8090/transcoder/healthz` returns `ok`;
- `/transcoder/api/jobs` returns JSON;
- `/transcoder/jobs` returns the app;
- `/transcoder` redirects with 301;
- run a short VOD job and a looping live channel from the new UI, then edit the channel and confirm it is the same job;
- restart the service mid-channel: no ghost RUNNING rows and no orphan ffmpeg.

**Deployed dev** — checklist in `PRODUCTION_DEPLOYMENT.md`:
- `https://tvplus-self-serve-dev.samsungcloud.tv/transcoder/healthz`;
- `/transcoder/health` all green;
- a job uploads to S3 and plays through CloudFront.
