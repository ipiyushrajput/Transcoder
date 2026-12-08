# VOD engine — how a job runs

The VOD mechanism matches **AI-Transcoder** (branch `claude/sdk-v23-features`) with one deliberate
difference: the encoders are **libx264 / libx265** (and AV1) instead of wz264 / wz265. Visionular-only
options are mapped or dropped:

| AI-Transcoder | Here |
|---|---|
| `-wz264-params` / `-wz265-params` | `-x264-params` / `-x265-params` |
| `pref=`, `-caeopts` | dropped (wz only) |
| `-scte35_cue_points` (custom FFmpeg) | `-force_key_frames` expression with the cue frames |
| `-hls_force_times` (custom FFmpeg) | the segment muxer's `-segment_times` |

Ladder templates are ours (`/api/templates`). Every value a template sets can be changed in the form.

## Stages

Each job shows its stage in Jobs. The same names (and progress weights) as AI-Transcoder:

| Stage | Progress | What happens |
|---|---|---|
| QUEUED | 0 | Waiting for one of `MAX_VOD_JOBS` workers (up to `MAX_QUEUED_VOD_JOBS` wait) |
| FETCHING_INPUT | 0–5 | `s3://` input/subtitle downloaded with the instance role; scratch reserved (source × `DISK_SPACE_FACTOR`) |
| PROBING | 5–8 | One ffprobe: size, SAR, rotation, frame rate, bit depth, colour, field order, audio. **Follow-source values are resolved here** and stored with the job |
| ANALYZING_AUDIO | 8–12 | Loudness pass 1 (only with loudness normalisation) |
| TRANSCODING | 12–60 | Clips encoded in parallel under the machine-wide CPU budget (`CPU_BUDGET`) |
| MERGING | 60–68 | Clips joined per rendition and per audio bitrate (stream copy) |
| PACKAGING_HLS | 68–80 | Exact segment cuts; SCTE-35 PID declared in every TS PMT |
| SUBTITLES | 80–84 | WebVTT segmented on the video segment timeline |
| MANIFEST | 84–86 | Master playlist with measured bandwidth and probed CODECS |
| THUMBNAILS | 88–89 | Optional, one JPEG every 10 s |
| AD_MARKERS | 86–88 | ESAM CUE-OUT / CUE-IN on the real segment boundaries |
| VALIDATING_OUTPUT | 89–90 | Package validator — a broken package fails the job before it is published |
| UPLOADING | 90–99 | S3 publish: media → variant playlists → master, every object verified |
| CLEANUP | 99–100 | Work directory removed; LOCAL output moved into place |

A failed job records the stage it failed in (`error_stage`). An S3 failure keeps the finished package on the
server (`TRANSCODER_RETAINED_DIR`) so **Retry upload** in Jobs publishes it without transcoding again.

## The FFmpeg commands (one clip, three renditions, H.264)

```
ffmpeg -y -hide_banner -nostdin -thread_queue_size 1024 -ss <(S-¼)/fps> -t <(N+½)/fps> -i <input>
 -filter_complex "[0:v]yadif=mode=0:parity=auto:deint=1,split=3[v0][v1][v2];
    [v0]scale=w=1920:h=1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30000/1001[vo0]; ..."
 -map [vo0] -an -dn -sn -c:v libx264
   -x264-params rc-lookahead=32:bframes=3:ref=4:nal-hrd=cbr:vbv-maxrate=3000:vbv-bufsize=6000:keyint=180:min-keyint=1:scenecut=0:open-gop=0:repeat-headers=1
   -b:v 3000000 -a53cc 0 -preset slower -pix_fmt yuv420p -color_range tv
   -force_key_frames "expr:eq(mod(n+70,180),0)+eq(n,345)" -avoid_negative_ts make_zero -frames:v N clip_000_1080p.mp4
 ...
ffmpeg ... -ss <S/fps> -t <N/fps> -i <input>
 -map 0:a:0 -vn [-af loudnorm=...:linear=true] -c:a aac [-ar R] [-ac C] -b:a 192000 clip_000_audio_192k.mp4
 -map 0:a:0 -vn ... -b:a 128000 clip_000_audio_128k.mp4
```

- **Frame-exact cuts** (AI-Transcoder `clip_cut_args`): video starts a quarter frame early and is capped at
  exactly N frames with `-frames:v`; audio is cut at exactly S/fps for N/fps. Timecodes follow the SDK v2.3 rules
  (`;` only at 29.97/59.94, colon timecodes at those rates read as drop-frame, non-existent DF labels refused).
