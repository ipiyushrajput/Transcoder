# Inhouse Transcoder — infrastructure request

What the Transcoder team needs provisioned for **dev, stg and prd**, and the values to send back.
It follows the same model as StreamLens (Rebuffer-Analyzer): one EC2 per environment behind the
shared ALB, the app under a path prefix, configuration only from a `backend/.env` on the host.

The Transcoder is a Python (Flask, served by gunicorn) backend plus a static React frontend
served by nginx, under **`/transcoder/`**. It runs FFmpeg to produce HLS (VOD and live) and
writes the output to S3, which players read through CloudFront.

> Status: the application side is ready — base path, `.env` configuration, gunicorn, systemd
> unit, nginx locations, health and metrics endpoints, and `deploy/install.sh` are in the
> repository and were tested end to end on Ubuntu 24.04 with MySQL 8 and nginx. How the team
> installs and verifies an environment once this is provisioned:
> [`PRODUCTION_DEPLOYMENT.md`](PRODUCTION_DEPLOYMENT.md).

---

## 0. Ports and paths

| Environment | Application URL |
|---|---|
| dev | `https://tvplus-self-serve-dev.samsungcloud.tv/transcoder/` |
| stg | `https://tvplus-self-serve-stg.samsungcloud.tv/transcoder/` *(domain to confirm)* |
| prd | `https://tvplus-self-serve.samsungcloud.tv/transcoder/` *(domain to confirm)* |

The Transcoder never claims `/`, so it shares the host and the ALB with other services. The
browser talks only to nginx on the instance. nginx serves the UI and forwards
`/transcoder/api/*` to the backend on the same machine, stripping the `/transcoder` prefix.

```
Browser ─HTTPS 443─▶ ALB ─HTTP 8090─▶ EC2: nginx ──127.0.0.1:8020──▶ backend (gunicorn)
                                                                        ├─TCP 3306 ─────────▶ RDS MySQL
                                                                        ├─HTTPS 443 ────────▶ S3 / MediaPackage
                                                                        └─HTTP(S) / RTMP 1935 / SRT (UDP) ─▶ input sources
Players ─HTTPS 443─▶ CloudFront ─▶ S3 (transcoded HLS output)
```

| Port | What | Reachable from |
|---|---|---|
| **8090** (TCP) | nginx: the UI and the API under `/transcoder/` | The ALB security group only |
| **8020** (TCP) | Backend (gunicorn), bound to `127.0.0.1` | The instance itself only — **not** in the security group |
| 22 / SSM | Administration | Administrators |

8090 and 8020 were chosen so they never clash with StreamLens (8080 / 8010) or Metanalyser
(8001), should a host ever be shared.

### Security group rules

| # | From | To | Port | Purpose |
|---|---|---|---|---|
| 1 | ALB security group | Transcoder instance | TCP **8090** | UI and API |
| 2 | Transcoder instance | RDS | TCP **3306** | Database |
| 3 | Transcoder instance | Internet | TCP **443**, **80** | HTTP(S)/HLS input sources, subtitle and ESAM URLs, S3, MediaPackage ingest |
| 4 | Transcoder instance | Internet | TCP **1935** | RTMP live inputs (pulled) and RTMP outputs |
| 5 | Transcoder instance | Internet | UDP — **range to agree** | SRT live inputs, only if SRT sources are used |
| 6 | Transcoder instance | VPC DNS resolver | 53 | Name resolution |
| 7 | Administrators | Transcoder instance | SSH 22 / SSM | Administration |

The instance pulls its inputs; nothing on the internet connects in to it.

### Paths users and the load balancer call

Every path except `/transcoder/healthz` requires a **Self Serve portal login**: the browser's
`cnamet` cookie (set by the portal on the same host) is checked with
`POST /selfserve/v1/auth/isAuthenticated`, and a visitor without a valid login is redirected to
the portal's home page. The check uses the visitor's own cookie, so no credential is needed.

| Path | Answered by | What it is |
|---|---|---|
| `/transcoder/` and every page under it (`/transcoder/vod`, `/transcoder/vod/new`, `/transcoder/live`, `/transcoder/live/new`) | nginx | The web UI (single-page app) |
| `/transcoder` | nginx | `301` → `/transcoder/` |
| `/transcoder/healthz` | nginx | **Load balancer health check** — `200 ok`, no backend or DB involved |
| `/transcoder/health` | backend `/api/health` | Health of the backend, database, FFmpeg and disk, as JSON |
| `/transcoder/api/*` | backend `/api/*` | Every API call, e.g. `/transcoder/api/jobs`, `/transcoder/api/vod/start`, `/transcoder/api/live/update` |
| `/transcoder/api/metrics` | backend `/api/metrics` | Prometheus metrics — deny outside the monitoring network |

