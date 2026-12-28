# Inhouse Transcoder — Samsung TV Plus

A self-hosted media transcoding platform for VOD (in the spirit of AWS MediaConvert) and live
channels (in the spirit of AWS MediaLive). Python/Flask backend served by gunicorn, a React +
TypeScript frontend in StreamLens's **Signal Clarity** design system, MySQL for job state and
FFmpeg for every encode and package.

It is deployed like StreamLens (Rebuffer-Analyzer): one EC2 instance per environment behind the
shared ALB, under the path **`/transcoder/`**, configured only from a git-ignored `backend/.env`.

| Document | For |
|---|---|
| [`docs/INFRA_REQUEST.md`](docs/INFRA_REQUEST.md) | The infra team: ports, ALB, security groups, EC2, RDS, S3, IAM, CloudFront |
| [`docs/PRODUCTION_DEPLOYMENT.md`](docs/PRODUCTION_DEPLOYMENT.md) | Installing, upgrading, operating and verifying an environment |
| [`docs/VOD_ENGINE.md`](docs/VOD_ENGINE.md) | How a VOD job runs (AI-Transcoder parity): stages, FFmpeg commands, follow-source options, ESAM, validation, S3 publish |
| [`docs/PRODUCTION_READINESS_PLAN.md`](docs/PRODUCTION_READINESS_PLAN.md) | The phased plan this setup was built from |
| This README | Architecture, local development, API and FFmpeg reference |

## Table of Contents