- **Keyframes**: the GOP grid and the segment grid, both aligned to the source-absolute frame number
  (so a clip's segments line up with the source), plus one keyframe at every ESAM cue frame.
- **Deinterlace** `auto`: yadif only when the source's field order says interlaced (or cannot be read).
- **x265** uses the same parameters plus `-tag:v hvc1`; CBR adds `hrd=1:strict-cbr=1`; capped CRF uses
  `-crf` with `vbv-maxrate/bufsize`.
- **Packaging**: `-f segment -segment_times <exact cuts> -segment_format mpegts` per rendition with
  `-c copy`. Cuts = every clip join, the segment grid, and every ESAM cue (debounced at 5 frames). AV1
  renditions use fragmented MP4 through the HLS muxer.

## Follow source

Wherever a value can come from the input, the form's first choice is **Follow source**. The job keeps the word
`source` (Clone keeps following the source); the probe resolves it when the job starts, and **Details → As
encoded** shows what it became.

| Field | Follow source | Other choices |
|---|---|---|
| Resolution (per rendition) | the source's display size (SAR and rotation applied) | presets 2160p…240p, Custom W×H |
| Frame rate (per rendition) | the source rate, normalised to an exact rational (29.97 → 30000/1001) | Half of source, 23.976…60, Custom |
| GOP (per rendition) | the segment length | 1, 2, 4, 6 s, Custom |
| Video format (per rendition) | 8- or 10-bit and TV/full range as the source | 8/10-bit × TV/full |
| Colour tags | the source's primaries / transfer / matrix | BT.709, BT.601, BT.2020, untagged |
| Audio sample rate | the source rate | 44.1, 48 kHz |
| Audio channels | the source layout | mono, stereo downmix, 5.1 |
| Deinterlace | Auto (field order) | Always, Never |
| Aspect handling | — | fit + pad, fill + crop, stretch |
| Output aspect | as set per rendition | follow source, 16:9, 4:3, 21:9, custom W:H |

Live channels use the same fields (except clips, ESAM, loudness, thumbnails and the validator); the input is
probed when the channel starts.

## Ad markers (ESAM)

Rules from AI-Transcoder: signals are de-duplicated by NPT; a signal within 10 frames of a clip end snaps to
it; NPTs are remapped onto the output timeline in playback order; a marker within 0.5 s of a segment boundary
goes on that boundary; CUE-OUT goes before the segment that starts at the cue; a signal past the end goes
before `#EXT-X-ENDLIST` once. Every TS segment declares a SCTE-35 stream (PID 0x1F4, `CUEI`) in its PMT, as
MediaConvert does (the PID is configurable or can be turned off).

## Master playlist

`BANDWIDTH` = the highest per-segment bitrate × 1.1 and `AVERAGE-BANDWIDTH` = total bits / total duration,
both measured from the real segments; `CODECS` from an ffprobe of each rendition (H.264 profile/level, HEVC
`hvc1.<profile>.6.L<level>.B0`, AV1 bit depth); `mp4a.40.2` only when there is audio. The subtitle track's
NAME comes from its language code.

## Settings (`backend/.env`)

`MAX_VOD_JOBS`, `MAX_QUEUED_VOD_JOBS`, `CPU_BUDGET`, `DISK_SPACE_FACTOR`, `DISK_WAIT_SECONDS`,
`FFMPEG_STALL_SECONDS` (600), `FFMPEG_MAX_SECONDS` (0 = off), `FFPROBE_TIMEOUT_SECONDS`, `S3_UPLOAD_THREADS`,
`ALERT_WEBHOOK_URL`. See `.env.example`.

## API additions

- `POST /api/vod/start` accepts `Idempotency-Key` (same key + same body → the existing job; different body → 422),
  answers 202 when the job is queued, 429 with `Retry-After` when the queue is full.
- `POST /api/vod/<job_id>/cancel` — a queued or running job becomes CANCELLED.
- `POST /api/vod/<job_id>/retry-upload` — publish a kept package after a failed upload.
- `GET /api/vod/queue` — running and queued jobs.
- `GET /api/jobs/<id>/logs?type=job|ffmpeg|error` — per-job logs under `LOG_DIR/vod/<job_id>/`.
- Job JSON adds `stage`, `error_stage`, `progress_pct`, `options`, `resolved`, `upload_retryable` and, in
  details, `config` (the job as submitted).
