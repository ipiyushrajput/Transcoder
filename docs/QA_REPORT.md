# Transcoder — PRD readiness review and QA report

Date: 2026-12-10 · Branch: `claude/transcoder-vod-live-platform-Osi7h`

> Live features added in December 2026 (preview, ABR audio, ad markers, MediaPackage SCTE-35, captions,
> advanced configuration) and their QA results: see [LIVE_FEATURES.md](LIVE_FEATURES.md).

## Summary

| | Result |
|---|---|
| Backend unit + integration tests | **219 passed** |
| Frontend tests (Vitest) | **38 passed** |
| End-to-end QA cases | **44 / 44 passed** after fixes |
| Code-review findings fixed | **33** (1 critical, 7 high, 15 medium, 10 low), each pinned by a regression test |
| Bugs found by QA and fixed | **4** |
| Open items needing a decision or infra | **12**, listed below |

**Verdict: ready for stg.** PRD go-live depends on these:
- the infra items (egress blocking and IMDSv2, ALB health-check interval, confirmed hosts);
- one run on stg against the **real** Self Serve portal, S3 + CloudFront and MediaPackage;
- your decisions on the product items below.

## How it was tested

I tested in a production-like stack in this container:
- nginx with the real Transcoder template and rate limits;
- gunicorn (1 worker × 16 threads);
- MySQL 8 with real Alembic migrations;
- moto as the S3 endpoint;
- a stub Self Serve portal, which counts every call;
- a stub MediaPackage ingest (HTTP PUT);
- real FFmpeg 6.1, with FFmpeg also acting as the RTMP/SRT encoders and the RTMP receiver;
- Playwright (Chromium) for the UI.

The environment was `TRANSCODER_ENV=dev` with the login on. Inputs were a 1080p25 clip, a 720p29.97 clip and an interlaced 10-bit 576i clip without audio.

## Your questions

### 1. What is stored on the server, and for how long?

| What | Where | Kept |
|---|---|---|
| VOD / live output | — | **Nothing.** In dev, stg and prd, output goes only to S3 (VOD) or S3 / MediaPackage (live). The server directory option exists only on a developer machine. |
| VOD work files during a job | `work/vod_*` | Deleted when the job ends; orphans are removed hourly |
| Live S3 staging | `work/live_*` | Each segment is deleted as soon as it is uploaded; the folder is removed on stop |
| Package kept after a failed S3 upload | `retained/<job>` | **72 h** (for Retry upload), then deleted |
| Live channel logs | `logs/<name>_<id>_live.log` | Rotated daily or at 100 MB; deleted after **14 days** |
| VOD job logs (job / error / ffmpeg) | `logs/vod/<job>/` | Progress logged every 30 s, `ffmpeg.log` capped at **20 MB**; deleted after **14 days** |
| Backend log | journald | Capped at **500 MB / 14 days** |

Clean-up runs **every hour**, not only at startup.

QA evidence:
- **R1:** nothing was left in work, output or retained after the S3 jobs.
- **P3:** during 2 VOD jobs plus 2 live channels, the data directory peaked at **18 MB** and was back to **1 MB** afterwards.
- **V12:** 30 jobs' logs came to about 200 KB.

### 2. Large data in the database

- Nothing large is stored any more:
  - ESAM XML is capped at 512 KB and stored once, not twice;
  - requests over 2 MB are refused (413);
  - the Jobs list returns summary rows only;
  - errors are capped at 8000 characters.
- **D1:** after 44 jobs the `jobs` table is **192 KB**. The largest stored values are 1–2 KB.

### 3. Load on the Self Serve ALB and the portal

| | Before | Now |
|---|---|---|
| API calls per Jobs page view | 5 | **3** (list, summary, health) |
| API calls per VOD page view | 3 | 3 (templates, AV1 encoders, health), all cheap |
| Health per page view | 2 subprocesses + DB queries | Served from memory (computed hourly) |
| Jobs list response, 15 rows | could be MBs (ESAM XML in every row) | **11 KB**, **1 KB gzipped** |
| Portal calls per signed-in user | once per token until `exp` (2027) | **at most 1 per 4 h** (**L5**: 50 requests → 1 call) |
| Junk or expired cookies | 1 portal call each | **0** (**L3**, **L4**) |
| Rate limit per client | none | API 10 r/s (burst 40), pages 20 r/s; keyed on the address the ALB appends, so it cannot be forged (**L10**, **L11**) |
| Logs dialog polling | every 10 s, indefinitely | every 30 s, paused in hidden tabs, stops after 15 min |
| Window-focus refetch | yes | no |

### 4. Health every hour

The full check (FFmpeg, ffprobe, AV1 encoders, database, schema, disk, directories) runs at startup and then **hourly** in the background. `/api/health` and the rail dot read the cached result. A failure a job actually hits turns the dot red at once.

The ALB keeps `/transcoder/healthz`, which nginx answers alone. I requested a **60 s** interval in INFRA_REQUEST; the ALB cannot go above 300 s.

## Code review findings (fixed)

