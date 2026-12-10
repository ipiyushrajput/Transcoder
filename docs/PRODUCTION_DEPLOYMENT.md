# Inhouse Transcoder — production deployment

How to install, upgrade, operate and verify the Transcoder in **dev**, **stg** and **prd**. What
infra provisions first (EC2, ALB rule, security groups, RDS, S3, IAM, CloudFront) is in
[`INFRA_REQUEST.md`](INFRA_REQUEST.md).

## 1. Architecture

```
Browser ─HTTPS 443─▶ ALB ─HTTP 8090─▶ EC2 ─ nginx ──127.0.0.1:8020──▶ gunicorn (Flask, 1 worker × 16 threads)
                     (rule /transcoder,          │                       │
                      /transcoder/*)             │                       ├─ FFmpeg processes (one per job / channel)
                                                 │                       ├─ TCP 3306 ─▶ RDS MySQL (database "transcoder")
                                                 └─ /transcoder/ (static) ├─ HTTPS ─▶ S3 (output), MediaPackage
                                                                         └─ HTTP(S) / RTMP 1935 / SRT ─▶ input sources
Players ─HTTPS─▶ CloudFront ─▶ S3
```

- One instance per environment runs nginx and the backend together.
- nginx serves the UI at `/transcoder/` and forwards `/transcoder/api/*` to the backend's
  `/api/*`, stripping the prefix.
- The backend binds to loopback only.
- Running jobs belong to the backend process. On a restart, live channels resume under the same
  job ids and interrupted VOD jobs are marked failed (`backend/lifecycle.py`).

| Path on the instance | What |
|---|---|
| `/opt/transcoder/backend` | Code and virtualenv (root-owned). `.env` here (640 `root:transcoder`) |
| `/opt/transcoder/www/transcoder/` | Built UI |
| `/var/lib/transcoder/work` | Encode work files (cleared at startup) |
| `/var/lib/transcoder/output` | LOCAL destination root (`TRANSCODER_OUTPUT_ROOT`) |
| `/var/lib/transcoder/logs` | Per-channel FFmpeg logs (`<channel>.log`, `.log.1–3`, logrotate) |
| `/etc/systemd/system/transcoder-backend.service` | The service |
| `/etc/nginx/conf.d/transcoder.conf`, `/etc/nginx/snippets/transcoder.conf` | nginx site (:8090) and locations |

## 2. Configuration — `backend/.env` per environment

Every value is in [`transcoder/backend/.env.example`](../transcoder/backend/.env.example).
Nothing secret is in git. Deliver the file to the instance over a secure channel. The
minimum for a deployed environment:

```ini
TRANSCODER_ENV=dev                      # dev | stg | prd
TRANSCODER_HOST=127.0.0.1
TRANSCODER_PORT=8020
TRANSCODER_BASE_PATH=/transcoder

DB_ENGINE=mysql
DB_HOST=transcoder-dev.xxxx.rds.amazonaws.com
DB_PORT=3306
DB_USER=transcoder
DB_PASSWORD=<from Secrets Manager>
DB_NAME=transcoder

TRANSCODER_DATA_DIR=/var/lib/transcoder
TRANSCODER_WORK_DIR=/var/lib/transcoder/work
TRANSCODER_LOG_DIR=/var/lib/transcoder/logs
TRANSCODER_OUTPUT_ROOT=/var/lib/transcoder/output

S3_BUCKET=tvplus-transcoder-dev-<account>
S3_PREFIX=dev
S3_REGION=us-west-2
CLOUDFRONT_DOMAIN=https://dxxxxxxxx.cloudfront.net

MAX_VOD_JOBS=4                          # size to the instance's vCPUs
MAX_LIVE_CHANNELS=10
```

`install.sh` writes everything except the database, S3 and environment values; it refuses to
start the service until those are filled in. The following are on by default only for `local`,
so a deployed environment needs nothing set for them:
- refusal of private, link-local and metadata input URLs;
- refusal of plain file inputs;
- confinement of LOCAL output to `TRANSCODER_OUTPUT_ROOT`.