The backend itself serves `/api/*` with no prefix; nginx removes `/transcoder`.

---

## 1. Compute — one EC2 per environment

Transcoding is CPU-bound (x264/x265/AV1 encodes run for the length of the job; live channels run
continuously), so the instance is sized for encoding, not for web traffic.

| Item | dev | stg / prd |
|---|---|---|
| Type | `c7i.2xlarge` (8 vCPU / 16 GB) | `c7i.4xlarge` (16 vCPU / 32 GB) or larger, depending on concurrent channels |
| OS | Ubuntu 24.04 LTS, x86-64 | same |
| Root disk | 50 GB gp3 | 50 GB gp3 |
| Data disk | **300 GB gp3** mounted at `/var/lib/transcoder` (encode work files, live segments before upload, per-channel logs) | **500 GB gp3**, 6000 IOPS / 250 MB/s |
| Metadata | **IMDSv2 required**, hop limit 1 (the backend also refuses jobs whose input URL points at the metadata service) | same |
| IAM | Instance profile from §5 | same |
| Time | Amazon Time Sync | same |
| Packages | Python 3.12, Node 22 (build only), nginx, FFmpeg, mysql-client — installed by `deploy/prereqs-ubuntu.sh`. Ubuntu 24.04's own `ffmpeg` (6.1) already includes libx264, libx265 and all three AV1 encoders (libsvtav1, libaom-av1, librav1e); no custom build | same |

A single instance per environment is intentional for now: running jobs and live channels are
owned by the backend process that started them. Multiple instances behind the ALB need a job
ownership layer that is planned as a later phase.

## 2. Load balancer (shared ALB)