Three independent reviews covered:
- auth, safety and the routes;
- the VOD pipeline;
- live, the frontend and deploy.

Every confirmed finding was fixed with a regression test (`tests/test_review_fixes.py`, `test_prd_readiness.py`, `src/lib/nav.test.ts`).

### Critical and high

| Finding | Fix |
|---|---|
| `s3_path="/"` would have made a job's stale-object cleanup **delete everything under the environment's S3 prefix** | Paths validated; a job's folder can never be the prefix; cleanup deletes only that package's own files |
| MediaPackage password readable in channel logs through the API | Logs masked; data directory private; UMask 0027 |
| `master_filename="../../x"` wrote files outside the output folder | Name restricted to letters, digits, `-` and `_` |
| SSRF: the input probe followed redirects to internal hosts before checking them | Every redirect hop is checked before it is contacted; 100.64/10 blocked; metadata names resolved |
| Rate limit could be bypassed with a forged `X-Forwarded-For`, and pages were unlimited | Keyed on the ALB-appended address; pages and health limited |
| Disk reservations leaked on every failed or cancelled job, so new jobs eventually stalled | Always released |
| A re-publish overwrote segments the live playlists still used | Segment names carry a per-run tag |
| Cancel during upload reported FAILED and kept the package | Now CANCELLED, nothing kept |

### Medium and low (selection)

- **Audio drift:** about 20 ms per clip join (≈200 ms after 8 clips). Now under 30 ms total.
- **Mixed frame rates:** renditions split at different points were published. The validator now refuses them.
- **Stuck jobs:** jobs stuck RUNNING when the work directory could not be created now end as FAILED.
- **Live edit:** a failed restart left a RUNNING row that could be neither stopped nor deleted. It is now FAILED, and Stop clears stale rows.
- **Edit and the channel cap:** Edit ignored the channel cap; two concurrent edits could orphan an FFmpeg; a monitor could act on a newer run. All three are fixed.
- **Live log files:**
  - logs opened without append grew huge after a logrotate truncate;
  - the logs API read whole files;
  - two channels with the same name shared one log.

  Logs are now opened in append mode, read from the end, and named by channel id.
- **Bad request values:** 500 errors from bad values (`inf`, lists instead of objects, `per_page=abc`), with exception text echoed back, are now 400s or clamped values with generic messages.
- **Concurrent submits:** the same Idempotency-Key at once gave a 500; the queue cap could be exceeded. Both are now atomic.
- **Probes:** concurrent slow probes could take every worker thread, including the one the login check needs. Now at most 4 at once.
- **Unsaved-changes prompt:** it appeared *after* a successful Start, so clicking Stay could create a duplicate job. Fixed.
- **Credentials in messages:** URLs with credentials or presigned query strings appeared in job errors and the webhook. Now masked.

## Bugs found by QA (fixed)

| Case | Problem | Fix |
|---|---|---|
| R2 | On a deploy or restart, the stopping process failed running jobs with FFmpeg errors **and started queued jobs**, which then failed too | Shutdown hook: running jobs are recorded as *interrupted*, queued jobs stay PENDING for the next process, and live channels stay RUNNING to be resumed |
| LV7 | Live resume after a restart crashed (`int(None)` on a restored rendition) | Missing values default |
| LV2 | An RTMP source reported 989/33 fps (29.9697), which was used as the output rate | Rates within 0.01 fps of a broadcast rate snap to it (30000/1001) |
| LV2 / LV5 | The probe of an RTMP/SRT push input used up a single-connection encoder | Push inputs are not probed when no rendition follows the source |

## End-to-end cases