- [Environments, URLs and ports](#environments-urls-and-ports)
- [Repository Layout](#repository-layout)
- [Local Development](#local-development)
- [Configuration (`backend/.env`)](#configuration-backendenv)
- [Backend Architecture](#backend-architecture)
- [Frontend Architecture (Signal Clarity)](#frontend-architecture-signal-clarity)
- [Database Schema](#database-schema)
- [API Reference](#api-reference)
- [FFmpeg Command Structure](#ffmpeg-command-structure)
- [ESAM Ad Signaling](#esam-ad-signaling)
- [S3 Upload Strategy](#s3-upload-strategy)
- [Video Templates](#video-templates)
- [Live Transcoder Behaviour](#live-transcoder-behaviour)
- [Key Design Decisions](#key-design-decisions)
- [Legacy Scripts](#legacy-scripts)

---

## Environments, URLs and ports

`TRANSCODER_ENV` selects one row of the table in `backend/config.py`; `.env` can override any
value. An unknown name stops the backend at startup.

| `TRANSCODER_ENV` | UI | API |
|---|---|---|
| `local` (default) | `http://localhost:5173/transcoder/` (dev) · `:8090` (`make serve`) | same origin, `/transcoder/api/*` |
| `dev` | `https://tvplus-self-serve-dev.samsungcloud.tv/transcoder/` | `https://tvplus-self-serve-dev.samsungcloud.tv/transcoder/api/*` |
| `stg` | `https://tvplus-self-serve-stg.samsungcloud.tv/transcoder/` *(host to confirm)* | `…/transcoder/api/*` |
| `prd` | `https://tvplus-self-serve.samsungcloud.tv/transcoder/` *(host to confirm)* | `…/transcoder/api/*` |

| Port | What | Reachable from |
|---|---|---|
| **8090** | nginx: the UI and the API under `/transcoder/` | the ALB only |
| **8020** | backend (gunicorn), `127.0.0.1` | the instance itself only |
| *never* | 8001 (Metanalyser), 8010 and 8080 (StreamLens) | — |

The ALB health check is `GET /transcoder/healthz` (nginx alone). `/transcoder/health` is the
backend's full health report.

---

## Repository Layout

```
.
├── Makefile                         # dev, serve, test, lint, migrate
├── .github/workflows/ci.yml         # backend + frontend + deploy-script checks
├── deploy/
│   ├── prereqs-ubuntu.sh            # system packages (Python 3.12+, Node 22, nginx, FFmpeg …)
│   ├── install.sh                   # idempotent install/upgrade of one environment
│   ├── transcoder-backend.service   # systemd unit (gunicorn, KillMode=control-group)
│   ├── transcoder-frontend.nginx.conf  # nginx site on :8090
│   └── transcoder.logrotate         # per-channel FFmpeg logs
├── docs/                            # INFRA_REQUEST, PRODUCTION_DEPLOYMENT, plan, screenshots
└── transcoder/
    ├── backend/
    │   ├── config.py                # Settings from backend/.env; local/dev/stg/prd table
    │   ├── .env.example             # every setting, documented (copy to .env)
    │   ├── app.py · wsgi.py · gunicorn.conf.py
    │   ├── database.py              # SQLAlchemy models (MySQL; sqlite for tests/laptops)
    │   ├── migrations.py · alembic/ # schema migrations (python -m migrations upgrade|status)
    │   ├── lifecycle.py             # startup: reconcile jobs after a restart, cleanup
    │   ├── safety.py                # output confinement, input-URL (SSRF) guard, disk check
    │   ├── logging_setup.py         # JSON logs to stdout outside local; per-run log rotation
    │   ├── vod_transcoder.py        # clip -> merge -> segment VOD pipeline
    │   ├── live_transcoder.py       # live HLS/RTMP, loop input, restart supervision
    │   ├── hls_input.py             # ABR master -> best variant; finiteness detection
    │   ├── av1_utils.py             # AV1 encoder args, detection, validation
    │   ├── esam_processor.py · subtitle_processor.py · time_utils.py
    │   ├── input_validator.py · s3_uploader.py
    │   ├── routes/                  # vod, live, common, health (Flask blueprints)
    │   └── tests/                   # pytest, offline (sqlite, injected network)
    └── frontend/
        ├── tailwind.config.js       # Signal Clarity tokens (verbatim from StreamLens)
        ├── vite.config.ts           # base /transcoder/, dev proxy strips the prefix
        ├── nginx/transcoder-locations.conf.template
        └── src/
            ├── App.tsx · main.tsx   # shell: rail + routed pages (/vod, /live, /jobs)
            ├── api/                 # typed client (fetch) and API types
            ├── components/          # ui/ (StreamLens primitives), layout/ (rail, header),
            │                        # CollapsibleCard, Modal, VariantLadder, InputUrlField
            ├── pages/               # VodPage, LivePage, JobsPage
            ├── lib/                 # prefill/clone/edit, status, AV1, formatting (+ tests)
            └── theme/               # index.css (StreamLens), transcoder.css (additions)
```

---

## Local Development

Prerequisites: Python 3.12+, Node 20+, FFmpeg (with ffprobe) on `PATH`, and either a MySQL 8
server or nothing at all (sqlite).

```bash
make install                         # backend venv + frontend node_modules
cp transcoder/backend/.env.example transcoder/backend/.env
# Quickest: no MySQL needed
echo "DB_ENGINE=sqlite" >> transcoder/backend/.env
make dev                             # backend :8020 + Vite :5173 -> http://localhost:5173/transcoder/
```

With your own MySQL, set `DB_HOST`, `DB_USER`, `DB_PASSWORD` and `DB_NAME` in `.env` instead;
locally the database is created and migrated on startup (`DB_CREATE_DATABASE` and
`DB_AUTO_MIGRATE` default to on for `TRANSCODER_ENV=local` only).

| Command | Does |
|---|---|
| `make dev` | Flask on :8020 and Vite on :5173, the API proxied under `/transcoder/api` |
| `make serve` | gunicorn + the built bundle on `http://localhost:8090/transcoder/` (production-like) |
| `make test` | backend pytest (offline) + frontend Vitest |
| `make lint` | ruff + eslint + `tsc` |
| `make migrate` / `make migrate-status` | apply / check schema migrations |

Windows works for development (`python app.py` and `npm run dev` in two terminals); production
instances are Ubuntu.

---

## Configuration (`backend/.env`)

Every setting comes from the environment, which `backend/.env` fills; nothing secret has a
default in code. [`transcoder/backend/.env.example`](transcoder/backend/.env.example) documents
each one. The groups:

| Group | Keys |
|---|---|
| Environment | `TRANSCODER_ENV`, `TRANSCODER_PUBLIC_ORIGIN`, `TRANSCODER_CORS_ORIGINS` |
| Service | `TRANSCODER_HOST` (127.0.0.1), `TRANSCODER_PORT` (8020), `TRANSCODER_BASE_PATH` (/transcoder) |
| Database | `DB_ENGINE` (mysql/sqlite), `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`, `DB_POOL_SIZE`, `DB_CREATE_DATABASE`, `DB_AUTO_MIGRATE` |
| Directories | `TRANSCODER_DATA_DIR`, `TRANSCODER_WORK_DIR`, `TRANSCODER_LOG_DIR`, `TRANSCODER_OUTPUT_ROOT` |
| Tools | `FFMPEG_PATH`, `FFPROBE_PATH` |
| Limits | `MAX_VOD_JOBS`, `MAX_LIVE_CHANNELS`, `TRANSCODER_RESUME_LIVE`, `MIN_FREE_DISK_GB`, `LOG_RETENTION_DAYS` |
| S3 | `S3_BUCKET`, `S3_PREFIX`, `S3_REGION`, `S3_ENDPOINT_URL`, `CLOUDFRONT_DOMAIN` (no access keys: the instance role) |
| Inputs | `INPUT_ALLOW_PRIVATE_HOSTS`, `INPUT_ALLOW_LOCAL_FILES` (both on for local only) |

---

## Backend Architecture

### Process model

gunicorn runs **one worker with 16 threads** (`gunicorn.conf.py`). Running VOD jobs and live
channels — their FFmpeg processes, progress and stop handles — live in the memory of the
process that started them, so a second worker could not see them. Encodes run in background
threads and FFmpeg child processes, never in request threads.

At startup (`lifecycle.py`) the backend brings the database in line with reality: VOD jobs left
`RUNNING` by a previous process are marked `FAILED` ("interrupted by restart"), live channels
that were running are resumed under the **same job id** (or marked `STOPPED` with
`TRANSCODER_RESUME_LIVE=false`), an FFmpeg a crash left behind is stopped (by its recorded PID,
verified through `/proc`), and orphaned work directories and old channel logs are removed.
systemd's `KillMode=control-group` stops FFmpeg together with the service.

### Modules

| Module | Role |
|---|---|
| `config.py` | `Settings` read once from `backend/.env`; the environment table |
| `app.py` / `wsgi.py` | `create_app()`: logging, CORS from the environment (never `*`), ProxyFix for one nginx hop, database, blueprints, startup reconcile |
| `database.py` | Models `Job`, `JobVariant`, `JobClip`; `init_db()` connects (no root, no CREATE DATABASE outside local) and migrates when `DB_AUTO_MIGRATE` |
| `migrations.py`, `alembic/` | Baseline + later migrations; adopts a pre-Alembic database without recreating it |
| `safety.py` | LOCAL output confined to `TRANSCODER_OUTPUT_ROOT`; input/probe URLs refused when they resolve to private, link-local or metadata addresses; free-disk check; S3 bucket required |
| `vod_transcoder.py` | Clip → merge → segment pipeline with frame-precise GOPs, uniform EXTINF, subtitle alignment, ESAM injection, AV1 in fMP4 |
| `live_transcoder.py` | Live HLS / RTMP, ABR master resolution, loop input with restart supervision, AV1 in fMP4 |
| `hls_input.py` | Master playlist → highest-resolution variant; finiteness (`#EXT-X-ENDLIST`) |
| `av1_utils.py` | Per-library args (SVT-AV1, libaom, rav1e), detection of what FFmpeg has, validation |
| `s3_uploader.py` | IAM-role S3 client; watchdog + periodic upload; S3 layout under `S3_PREFIX` |
| `routes/health_routes.py` | `/api/health` (DB, schema, FFmpeg, AV1, disk, running) and `/api/metrics` (Prometheus) |

Logs: JSON lines on stdout (journald) outside `local`; per-channel FFmpeg logs in
`TRANSCODER_LOG_DIR/<channel>.log`, the previous three runs kept as `.log.1–3`.

---

## Frontend Architecture (Signal Clarity)

The UI uses StreamLens's design system and stack — **React 18 + TypeScript + Tailwind**,
**React Query** for server data, **React Router** for real URLs — so both tools look and behave
the same. Light page ground and white cards; a fixed dark navigation rail; Samsung blue
`#1428A0` for primary actions, TV Plus pink `#FF2D55` for stop/delete, violet for secondary
emphasis and green for a clean result; Inter (One UI Sans / SamsungOne where installed) and
JetBrains Mono only for machine values (URLs, ids, timestamps, logs).

| Part | Notes |
|---|---|
| `tailwind.config.js`, `theme/index.css`, `components/ui/index.tsx`, `ui/icons.tsx`, `layout/PageHeader.tsx` | **Verbatim copies from `rebuffer-analyzer/frontend`** — re-sync them from there rather than editing |
| `theme/transcoder.css`, `ui/forms.tsx`, `Modal.tsx`, `CollapsibleCard.tsx` | Transcoder additions, built only from those tokens |
| `layout/Sidebar.tsx` | StreamLens's rail with VOD, Live, Jobs; collapse arrow (232 ↔ 72 px, remembered, auto-collapsed under 1024 px); health pill from `/api/health` |
| `pages/VodPage.tsx` | Four numbered collapsible cards: Input (URL check, clips, subtitles), Output, Video & audio, Ad signaling (ESAM) |
| `pages/LivePage.tsx` | Input (with **Loop input**), Output (HLS/RTMP; server dir/S3/MediaPackage), Video & audio. Edit mode updates the same job and restarts it |
| `pages/JobsPage.tsx` | Metric tiles, filters, table (VOD progress bar; live **In progress** + uptime), Details (Copy config), Logs (10 s refresh while running), Clone, Edit, Stop, Delete |
| `components/VariantLadder.tsx` | Rendition ladder shared by VOD and Live; AV1 library/speed/container, only the libraries this server's FFmpeg has |

Routes are `/transcoder/vod` and `/transcoder/live` (the tables) and `/transcoder/vod/new` and
`/transcoder/live/new` (the forms, also with `?clone=<id>` or `?edit=<id>`). Every move is a page
load with fresh data; a form with unsaved input asks first. The tables refresh hourly or on
demand. Old `/transcoder/jobs` links lead to the right table.

Screenshots: [`docs/screenshots/`](docs/screenshots/).

---

## Database Schema

MySQL 8 (RDS in deployed environments), database `transcoder`, accessed by the least-privilege user in `backend/.env`. The schema is owned by Alembic (`transcoder/backend/alembic/`); the tables below are the models in `database.py`. sqlite is supported for tests and laptops.

### jobs

Primary job tracking table. One row per transcoding job (VOD or LIVE).

| Column | Type | Notes |
|---|---|---|
| id | INT AUTO_INCREMENT PK | |
| job_id | VARCHAR(36) | UUID, unique |
| type | ENUM('VOD','LIVE') | |
| status | ENUM('pending','running','completed','failed','stopped') | |
| name | VARCHAR(255) | User-supplied job label |
| input_url | TEXT | Source URL or local path |
| input_type | VARCHAR(50) | url, local, rtmp, srt, hls, file |
| output_type | VARCHAR(10) | hls, mp4, rtmp |
| output_destination | VARCHAR(20) | s3, local, mediapackage |
| s3_bucket | VARCHAR(255) | |
| s3_path | VARCHAR(1024) | Key prefix within bucket |
| s3_cloudfront_domain | VARCHAR(255) | Used to build playback URL |
| local_path | VARCHAR(1024) | Filesystem output path |
| mediapackage_url | TEXT | MediaPackage ingest endpoint |
| mediapackage_user | VARCHAR(255) | HTTP Basic Auth username |
| mediapackage_password | VARCHAR(255) | HTTP Basic Auth password |
| master_filename | VARCHAR(255) | e.g. `channel` → `channel.m3u8` |
| segment_length | INT | HLS segment duration in seconds (default 6) |
| hls_playlist_type | VARCHAR(10) | vod, event, or live |
| hls_flags | VARCHAR(255) | e.g. `independent_segments` |
| hls_list_size | INT | Sliding window size (live mode) |
| preset | VARCHAR(50) | FFmpeg encoder preset (e.g. `slower`) |
| subtitle_url | TEXT | WebVTT or SRT source |
| subtitle_language | VARCHAR(10) | BCP-47 language tag |
| esam_enabled | TINYINT(1) | |
| esam_scc_xml | LONGTEXT | Full SCC XML payload |
| esam_mcc_xml | LONGTEXT | Full MCC XML payload |
| rtmp_output_url | TEXT | RTMP push destination (live re-stream) |
| playback_url | TEXT | Final viewer-facing URL |
| process_pid | INT | OS PID of the FFmpeg subprocess |
| error_message | TEXT | FFmpeg stderr excerpt on failure |
| started_at | DATETIME | |
| completed_at | DATETIME | |
| created_at | DATETIME | DEFAULT NOW() |
| updated_at | DATETIME | ON UPDATE NOW() |

### job_variants

One row per output rendition (ladder rung). FK to `jobs.id`.

| Column | Type | Notes |
|---|---|---|
| id | INT AUTO_INCREMENT PK | |
| job_id | INT | FK → jobs.id |
| width | INT | e.g. 1920 |
| height | INT | e.g. 1080 |
| video_codec | VARCHAR(20) | libx264 or libx265 |
| video_bitrate | VARCHAR(20) | e.g. `3000k` |
| framerate | VARCHAR(10) | e.g. `30`, `29.97` |
| gop | INT | GOP size in frames or seconds (see GopSizeUnits) |
| reference_frames | INT | `-refs` parameter |
| profile | VARCHAR(20) | main, high, etc. |
| level | VARCHAR(10) | e.g. `4`, `3.1` |
| audio_codec | VARCHAR(20) | aac |
| audio_bitrate | VARCHAR(20) | e.g. `128k` |
| sample_rate | INT | e.g. 48000 |
| bandwidth | INT | Declared BANDWIDTH in master playlist (bps) |
| created_at | DATETIME | |

### job_clips

Input clipping segments, processed in order. FK to `jobs.id`.

| Column | Type | Notes |
|---|---|---|
| id | INT AUTO_INCREMENT PK | |
| job_id | INT | FK → jobs.id |
| start_timecode | VARCHAR(20) | SMPTE `HH:MM:SS:FF` |
| end_timecode | VARCHAR(20) | SMPTE `HH:MM:SS:FF` |
| clip_order | INT | Determines concat sequence |
| created_at | DATETIME | |

---

## API Reference

The backend serves these under `/api`. Through nginx they are published under the base path: `https://<host>/transcoder/api/...` (e.g. `/transcoder/api/jobs`). The frontend's typed client (`src/api/client.ts`) uses the page's own base, so it needs no configured URL.

### VOD Endpoints

#### POST /api/vod/validate-input

Quick reachability check without probing codec metadata.

Request body:
```json
{ "url": "https://example.com/video.mp4" }
```

Response `200`:
```json
{ "valid": true, "message": "URL is accessible" }
```

Response `400`:
```json
{ "valid": false, "message": "Input URL returned 404 Not Found" }
```

#### POST /api/vod/probe

Full ffprobe interrogation. Returns stream metadata.

Request body:
```json
{ "url": "https://example.com/video.mp4" }
```

Response `200`:
```json
{
  "duration": 3600.0,
  "video": { "codec": "h264", "width": 1920, "height": 1080, "fps": 29.97 },
  "audio": { "codec": "aac", "sample_rate": 48000, "channels": 2 }
}
```

#### POST /api/vod/start

Creates a job record and starts the VOD FFmpeg pipeline.

Request body:
```json
{
  "name": "My VOD Job",
  "input_url": "https://example.com/video.mp4",
  "input_type": "url",
  "output_type": "hls",
  "output_destination": "s3",
  "s3_bucket": "my-bucket",
  "s3_path": "output/my-vod-job",
  "s3_cloudfront_domain": "https://d123.cloudfront.net",
  "master_filename": "channel",
  "segment_length": 6,
  "hls_playlist_type": "vod",
  "hls_flags": "independent_segments",
  "preset": "slower",
  "subtitle_url": "https://example.com/subs.vtt",
  "subtitle_language": "en",
  "esam_enabled": true,
  "esam_scc_xml": "<SignalProcessingNotification>...</SignalProcessingNotification>",
  "esam_mcc_xml": "<ManifestConfirmConditionNotification>...</ManifestConfirmConditionNotification>",
  "variants": [
    {
      "width": 1920, "height": 1080,
      "video_codec": "libx264", "video_bitrate": "3000k",
      "framerate": "30", "gop": 6,
      "reference_frames": 2, "profile": "high", "level": "4",
      "audio_codec": "aac", "audio_bitrate": "128k", "sample_rate": 48000
    }
  ],
  "clips": [
    { "start_timecode": "00:01:00:00", "end_timecode": "00:05:00:00", "clip_order": 1 }
  ]
}
```

Response `202`:
```json
{ "job_id": "550e8400-e29b-41d4-a716-446655440000" }
```

#### POST /api/vod/stop

Request body:
```json
{ "job_id": "550e8400-e29b-41d4-a716-446655440000" }
```

Sends SIGTERM to the stored PID; escalates to SIGKILL after 10 seconds if the process has not exited.

### Live Endpoints

#### POST /api/live/validate-input

Same contract as VOD validate-input, adapted for stream URLs (RTMP, SRT).

#### POST /api/live/start

Request body (representative):
```json
{
  "name": "My Live Channel",
  "input_url": "rtmp://ingest.example.com/live/stream-key",
  "input_type": "rtmp",
  "output_type": "hls",
  "output_destination": "s3",
  "s3_bucket": "my-live-bucket",
  "s3_path": "live/channel1",
  "s3_cloudfront_domain": "https://d456.cloudfront.net",
  "master_filename": "index",
  "segment_length": 6,
  "hls_playlist_type": "event",
  "hls_list_size": 5,
  "variants": [ ... ]
}
```

The channel is saved with status `PENDING` ("Starting"), then started in the background. The
request waits up to 20 s for it:

| Answer | Meaning |
|---|---|
| `200` | On air: `channel_id`, `status: RUNNING`, `playback_url` |
| `202` | The input is slow and the channel is still starting; its row ends as RUNNING or FAILED |
| `500` | It could not start; `error` says why. Nothing is kept of a new channel |
| `409` | This channel is still starting |
| `429` | The channel limit is reached (channels that are starting count) |

An input that does not answer is given up on after 30 s per read.

#### POST /api/live/:channel_id/start

Starts a stopped, completed or failed channel again: same id, same saved settings (the stored
MediaPackage password included; overlays whose time has passed are left out). Same answers as
above. A channel that is already running is left as it is.

#### POST /api/live/stop

Body: `{"channel_id": "..."}`. Also cancels a channel that is still starting.

### Common Endpoints

#### GET /api/jobs

Returns all jobs ordered by `created_at` descending. Optionally supports `?type=VOD`, `?status=running`.

#### GET /api/jobs/:job_id

Full job detail including nested `variants` array and `clips` array.

#### GET /api/jobs/:job_id/logs

Returns last 200 lines of FFmpeg stderr log for the job. Frontend polls this every 5 seconds in `JobDetailModal`.

#### DELETE /api/jobs/:job_id

Removes the job record from the database. Does not stop a running process (use the stop endpoint first).

#### GET /api/templates

Returns the video template definitions from the backend configuration. Used to populate the template dropdown in `VideoAudioConfig.jsx`.

#### GET /api/status

```json
{
  "status": "ok",
  "active_jobs": 3,
  "db": "connected"
}
```

#### POST /api/live/update

Updates an **existing** live channel in place (same `channel_id`; never a new job): stops it if
running, overwrites the job row and its renditions, then restarts or starts it. Body: the same
fields as `/api/live/start` plus `channel_id`, and optionally `auto_start: false` to save only.
A blank `mediapackage_password` keeps the stored one.

#### GET /api/health

Database, schema revision, ffmpeg/ffprobe, available AV1 encoders, free disk, running counts
and limits. Always 200 while the process answers; `status` is `ok` or `degraded` and
`degraded` names what is wrong. Published as `/transcoder/health`.

#### GET /api/metrics

Prometheus text: `transcoder_up`, `transcoder_vod_jobs_running`,
`transcoder_live_channels_running`, `transcoder_live_loop_restarts`,
`transcoder_work_disk_free_bytes`, `transcoder_database_up`, `transcoder_jobs{type,status}`.
nginx refuses it when the request came through the ALB.

#### GET /api/av1-encoders

`{"all": [...], "available": [...], "default": "libsvtav1"}` — which AV1 libraries this
server's FFmpeg was built with; the UI offers only those.

#### Errors that protect the host

| Status | When |
|---|---|
| 400 | Input/subtitle URL resolves to a private, link-local or metadata address (outside local); a LOCAL output path outside `TRANSCODER_OUTPUT_ROOT`; S3 without any bucket; an AV1 library this FFmpeg lacks |
| 429 | `MAX_VOD_JOBS` / `MAX_LIVE_CHANNELS` already running |
| 507 | Less than `MIN_FREE_DISK_GB` free on the work volume |

Job responses never contain the MediaPackage password; they carry `mediapackage_password_set`.

---

## FFmpeg Command Structure

> The VOD pipeline now follows AI-Transcoder; [`docs/VOD_ENGINE.md`](docs/VOD_ENGINE.md) is the
> current description of its commands. The notes below describe the earlier design where they differ.

### VOD Multi-Bitrate HLS

The central VOD encode is a single FFmpeg invocation using `filter_complex` to split the decoded video into N renditions without re-reading the input:

```
ffmpeg -y
  -thread_queue_size 1024
  [-t <duration>]
  [-safe 0]                          # only when input is an ffconcat file
  -i <input>
  -filter_complex "
    [0:v]split=N[v0][v1]...[vN-1];
    [v0]scale=w=1920:h=1080[v0out];
    [v1]scale=w=1280:h=720[v1out];
    ...
    [0:a]asplit=N[a0out][a1out]...[aN-1out]
  "
  # Per-rendition output streams:
  -map [v0out] -map [a0out]
    -c:v:0 libx264 -x264-params "rc-lookahead=32:bframes=3:level=4:ref=2:nal-hrd=cbr:bitrate=3000:vbv-maxrate=3000:vbv-bufsize=6000"
    -preset:v:0 slower
    -b:v:0 3000k
    -force_key_frames:v:0 "expr:gte(t,n_forced*6)"
    -c:a:0 aac -b:a:0 128k
  -map [v1out] -map [a1out]
    -c:v:1 libx264 -x264-params "rc-lookahead=32:bframes=3:level=3.1:ref=2:nal-hrd=cbr:bitrate=1500:vbv-maxrate=1500:vbv-bufsize=3000"
    -preset:v:1 slower
    -b:v:1 1500k
    -force_key_frames:v:1 "expr:gte(t,n_forced*6)"
    -c:a:1 aac -b:a:1 128k
  ...
  -var_stream_map "v:0,a:0,name:1080p v:1,a:1,name:720p ..."
  -f hls
  -start_number 1
  -hls_time 6
  -hls_playlist_type vod
  -master_pl_name channel.m3u8
  -hls_segment_filename <output_dir>/channel_%v_%05d.ts
  -hls_flags independent_segments
  -hls_segment_type mpegts
  -y <output_dir>/channel_%v.m3u8
```

Key points:
- `split=N` / `asplit=N` avoids decoding the input N times.
- `force_key_frames "expr:gte(t,n_forced*6)"` aligns keyframes to segment boundaries regardless of source content, which is essential for correct HLS seeks.
- H.265 streams get `-tag:v:{i} hvc1` for Apple device compatibility.
- When H.265 is used, `crf` replaces the `-b:v` bitrate target (CRF values per rendition: 1080p→26.2, 720p→26.4, 540p→27.1, 360p→29.0).
- Deinterlacing: if a rendition has `interlace_mode = PROGRESSIVE` the filter prepends `yadif=mode=0:parity=auto:deint=1` before the scale filter.

### Input Clipping with ffconcat

When clips are defined, clipping is handled without re-encoding by writing an `ffconcat` manifest:

```
ffconcat version 1.0

file '/absolute/path/to/input.mp4'
inpoint 60.0
outpoint 300.0

file '/absolute/path/to/input.mp4'
inpoint 600.0
outpoint 900.0
```

This is passed as the input to the main encode command with `-safe 0`. Subtitle clips are extracted segment-by-segment with individual FFmpeg WebVTT copy commands, then concatenated into a second `ffconcat` file.

Timecode conversion from SMPTE `HH:MM:SS:FF` to fractional seconds uses Python's `fractions.Fraction` to handle non-integer frame rates (e.g. 29.97 = 30000/1001):

```python
seconds = hh * 3600 + mm * 60 + ss + ff / fps
```

### Subtitle HLS Playlist Generation

Subtitles are processed in a separate FFmpeg pass before the main encode:

```
ffmpeg -y [-safe 0] [-t <duration>]
  -i <subtitle_input_or_ffconcat>
  -map 0:0
  -c:s webvtt
  -f segment
  -segment_time 6
  -segment_list_type m3u8
  -hls_playlist_type vod
  -segment_list <output_dir>/channel_en-vtt.m3u8
  -segment_format webvtt
  <output_dir>/channel_en-vtt_%05d.vtt
```

After generation, the master playlist is rewritten to add:

```m3u8
#EXT-X-VERSION:3
#EXT-X-INDEPENDENT-SEGMENTS
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",DEFAULT=YES,AUTOSELECT=YES,FORCED=NO,LANGUAGE="en",URI="channel_en-vtt.m3u8"
```

And each `#EXT-X-STREAM-INF` line gets `,SUBTITLES="subs"` appended.

### Audio Normalisation (Two-Pass Loudnorm)

**Pass 1** (analysis only):
```
ffmpeg -y -i <input> -vn -af loudnorm=print_format=json -f null -
```
FFmpeg prints a JSON block to stderr containing `input_i`, `input_lra`, `input_tp`.

**Pass 2** (included in main encode filter_complex):
```
[0:a]loudnorm=I=-23:LRA=7:TP=-2:measured_I=<input_i>:measured_LRA=<input_lra>:measured_TP=<input_tp>:print_format=summary,asplit=N[a0out][a1out]...
```

Target levels follow EBU R128: integrated loudness −23 LUFS, LRA 7 LU, true peak −2 dBTP.

### Live Streaming

For live sources FFmpeg is launched with `subprocess.Popen` (non-blocking):

```
ffmpeg -hide_banner -loglevel error
  -stream_loop -1          # file loop (file input type only)
  -i <rtmp|srt|hls|file>
  -filter_complex "..."    # same split/scale structure as VOD
  ...per-rendition codec flags...
  -hls_time 6
  -hls_list_size 5         # sliding window
  -hls_flags delete_segments+independent_segments
  -hls_segment_filename <dest>/%v/segment%04d.ts
  -master_pl_name index.m3u8
  -var_stream_map "..."
  -f hls <dest>/%v.m3u8
```

For RTMP output, FFmpeg outputs to `flv` format targeting the configured RTMP URL. For MediaPackage, the HLS output destination is the MediaPackage ingest URL with credentials embedded.

---

## ESAM Ad Signaling

ESAM (CableLabs ESAM specification) is used to inject ad break markers into HLS playlists compatible with SCTE-35/SCTE-67 downstream ad decisioning systems.

### XML Namespaces

| Prefix | URI |
|---|---|
| esam | `urn:cablelabs:iptvservices:esam:xsd:signal:1` |
| sig | `urn:cablelabs:md:xsd:signaling:3.0` |
| common | `urn:cablelabs:iptvservices:esam:xsd:common:1` |

### Signal Types

| segmentTypeId | Meaning | HLS Tag Inserted |
|---|---|---|
| 52 | Ad break start (CUE-OUT) | `#EXT-X-CUE-OUT:{duration}` |
| 53 | Ad break end (CUE-IN) | `#EXT-X-CUE-IN` |

Between CUE-OUT and CUE-IN, each intermediate segment gets:
```
#EXT-X-CUE-OUT-CONT:{elapsed:.3f}/{duration_int}
```

### Injection Flow

1. Parse SCC XML → sorted list of `{npt, duration, segmentTypeId, segmentEventId}` events
2. After HLS encode completes, call `process_playlist(master_m3u8, events)`
3. If master: discover variant URIs from `#EXT-X-STREAM-INF` lines, inject into each variant
4. Each variant is modified in-place; the master playlist itself is not modified (markers live in variants only)
5. If subtitles are present, the subtitle playlist also gets markers injected

The implementation mirrors what AWS Elemental MediaConvert produces for ESAM-enabled jobs.

---

## S3 Upload Strategy

### Real-Time Upload (Watchdog + Periodic Scanner)

Two mechanisms run in parallel to ensure no segments are lost:

**Watchdog observer** reacts to filesystem events:
- `.ts` segments: uploaded immediately on `on_created`
- `.m3u8` playlists: uploaded on `on_modified` with a 500 ms stabilisation delay (FFmpeg rewrites the playlist after each segment)
- File renames: handled via `on_moved` (FFmpeg may write to a `.tmp` file then rename)

**Periodic scanner** (2-second cycle):
- Glob scan for `**/*.ts` and `**/*.m3u8`
- Skips already-uploaded paths tracked in a `set`
- Catches any events missed by the watchdog under high inotify load

### Cleanup

On stop or natural completion:
1. Watchdog observer is stopped (`observer.stop()` + `observer.join(timeout=5)`)
2. Periodic scanner stop event is set
3. `upload_all_remaining_files` performs a final glob sweep
4. `shutil.rmtree(temp_dir)` removes the local working directory
5. FFmpeg stderr log file is deleted

### S3 Key Structure

```
s3://{s3_bucket}/{s3_path}/{relative_path_under_temp_dir}
```

Example: if `s3_path = "output/my-vod"` and FFmpeg writes `channel_1080p.m3u8` to `{temp_dir}/output/my-vod/`, the S3 key becomes `output/my-vod/channel_1080p.m3u8`.

---

## Video Templates

Templates are named groups of rendition definitions stored in the backend configuration. The frontend populates the template dropdown from `GET /api/templates`.

### h264_standard

Four renditions using libx264 with CBR via `nal-hrd=cbr`:

| Name | Resolution | Bitrate | x264-params |
|---|---|---|---|
| 1080p | 1920x1080 | 3000 kbps | `rc-lookahead=32:bframes=3:level=4:ref=2:nal-hrd=cbr:bitrate=3000:vbv-maxrate=3000:vbv-bufsize=6000` |
| 720p | 1280x720 | 1500 kbps | `rc-lookahead=32:bframes=3:level=3.1:ref=2:nal-hrd=cbr:bitrate=1500:vbv-maxrate=1500:vbv-bufsize=3000` |
| 540p | 960x540 | 1000 kbps | `rc-lookahead=32:bframes=3:level=3.1:ref=2:nal-hrd=cbr:bitrate=1000:vbv-maxrate=1000:vbv-bufsize=2000` |
| 360p | 640x360 | 500 kbps | `rc-lookahead=32:bframes=3:level=3.1:ref=2:nal-hrd=cbr:bitrate=500:vbv-maxrate=500:vbv-bufsize=1000` |

All renditions: preset=`slower`, threads=4, GOP=6 seconds, PROGRESSIVE deinterlace, audio AAC 128k.

### h265_standard

Four renditions using libx265 with CRF-based quality targeting (not CBR):

| Name | Resolution | CRF | x265-params |
|---|---|---|---|
| 1080p | 1920x1080 | 26.2 | `rc-lookahead=32:bframes=3:level=4:ref=2:vbv-maxrate=3200:vbv-bufsize=6400` |
| 720p | 1280x720 | 26.4 | `rc-lookahead=32:bframes=3:level=3.1:ref=2:vbv-maxrate=1700:vbv-bufsize=3400` |
| 540p | 960x540 | 27.1 | `rc-lookahead=32:bframes=3:level=3.1:ref=2:vbv-maxrate=1000:vbv-bufsize=2000` |
| 360p | 640x360 | 29.0 | `rc-lookahead=32:bframes=3:level=3.1:ref=2:vbv-maxrate=500:vbv-bufsize=1000` |

H.265 outputs include `-tag:v hvc1` for compatibility with Apple HLS players. VBV bufsize is 2x maxrate in all cases.

---

## Live Transcoder Behaviour

### HLS ABR input resolution

When a Live channel's input is an HLS **master** playlist (one listing several
`#EXT-X-STREAM-INF` variants), `hls_input.resolve_live_input()` fetches it once,
picks the best variant, and hands FFmpeg that variant's media playlist URL
directly. This stops FFmpeg re-fetching and re-evaluating the master and
guarantees the best available source quality is used.

- **Selection rule**: greatest resolution (pixel area) wins; `BANDWIDTH` breaks
  ties. Variants advertising no `RESOLUTION` rank below any that do, ordered by
  bandwidth among themselves.
- **Relative URIs** are resolved with `urljoin` against the master's **final**
  URL after redirects, so a redirected master still yields reachable variants.
- **`#EXT-X-I-FRAME-STREAM-INF` renditions are never selected** — they are
  trick-play tracks, not playable sources.
- **Attribute parsing honours quotes**, so `CODECS="avc1.4d401f,mp4a.40.2"` does
  not truncate the attribute list at its inner comma.

**Edge cases / fallbacks** — resolution never blocks a channel from starting.
Any of the following logs a warning and falls back to the URL the user supplied:
an unreachable or non-200 manifest, a response that is not a playlist, a master
declaring no playable variants, or a malformed `#EXT-X-STREAM-INF` with no URI
(that entry is skipped; other valid entries still parse). A media (non-master)
playlist is passed through untouched.

### Loop input

The **Loop input** checkbox restarts a finite source from the beginning when it
ends, so the live output continues indefinitely. It is persisted on the job
(`jobs.loop_input`) and applied on create, start, edit and restart.

- **Applies to finite sources**: MP4/MOV files, and HLS playlists that carry
  `#EXT-X-ENDLIST` (or `#EXT-X-PLAYLIST-TYPE:VOD`).
- **True live inputs**: the checkbox stays available, but looping is *not*
  applied to RTMP/SRT — they never reach an end. The UI says so inline and the
  backend logs that the request was a no-op.
- **Unknown finiteness** (e.g. the variant playlist could not be read): the
  user's choice is honoured, since `-stream_loop` is harmless on a source that
  never ends.
- **Mechanism**: `-stream_loop -1` (plus `-fflags +genpts` to keep timestamps
  monotonic across the wrap point). A supervisor in `_monitor_live_channel` is
  the backstop for demuxers that do not honour `-stream_loop`: if the process
  exits on its own while looping is active, the source is relaunched.
- **Runaway guard**: a run shorter than 5 s counts as a failed start rather than
  a completed pass; after 5 consecutive such failures the channel is marked
  FAILED instead of spinning in a hot restart loop. A deliberate stop sets
  `manual_stop` *before* terminating, so stopping never triggers a restart.

> **Note**: the Live builder always passes `-re` (read at native frame rate).
> Without it a file or VOD playlist is transcoded as fast as the CPU allows, so
> a 3-second clip emits hours of "live" segments in seconds — and looping makes
> that unbounded.

### Live job status

Live transcoding has no known end, so it has no meaningful completion
percentage. `/api/jobs` returns `progress_pct: null` for every LIVE job and the
UI renders **Running** (with uptime, and a LOOP chip when looping is active)
instead of a progress bar. PENDING, STOPPED, FAILED and COMPLETED render as
normal; a finished live channel shows "On air for" rather than a transcode
duration. VOD jobs show **In progress** and keep their percentage progress bar.
VOD jobs and live channels have a table each (`/vod`, `/live`).

### Editing a Live channel

`POST /api/live/update` updates an **existing** channel in place and never
creates a duplicate:

1. Look up the job by `channel_id` (404 if unknown; 400 if it is a VOD job).
2. Overwrite the job row and **replace** its variant ladder, keeping the same
   `job_id`. The settings are saved before the start, so a failed start keeps them.
3. If it is running, stop that process so new settings apply cleanly.
4. Restart (was running) or start (was stopped) that same `channel_id`.

`auto_start: false` saves the configuration without launching. The Jobs table's
Edit action does **not** stop the channel just to view its config — the running
stream is only interrupted when the user actually saves.

### Page data freshness

`TranscoderPage` renders the VOD/Live/Jobs tabs as real routes
(`/transcoder/vod|live|jobs`) and keys each routed component on `location.key`,
so navigating to a tab remounts it and it refetches. This covers client-side
navigation and direct page loads alike, so returning to a page after an edit
always shows the persisted configuration and current job state. A manual tab
switch also clears any pending clone/edit seed, so navigating by hand yields a
clean form.

### Tests

Backend tests live in `transcoder/backend/tests/` and run offline (no FFmpeg, no
MySQL — network access is injected, and the route tests use in-memory sqlite):

```bash
cd transcoder/backend && pytest
```

Coverage: master-playlist parsing and variant selection, relative/redirected URI
resolution, malformed-manifest fallbacks, finiteness detection, the loop
decision matrix, and in-place Live edit semantics (same `job_id`, no duplicates,
ladder replacement, running vs stopped paths).

---

## Key Design Decisions

**Single FFmpeg process for multi-bitrate encode**: Using `filter_complex` with `split`/`asplit` decodes the input once and encodes all renditions in a single pass. This minimises disk I/O and is more efficient than running a separate FFmpeg per rendition, at the cost of higher peak CPU usage.

**One process owns its jobs**: running jobs are held in the backend process that started them (one gunicorn worker, many threads), and the OS PID of each live FFmpeg is recorded in `jobs.process_pid`. After a restart, `lifecycle.py` reconciles the database: interrupted VOD jobs fail with a reason, live channels resume under the same job id, and a stale FFmpeg is stopped by its recorded PID.

**ffconcat for clipping instead of trim filter**: Using an `ffconcat` manifest with `inpoint`/`outpoint` is faster than the `trim` filter because FFmpeg can seek directly to the inpoint without decoding from the beginning. The trade-off is that the first keyframe before the inpoint may be included (non-key-frame seeks may cause a brief visual artifact).

**Two-phase S3 upload (watchdog + scanner)**: The watchdog provides low-latency uploads for live streams; the scanner is a safety net for any events dropped during high inotify activity. Both share a `set` of uploaded paths to prevent duplicate PUTs.

**ESAM injection as post-process**: Markers are injected into `.m3u8` files after FFmpeg completes, not during encoding. This avoids any interaction with FFmpeg's HLS muxer and keeps the injection logic fully independent. The downside is that the final playlists are not available until the full encode finishes (acceptable for VOD; for live, markers would need to be inserted via a playlist rewrite daemon).

**Subtitle playlist as a separate FFmpeg pass**: FFmpeg's HLS muxer does not support mixing subtitle streams into the same multi-variant output when using `var_stream_map`. Running subtitles as a separate pass with the `segment` muxer (not the `hls` muxer) gives full control over segment timing and ensures the subtitle playlist type is set to `vod`.

**Validation before FFmpeg**: start requests are checked in the routes and in `safety.py` (required fields, AV1 availability, URL guard, output confinement, S3 bucket, capacity, disk) before any FFmpeg command is built; each refusal is a plain-language 4xx.

**CORS from the environment table**: each environment allows only its own origin (local also allows the Vite dev server). The browser normally calls the API on the same origin through nginx, so CORS only matters in development.

**MySQL `pool_recycle=3600`**: MySQL closes idle connections after `wait_timeout` (default 8 hours), but under low traffic the pool can idle long enough to hit this. The 1-hour recycle ensures connections are periodically refreshed.

---

## Legacy Scripts

These files exist at the repository root and represent earlier standalone implementations. They are not used by the Flask application but contain useful reference logic.

### ffmpeg.py

A command-line VOD transcoder. Accepts arguments for `--input`, `--output`, `--template`, `--subtitle`, `--esam`, `--upload`, `--import` (MediaPackage), `--audio_norm`, `--generate-thumbnails`, `--duration`. Reads all configuration from `config.json`.

Key functions referenced and ported into the Flask backend:
- `timecode_to_seconds(tc, fps)` — SMPTE to float conversion
- `process_clippings(...)` — ffconcat generation for video and subtitles
- `process_subtitles(...)` — subtitle HLS playlist generation
- `update_master_playlist_for_subtitles(...)` — master M3U8 rewrite
- `run_loudnorm_analysis(...)` — two-pass loudnorm analysis
- `parse_esam_xml_string(...)` — ESAM XML parsing
- `inject_elemental_markers(...)` — per-variant CUE-OUT/CUE-IN injection
- `manage_mediapackage_vod_asset(...)` — full MediaPackage VOD lifecycle management
- `get_video_fps(...)` — ffprobe FPS extraction with Fraction parsing

### s3_transcoder.py

An earlier Flask application (port 5000) that handled live transcoding with real-time S3 upload. Uses the Watchdog + periodic scanner pattern that was carried forward into the full backend. Input validation (`validate_input_url`) and the `S3UploadHandler` class were ported directly. The `build_ffmpeg_command` function in this file constructs a simpler command (without `filter_complex`, using sequential `[0:v]scale` filters per rendition) and is superseded by the `filter_complex`-based approach in `vod_transcoder.py`.

### addevent.js

A React component (`AddEvent`) representing a UI prototype for the variant editor and job submission form. The production `VideoAudioConfig.jsx` and `VODTranscoder.jsx` components descend from this prototype. It shows the AVC 4K template definitions used in the legacy UI.

### config.json

Configuration file consumed by `ffmpeg.py`. Contains:
- `video_templates`: h264_standard and h265_standard rendition ladders (ported to backend config)
- `Esam.SignalProcessingNotification.SccXml`: sample ESAM SCC XML with 10 mid-roll + pre/post-roll events at NPT timestamps across a ~90-minute asset
- `Esam.ManifestConfirmConditionNotification.MccXml`: corresponding MCC XML
- `thumbnail_generation`: optional thumbnail extraction settings (interval, size, quality)
- `audio_normalization`: EBU R128 target levels
- `paths`: FFmpeg/ffprobe executable paths
- `s3.base_path`: default S3 destination prefix