stg/prd host names are assumptions until infra confirms them. If they differ, set
`TRANSCODER_PUBLIC_ORIGIN` and `TRANSCODER_CORS_ORIGINS` instead of changing code.

## 3. First install (per instance)

```bash
sudo apt-get update && sudo apt-get install -y git
sudo git clone https://github.com/ipiyushrajput/Transcoder.git /srv/transcoder
cd /srv/transcoder
sudo deploy/prereqs-ubuntu.sh          # Python 3.12+, Node 22, nginx, FFmpeg (+ encoder check), mysql-client
sudo install -d -m 755 /opt/transcoder/backend
sudo install -m 600 /path/to/dev.env /opt/transcoder/backend/.env   # install.sh sets 640 root:transcoder
sudo deploy/install.sh                 # venv, migrations, systemd unit, frontend build, nginx site
```

`install.sh` performs these steps:
1. Checks the ports (8020, 8090) and the prerequisites.
2. Creates the system user `transcoder`.
3. Copies the backend to `/opt/transcoder/backend` and installs its requirements in a venv.
4. Runs `python -m migrations upgrade` as `transcoder`.
5. Installs and starts `transcoder-backend` and the logrotate rule.
6. Builds the UI for `/transcoder/`, renders the nginx locations, runs `nginx -t` and reloads.
7. Prints the backend's and the site's health.

**Inside an existing site that already owns `/`** (instead of the :8090 site):

```bash
sudo deploy/install.sh --snippet-only
# then, inside that site's server { } block:
#     include /etc/nginx/snippets/transcoder.conf;
sudo nginx -t && sudo systemctl reload nginx
```

## 4. Upgrading

```bash
cd /srv/transcoder && sudo git pull && sudo deploy/install.sh
```

On an upgrade, `install.sh` keeps `.env`, the data directory and the database. It replaces the
code and the bundle, applies new migrations, and restarts the service. Running live channels
come back under the same job ids within seconds, and any VOD job that was mid-encode is marked
failed so it can be re-run (Clone).

To check the schema without changing anything:

```bash
cd /opt/transcoder/backend && sudo -u transcoder .venv/bin/python -m migrations status
```

## 5. Operating

| Area | How |
|---|---|
| Service | `sudo systemctl status\|restart transcoder-backend` · restart after editing `.env` |
| API log | `journalctl -u transcoder-backend -f` (JSON lines; shipped by the CloudWatch agent) |
| Channel logs | `/var/lib/transcoder/logs/<channel>.log` — also in the UI (Jobs → Logs). Previous runs: `.log.1–3`. Rotated daily / at 100 MB, kept `LOG_RETENTION_DAYS` |
| nginx logs | `/var/log/nginx/transcoder-access.log`, `transcoder-error.log` |
| Health | `curl -s http://127.0.0.1:8020/api/health \| python3 -m json.tool` — database, schema, ffmpeg, AV1 encoders, disk, running jobs |
| Metrics | `curl -s http://127.0.0.1:8090/transcoder/api/metrics` from the monitoring network (refused through the ALB) |
| Capacity | `MAX_VOD_JOBS` / `MAX_LIVE_CHANNELS` (429 beyond them); starts refused below `MIN_FREE_DISK_GB` free (507) |
| AV1 | The UI offers only the libraries this FFmpeg has (`/api/av1-encoders`). Ubuntu 24.04's ffmpeg has all three |
| Backups | RDS automated backups + PITR. LOCAL outputs under `/var/lib/transcoder/output` are not backed up — use the S3 destination for anything to keep |
| Secrets | `.env` only (640 `root:transcoder`). Rotate the DB password in Secrets Manager → `.env` → `systemctl restart` |

Alert on any of these:
- `/transcoder/health` not 200, or `status` = `degraded`;
- `transcoder_database_up` = 0;
- `transcoder_work_disk_free_bytes` < 20 % of the volume;
- `transcoder_jobs{status="FAILED"}` rising;
- an unhealthy ALB target;
- RDS CPU or connections high.

### Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `/transcoder/health` says `schema` degraded | Code is ahead of the database: `sudo -u transcoder .venv/bin/python -m migrations upgrade` (or re-run `install.sh`) |
| `database` degraded | `DB_*` in `.env`, the RDS security group (3306 from this instance), or RDS itself |
| An AV1 library missing in the UI | This FFmpeg lacks it (`ffmpeg -hide_banner -encoders \| grep av1`); use Ubuntu 24.04's ffmpeg or point `FFMPEG_PATH` at a build that has it |
| "resolves to a private or internal address" | The input is on a VPC host. Intended outside local; allow with `INPUT_ALLOW_PRIVATE_HOSTS=true` only if that host is trusted |
| "Local output must be inside …" | LOCAL paths are relative to `TRANSCODER_OUTPUT_ROOT` — give `news/channel-1`, not an absolute path elsewhere |
| 507 on start | Free space on `/var/lib/transcoder` (old LOCAL outputs, or grow the volume) |
| `/transcoder` 404 from the ALB | The listener rule needs both `/transcoder` and `/transcoder/*` |
| UI loads but every `/transcoder/api/*` is **502**; the rail says "API cannot be reached" | The backend is not running: `journalctl -u transcoder-backend -n 50`. `install.sh` now refuses to start a backend whose configuration cannot work, and prints its last log lines if it does not come up |
| `PermissionError … /opt/transcoder/backend/logs` (crash loop) | A writable path outside `/var/lib/transcoder`. Fixed: the defaults are under `/var/lib/transcoder`, `install.sh` adds the directory keys and refuses paths elsewhere. Re-run `sudo deploy/install.sh` |
| `install.sh` asks for DB settings on a `local` test box | `TRANSCODER_ENV=local` runs on sqlite without any DB settings; check with `sudo -u transcoder /opt/transcoder/backend/.venv/bin/python -m config check` (run in `/opt/transcoder/backend`) |

### Where output lives

| Destination | On this server |
|---|---|
| Server directory (LOCAL) | Kept under `TRANSCODER_OUTPUT_ROOT` until you delete it |
| Amazon S3 — VOD | Built in the job's work directory, uploaded once final, then deleted. A failed upload **fails the job** (with the reason) instead of losing the output |
| Amazon S3 — live | Each segment is uploaded as soon as FFmpeg finishes it and deleted at once; only the playlists stay while the channel runs; the staging directory is removed on stop (after the last segment is uploaded) |
| MediaPackage — live | Pushed straight to the ingest URL with HTTP PUT; nothing is written here. The ingest password is in FFmpeg's URL (digest auth) and masked in every log |
| RTMP re-stream | Pushed to the RTMP URL; nothing is written here |

Uploaded objects carry their Content-Type (`application/vnd.apple.mpegurl`, `video/mp2t`,
`video/iso.segment`, `video/mp4`, `text/vtt`); live playlists have `Cache-Control: max-age=1`.

### Login (Self Serve)

nginx asks the backend (`auth_request` → `GET /api/auth/verify`) before serving any page or API
call; the backend posts the browser's `cnamet` token to the portal's
`/selfserve/v1/auth/isAuthenticated` (as the cookie, `X-Access-Token` and `Menu: Login`) and
trusts a `"Status": "Pass"` answer until the token's own `exp`. No or an invalid cookie: pages
redirect to the portal home page, API calls get `401` with `login_url`. Portal unreachable: `503`,
nobody is let in. `TRANSCODER_ENV=local` skips the check; `AUTH_REQUIRED` overrides. Settings:
`SELFSERVE_*` in `.env.example`. The token is never logged.

## 6. Verifying an environment