| ID | Area | Case | Result |
|---|---|---|---|
| L1 | Login | Page without a cookie → 302 to the Self Serve home page | PASS |
| L2 | Login | API with an invalid token → 401 JSON naming the login page | PASS |
| L3 | Login | Expired token refused without a portal call | PASS |
| L4 | Login | Non-JWT cookie refused without a portal call | PASS |
| L5 | Login | 50 requests from a signed-in user → 1 portal call | PASS |
| L6 | Login | POST from another site refused (403) | PASS |
| L7 | Login | `/transcoder/healthz` open | PASS |
| L8 | Login | `/transcoder/health` needs a login | PASS |
| L9 | Login | Portal down → 503, nobody let in, no loop | PASS |
| L10 | Load | Forged `X-Forwarded-For` cannot dodge the rate limit | PASS |
| L11 | Load | Separate clients limited separately | PASS |
| V1 | VOD | Whole file, follow-source 720p + 360p + HEVC capped-CRF 240p → S3; SCTE-35 in the PMT | PASS |
| V2 | VOD | DF clips + **escaped** ESAM SCC/MCC (CUE-OUT/CUE-IN/ASSET) + VTT + loudnorm + thumbnails | PASS |
| V3 | VOD | Interlaced 10-bit, no audio → HEVC Main10 + AV1 fMP4; correct CODECS, no `mp4a` | PASS |
| V4 | VOD | MP4 output, two renditions | PASS |
| V5 | VOD | SRT subtitles converted; NAME from the language (French) | PASS |
| V6 | VOD | Cancel running: CANCELLED, FFmpeg gone, nothing on disk or in S3 | PASS |
| V7 | VOD | Queue 2 + 3 accepted, 6th refused 429; cancel a queued job | PASS |
| V8 | VOD | Upload failure keeps the package → Retry upload publishes it and deletes the copy | PASS |
| V9 | VOD | Same Idempotency-Key ×4 at once → one job; a different body → 422 | PASS |
| V10 | VOD | 10 kinds of invalid request → 4xx, never 500 | PASS |
| V11 | VOD | Re-publish replaces old segments; another job's sub-folder untouched | PASS |
| V12 | VOD | Job / FFmpeg / error logs readable; progress throttled | PASS |
| LV1 | Live | File + loop → S3; segments deleted locally; staging removed on stop | PASS |
| LV2 | Live | RTMP → MediaPackage (PUT with credentials), nothing written locally | PASS |
| LV3 | Security | MediaPackage password never in the API | PASS |
| LV4 | Live | Edit a running channel: same id, one FFmpeg, password kept | PASS |
| LV5 | Live | SRT → S3 | PASS |
| LV6 | Live | RTMP re-stream output | PASS |
| LV7 | Restart | Live channel resumes under the same id, one FFmpeg | PASS |
| R1 | Storage | Nothing left on the server after S3 jobs | PASS |
| R2 | Restart | Running VOD → interrupted; queued VOD runs after the restart | PASS |
| D1 | Database | Jobs list 11 KB / 1 KB gzipped; rows small | PASS |
| P1 | Load | API calls per page view (Jobs 3, VOD 3); each click is a page load | PASS |
| P2 | Load | 20 users open Jobs at once: median 239 ms, max 248 ms | PASS |
| P3 | Load | 2 VOD + 2 live on 4 cores: FFmpeg CPU peak 348 %, RSS 1.2 GB, disk back to baseline | PASS |
| U1 | UI | Opens on Jobs; rail Jobs, VOD, Live; health dot; no dash characters | PASS |
| U2 | UI | VOD form offers only Amazon S3 | PASS |
| U3 | UI | Start → Jobs with the new row highlighted, no prompt | PASS |
| U4 | UI | Clone → `/vod?clone=<id>` filled in | PASS |
| U5 | UI | Leaving an edited form asks first | PASS |
| U6 | UI | Details and Logs dialogs; Job / FFmpeg / Errors tabs | PASS |
| U7 | UI | Phone width: no horizontal scroll | PASS |
| U8 | UI | No console errors | PASS |

## Open items to decide together

| # | Severity | Item | Recommendation |
|---|---|---|---|
| 1 | High (infra) | FFmpeg follows HTTP redirects itself; it has no option to refuse them. A hostile input URL could still redirect FFmpeg to an internal address. | Infra: block private ranges in the instance's egress (security group / NACL), except RDS and the S3 endpoint, and **require IMDSv2** (hop limit 1). Added to the PRD checklist. |
| 2 | Medium (decision) | Any signed-in Self Serve user can see, stop or delete every job and read every log. RTMP output URLs (stream keys) are visible to all of them. | Decide whether jobs should belong to their creator (we now know `knoxId`) or whether roles are needed. |
| 3 | Medium (decision) | Subtitles: back-to-back cues are merged into one with both lines (AI-Transcoder / MediaConvert behaviour), so a viewer can see the next line early. | Keep parity, or merge only identical text. |
| 4 | Medium | Live channels are not counted in the CPU budget (VOD is), so VOD and live together can oversubscribe the CPU (**P3**: 348 % of 400 %). | Size the PRD instance for `MAX_LIVE_CHANNELS` + `MAX_VOD_JOBS`, or count live in the budget. |
| 5 | Medium | A deploy or restart interrupts running VOD jobs (now clearly *interrupted*; queued jobs survive). Live channels resume. | Deploy outside busy hours; re-run interrupted jobs with Clone. |
| 6 | Medium | With a follow-source ladder, a single-connection SRT encoder is used once by the probe. | Use fixed values for such sources, or accept a retry. |
| 7 | Low | The login check goes out through the Self Serve ALB (hairpin), at most once per user per 4 h. | Point `SELFSERVE_BASE_URL` at an internal portal URL if one exists. |
| 8 | Low | The HEVC Main10 codec string is `hvc1.2.6…`; some packagers use `hvc1.2.4…`. | Check on the target players. |
| 9 | Low | `install.sh` restarts the backend before building the frontend, leaving a short window with the old UI if `npm ci` fails. | Reorder (small change). |
| 10 | Low | VOD Details still shows playlist type, window and HLS flags, which are fixed for VOD. | Hide them for VOD. |
| 11 | Low | The nginx `real_ip` settings apply to the whole nginx on the host. | Fine on a dedicated EC2 per environment (the plan); review if sharing a host. |
| 12 | — | **Not testable here:** the real Self Serve portal, real S3 with the instance role, CloudFront, real MediaPackage (digest auth), systemd on EC2. | Run the verification checklist in `PRODUCTION_DEPLOYMENT.md` on dev, then stg. |