| Item | Requirement |
|---|---|
| Listener | HTTPS 443, ACM certificate for the environment's host name, HTTP → HTTPS redirect |
| Target group | The Transcoder instance on port **8090** (HTTP) |
| Listener rule | Path patterns **`/transcoder`** and **`/transcoder/*`** → the Transcoder target group (both, so `/transcoder` without the slash reaches nginx and is redirected instead of hitting the default rule's 404) |
| Health check | `GET /transcoder/healthz` → `200`, interval **60 s**, healthy 2 / unhealthy 3 (answered by nginx alone; the backend runs its own full check hourly). **Not** `/transcoder/health` — that one queries the database on every probe |
| Idle timeout | Default **60 s** is enough (no WebSockets; every API call returns quickly — encodes run in the background) |
| Stickiness | Not needed (one instance) |
| Access | Behind the Self Serve portal login (checked by nginx on the instance). A WAF/IP allowlist is optional extra protection |
| Extra rule | Deny `/transcoder/api/metrics` from outside the monitoring network (nginx also refuses it for any request that came through the ALB; monitoring scrapes the instance on :8090 directly) |

## 3. Database — MySQL 8.0 (RDS), one per environment

| Item | Requirement |
|---|---|
| Engine | MySQL 8.0. dev: `db.t4g.medium` single-AZ. stg/prd: `db.r6g.large`, Multi-AZ |
| Storage | 50 GB gp3, autoscaling on |
| Parameter group | `max_allowed_packet = 67108864` (ESAM XML is stored per job), `time_zone = UTC`, `wait_timeout = 28800` |
| Backups | Automated, 7 days (dev) / 14 days with PITR (stg, prd) |
| Network | Private subnets; SG allows 3306 from the Transcoder instance only |
| Schema / user | Database **`transcoder`** (`utf8mb4_unicode_ci`), pre-created; user **`transcoder`** with `ALL PRIVILEGES ON transcoder.*`. The application no longer needs `root` or `CREATE DATABASE` |

## 4. Object storage — S3, one bucket (or prefix) per environment

| Item | Requirement |
|---|---|
| Bucket | e.g. `tvplus-transcoder-<env>-<account>`, in the instance's region |
| Public access | Block all public access |
| Encryption | SSE-S3 (tell us the key ARN if SSE-KMS is mandated) |
| Bucket policy | Read for the CloudFront distribution's Origin Access Control only |
| Lifecycle | 1. Prefix `live/` → expire after **7 days** (rolling live windows). 2. Abort incomplete multipart uploads after **7 days**. VOD output (`vod/`) is kept unless you tell us a retention |
| Gateway endpoint | S3 VPC gateway endpoint recommended (segment uploads are continuous) |
| Expected volume | VOD: roughly the sum of the ladder bitrates × duration per job. Live: segments are uploaded as produced; ~2–10 Mbps per channel ladder |

## 5. IAM role for the instance

Instance profile `transcoder-instance-role-<env>`. **No access keys anywhere** — the
application uses the instance role.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "Objects",
      "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject",
                 "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"],
      "Resource": "arn:aws:s3:::<bucket>/<prefix>*"
    },
    {
      "Sid": "List",
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::<bucket>",
      "Condition": { "StringLike": { "s3:prefix": ["<prefix>*"] } }
    }
  ]
}
```

Also attach `AmazonSSMManagedInstanceCore` and `CloudWatchAgentServerPolicy`. Add
`kms:GenerateDataKey` / `kms:Decrypt` if the bucket uses SSE-KMS. MediaPackage ingest uses its
own HTTP credentials (kept in `.env`), not IAM.

## 6. CloudFront (playback of the transcoded output)

| Item | Requirement |
|---|---|
| Origin | The S3 bucket, with Origin Access Control |
| Viewer protocol | Redirect HTTP → HTTPS |
| Viewer access | Public (players and TVs fetch HLS directly) unless you require signed URLs — tell us |
| CORS | Response headers policy allowing `GET, HEAD` from any origin (browser HLS players) |
| Cache | `.m3u8` under `live/`: TTL ≤ 2 s. Segments (`.ts`, `.m4s`, `.mp4`, `.vtt`) and VOD playlists: CachingOptimized |
| Optional | Custom domain per env with an ACM certificate in us-east-1 |

## 7. Monitoring and logs

| Item | Requirement |
|---|---|
| Logs | CloudWatch agent shipping journald unit **`transcoder-backend`**, `/var/log/nginx/transcoder-*.log`, and `/var/lib/transcoder/logs/*.log` (per-channel FFmpeg logs). 30-day retention |
| Metrics | Scrape `http://<instance>:8090/transcoder/api/metrics` every 30 s (or CloudWatch agent with Prometheus scraping) |
| Alarms | ALB unhealthy host; `/transcoder/health` not 200; data disk > 80 %; instance CPU > 90 % for 15 min; failed jobs rising; RDS CPU / connections / free storage |

## 8. Outbound network from the instance

| Destination | Purpose |
|---|---|
| Any HTTPS / HTTP host | VOD sources, HLS live sources, subtitle and ESAM files (any CDN) |
| Any host, TCP 1935 | RTMP inputs and outputs |
| Agreed UDP range | SRT inputs (only if used) |
| AWS Elemental MediaPackage ingest endpoints (HTTPS) | Live output to MediaPackage |
| S3 (gateway endpoint) | Output upload |
| `tvplus-self-serve-<env>.samsungcloud.tv`, HTTPS 443 | The Self Serve login check (`/selfserve/v1/auth/isAuthenticated`) |
| PyPI, npm registry, Ubuntu mirrors | Installation and upgrades only |

## 9. Values to send back to the Transcoder team (per environment)

| Value | Example |
|---|---|
| Application URL | `https://tvplus-self-serve-dev.samsungcloud.tv/transcoder/` |
| Confirmed stg / prd host names | `tvplus-self-serve-stg.samsungcloud.tv`, `tvplus-self-serve.samsungcloud.tv` |
| Instance name / ID | `transcoder-dev-a` |
| RDS endpoint, port, database, user | `transcoder-dev.xxxx.rds.amazonaws.com`, `3306`, `transcoder`, `transcoder` |
| RDS password | Through Secrets Manager / a secure channel — never email or chat |
| S3 bucket, region, prefix | `tvplus-transcoder-dev-1234`, `us-west-2`, `dev` |
| CloudFront domain | `https://d1abcd.cloudfront.net` (or the custom domain) |
| SRT UDP range | If SRT inputs are approved |
| KMS key ARN | Only if SSE-KMS is used |
| Monitoring target | So we can confirm scraping |

The Transcoder team then fills `backend/.env` on the instance (`TRANSCODER_ENV=dev|stg|prd`
plus the values above), runs `deploy/install.sh`, and verifies:

| Check | Expected |
|---|---|
| `curl https://<host>/transcoder/healthz` | `ok` |
| `curl https://<host>/transcoder/health` | `status: ok` — database, FFmpeg, AV1 encoders and disk all ok |
| `https://<host>/transcoder/vod` in a browser | The VOD jobs page |
| Start a short VOD job with S3 output | Playlist and segments under the bucket prefix, playable through CloudFront |