| Check | Expected |
|---|---|
| `curl -s https://<host>/transcoder/healthz` | `ok` |
| `curl -s https://<host>/transcoder/health` | `"status": "ok"`, `"env": "<env>"`, `"degraded": []`, AV1 available lists the libraries |
| `curl -sI https://<host>/transcoder` | `301` → `/transcoder/` |
| `https://<host>/transcoder/` in a private window (no portal login) | `302` to `https://<host>/` (the Self Serve sign-in) |
| `curl -s https://<host>/transcoder/api/jobs` (no cookie) | `401` JSON with `login_url` |
| `https://<host>/transcoder/` after signing in to Self Serve | Opens Jobs; the rail shows a green dot (red with the problem when degraded) |
| `curl -s https://<host>/transcoder/api/metrics` | `403` (refused through the ALB) |
| Start a short VOD job, S3 destination | Completes; playlist and segments under `s3://<bucket>/<S3_PREFIX>/<path>/`; the playback URL plays through CloudFront |
| Start a live channel from an HLS VOD playlist with Loop input on | "In progress" with uptime and a Loop chip; keeps producing segments past the source's end |
| Edit that channel and save | Same job id in Jobs, no second row; the channel restarts with the new settings |
| `sudo systemctl restart transcoder-backend` while it runs | The channel is back as "In progress" under the same id; one FFmpeg for it (`pgrep -a ffmpeg`) |
| Try an input of `http://169.254.169.254/` | Refused: "this address is not allowed" |

## 6a. PRD go-live checklist

Infra and accounts:
- [ ] stg / prd host names confirmed (`TRANSCODER_PUBLIC_ORIGIN` only if they differ from `config.py`).
- [ ] ALB rule `/transcoder`, `/transcoder/*` → :8090; health check `/transcoder/healthz`, **60 s** interval.
- [ ] Instance egress: private ranges blocked except RDS and the S3 endpoint; **IMDSv2 required**
      (hop limit 1). FFmpeg follows HTTP redirects on its own, so this is the SSRF backstop.
- [ ] Outbound HTTPS to `tvplus-self-serve-<env>.samsungcloud.tv` (login check), or
      `SELFSERVE_BASE_URL` set to an internal portal URL.
- [ ] RDS: automated backups on; application user without DDL beyond the schema; password from
      Secrets Manager. The old DB password in git history is rotated.
- [ ] S3: bucket policy for the instance role; a lifecycle rule for output that should expire;
      CloudFront in front if playback is public.
- [ ] Instance sized for `MAX_VOD_JOBS` + `MAX_LIVE_CHANNELS` (live is not counted in `CPU_BUDGET`).

Configuration (`backend/.env`):
- [ ] `TRANSCODER_ENV=prd`, `DB_*`, `S3_BUCKET`, `S3_PREFIX=prd`, `CLOUDFRONT_DOMAIN`.
- [ ] `ALERT_WEBHOOK_URL` set (failed VOD jobs are posted there).
- [ ] Defaults kept unless there is a reason: `LOG_RETENTION_DAYS=14`, `RETAINED_PACKAGE_HOURS=72`,
      `JOB_LOG_MAX_MB=20`, `HEALTH_INTERVAL_S=3600`, `SELFSERVE_AUTH_MAX_CACHE_S=14400`.
- [ ] `python -m config check` prints no problem.

Verification on stg with real services (as section 6, plus):
- [ ] Sign in to Self Serve, open `/transcoder/`: Jobs opens; a private window is redirected to sign in.
- [ ] One VOD job to S3 plays through CloudFront; ESAM markers present; nothing left under
      `/var/lib/transcoder/work` or `retained`.
- [ ] One live channel to the real MediaPackage channel plays from the MediaPackage endpoint.
- [ ] `sudo systemctl restart transcoder-backend` with a channel and a VOD job running: the channel
      resumes; the VOD job shows *interrupted*.
- [ ] `npm audit` / `pip-audit` reviewed.

Rollback: `git checkout <previous tag>` in the checkout, `sudo deploy/install.sh` (keeps `.env`);
migrations are additive, so the previous build runs on the newer schema.

## 7. Removing

```bash
sudo systemctl disable --now transcoder-backend
sudo rm -f /etc/systemd/system/transcoder-backend.service /etc/nginx/conf.d/transcoder.conf \
  /etc/nginx/snippets/transcoder.conf /etc/logrotate.d/transcoder
sudo nginx -t && sudo systemctl reload nginx
sudo rm -rf /opt/transcoder        # keeps /var/lib/transcoder and the database
```
