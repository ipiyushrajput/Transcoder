# Live transcoding: preview, captions, ad markers, advanced settings

What was added to live channels in December 2026, how it works, and how it was tested.

## 1. Input preview

- The running FFmpeg writes a small JPEG of the **input** picture every 2 s (before deinterlace and scaling).
  It uses the same decode, so it opens no second connection to the input (safe for single-connection RTMP/SRT feeds).
- `GET /api/live/<id>/preview.jpg`: `Cache-Control: no-store`, header `X-Preview-Age` (seconds). 404 when the channel is not running.
- Job details show it for running channels. It is polled only while the dialog is open and the tab is visible,
  stops after 15 minutes (Resume button), and shows "No signal" when the frame is older than 10 s.
- About 15 KB on disk per channel, in the channel's work folder. It is never uploaded.

## 2. ABR HLS input

- The top rung of a master is used: largest resolution, then frame rate, then bandwidth.
- If that rung names a separate audio rendition (`EXT-X-MEDIA TYPE=AUDIO` with a URI), the audio playlist is read as a
  second input (DEFAULT=YES, then AUTOSELECT, then first). Before this, such inputs produced a silent channel.
  Live status shows the chosen rung and audio URL.

## 3. Output publishing (all destinations)

FFmpeg writes every HLS output into the channel's staging folder. A publisher thread sends each segment, then the
variant playlists, then the master:

| Destination  | Transport                                                        |
|--------------|------------------------------------------------------------------|
| S3           | Instance role, as before                                         |
| MediaPackage | HTTP PUT with digest auth (credentials are no longer on the FFmpeg command line) |
| Local folder | Atomic copy; segments removed once they leave the window         |

Segments are deleted locally once sent, so only a few seconds of output are ever on disk. Failed sends are retried,
and segments that left the window unsent are swept. This is what lets markers be written into playlists and segments.

## 4. Ad markers

**Markers in the input** (`ad_markers.input`):

- `passthrough`:
  - HLS inputs: the media playlist is followed (about once per target duration, from the origin) and its
    `EXT-X-CUE-OUT` / `CUE-OUT-CONT` / `CUE-IN`, `EXT-OATCLS-SCTE35`, `EXT-X-DATERANGE`, `EXT-X-SCTE35`,
    `EXT-X-SPLICEPOINT-SCTE35` and `EXT-X-ASSET` tags are read. The first 64 KB of each cue segment is fetched
    to read its PTS.
  - TS inputs (SRT, UDP, RTP, `.ts`): in-band SCTE-35 is read from the channel's own FFmpeg (`scte_35` stream to a FIFO).
  - **HLS input:** tags are written as the origin sent them (the `EXT-X-ASSET` text, `62.139999` stays `62.139999`).
    `ElapsedTime` is counted on our own segments, with 6 decimals.
  - **Segments end exactly at the break**, as in the origin: 1.835 s, then `CUE-OUT`, then 4.137 s, then the regular
    length. This needs H.264/HEVC in MPEG-TS, renditions at the source's frame rate and a source keyframe at the break.
    Otherwise the marker goes to the nearest segment, and the channel log says so.
  - **Stitched channels** (shows joined with `EXT-X-DISCONTINUITY`, each with its own clock) are followed across every
    join (`live_timeline.py`): the offsets FFmpeg applies are read from its log, so nothing drifts.
  - **TS feeds** (SRT, UDP, TS over HTTP) keep the input's clock (`-copyts`) for their in-band SCTE-35. They are expected
    to have one continuous clock.
  - Scheduled and manual breaks start on the next regular segment.
- `block` (default): input markers are removed. The picture is unchanged.
- Output style: **same as the input** (its tag family and SCTE-35 message; ElapsedTime recomputed for our segments)
  or **the selected styles**.
- Triggers: splice insert, provider ad, distributor ad (MediaPackage defaults), plus placement opportunities,
  break and unscheduled events.
- A break already running when the channel starts is opened from its `CUE-OUT-CONT`.

**Insertion** (`ad_markers.insertion`):

- A break every *interval* seconds, *duration* long, starting *first_offset* after the first segment.
  *count* sets how many; 0 means for as long as the channel runs.
- SCTE-35 message: splice_insert, or time_signal with a segmentation type. Event ids, program id, avail
  numbers and UPID are configurable.
- Operator breaks: `POST /api/live/<id>/cue` with `{"action": "out", "duration": 60}` or `{"action": "in"}`.
  Job details have **Insert ad break now** and **End break now**.

**Tag styles** (the MediaTailor set): `CUE-OUT/CONT/IN`, `EXT-OATCLS-SCTE35`, `EXT-X-DATERANGE` (adds program date
time), `EXT-X-SCTE35`, `EXT-X-SPLICEPOINT-SCTE35` (time_signal 0x34/0x35), `EXT-X-ASSET`.

**Placement:**

- A break goes on the output segment boundary nearest its time, identically in every rendition.
- A 0 s break writes `CUE-OUT:0` and `CUE-IN` together.
- Markers are decided once per segment and stay on it while it is in the window.

**MediaPackage:** it reads ad markers from in-band SCTE-35, not playlist tags. Every TS segment declares PID 0x1F4 in
its PMT, and each break's OUT and IN messages are written into the first segment of the break and the first segment
after it (splice time = segment PTS). Other destinations get the same once ad markers are in use.

## 5. Captions (CEA-608/708 in the video)

- `auto` (default): kept, and listed in the master when the input's first frames carry captions.
- `passthrough`: always listed.
- `off`: removed.
- libx264/libx265 keep them (`a53cc`). `ccrepack` re-times them per rendition when captions are present.
- The master gets `EXT-X-MEDIA:TYPE=CLOSED-CAPTIONS` with channel (CC1-CC4, SERVICE1-63), language and the name
  shown in players. AV1 renditions cannot carry them.

### Subtitle track (WebVTT)

**Viewers get** in the form: Closed captions (default), Subtitle track, Both or None.

- One WebVTT rendition (`live_sub.m3u8`), listed in the master as `TYPE=SUBTITLES`. Its `.vtt` segments match the
  video segments one to one: length, numbering, discontinuities, dates and ad tags.
- **Input's subtitle track:** for an HLS master that lists one. Picked by language, else the default track. Validate
  shows the tracks it found. The start is refused when there is none.
- **Converted from closed captions:** CEA-608 (CC1 to CC4). FFmpeg writes a 160x90 copy of the input picture, and its
  captions are read as text once per segment (about 0.1 s of CPU). CEA-708-only services are not converted.
  Roll-up captions: a line appears once the next one starts, so its first seconds can be missing.
- Subtitles never hold up the video. Text that is not there in time is left out of that segment, and the log says so.
- Setting: `subtitles: {mode: off | input | captions, language, name, channel, default}`.
- A looped HLS file with a subtitle track or passthrough restarts FFmpeg at each pass (a discontinuity) instead of
  looping inside it.

### Master playlist

Every variant has `FRAME-RATE` with 3 decimals (`29.970`), as in VOD. FFmpeg does not write it for live, the publisher does.

### Several inputs, switched on air

A channel with an HLS output (S3 or MediaPackage) can have up to 10 named inputs of any type. One is on air.

- **Form:** *Add another input* in the Input card. *Default* is the one the channel starts with.
- **Job details of a running channel, Inputs:** *Check* (connects once: picture, size, frame rate, sound), *Switch*, add,
  edit, remove, *Make default*. Every running HLS channel can add inputs, also one that was started with a single input.
- **How a switch works** (`live_switch.py`): a second FFmpeg starts on the new input while the old one stays on air. When
  it has a first segment in every rendition, the old one is stopped and the same playlists go on, with
  `EXT-X-DISCONTINUITY` at the join and numbering that continues. No restart, same URL.
- **Time:** one segment length plus the connection, usually 3 to 10 s with 2 s segments. Players add their own delay.
- **If the new input gives nothing** (45 s plus two segments at most), the old one stays on air and the reason is shown.
- **The output keeps its shape:** size, frame rate, codecs and audio format are those of the start. Another picture shape
  gets borders. An input without sound sends silence. A channel that started without sound stays without it.
- **Live inputs** leave out the new run's first segment (the old one was still showing those seconds), so viewers do not
  fall behind. **Files** start from their beginning, which adds one segment of delay.
- **Ad markers, captions and subtitles** come from the input on air. A running break ends with `CUE-IN` at the switch;
  scheduled breaks keep their distance. An input without a subtitle track has empty subtitles.
- **Overlays** stay on across the switch.
- **Switch to the next input if this one fails** (off by default): when the input on air ends, fails or sends nothing for
  30 s (or 5 segments), the next in the list takes over. Each is tried once. It does not switch back by itself.
- **Start** and **Edit** begin with the default input. A service restart goes on with the one that was on air.
- **CPU:** about double for the seconds of a switch. Inputs that are not on air cost nothing.
- Not possible: RTMP re-stream output, exact-frame or synchronised switching, fades.

| Call | Does |
|---|---|
| `inputs`, `default_input`, `auto_switch` in a start or update | `inputs: [{id, name, url, type, loop}]`. Without them, `input_url` works as before |
| `GET`, `PUT /api/live/<id>/inputs` | The list, the input on air, a switch in progress; change the list |
| `POST /api/live/<id>/inputs/switch` | `{"input": id}`, or `{"cancel": true}` |
| `POST /api/live/inputs/check` | `{url, type}`: what the input is, and a picture |

### Validate

Validate reads the input with a GET that stops after the first bytes. Some origins answer HEAD with 404 for playlists
that play fine. For a master, its top variant is checked too.

## 6. Advanced configuration (VOD and Live)

- One table (`backend/advanced_options.py`) drives the API (`GET /api/options/advanced`), validation and the
  command builders. Jobs send only what they change: `advanced: {...}`. With no changes the commands are identical to
  before (checked against the previous build).
- **Video:** rc-lookahead, B-frames, B-pyramid, AQ mode and strength, psy-RD, tune, scene-cut, open GOP, minimum keyint,
  weighted P.
- **Audio:** delay, gain (ignored under loudness normalisation), language tag. Live also has single-pass EBU R128.
- **Live HLS:** segment container (TS or fMP4), program date time, independent segments, first segment number.
- **Live input:** HLS live start index, HTTP reconnect, read timeout, native-speed read (`-re`), preview size.
- Both forms have an **Advanced configuration** card, closed by default, showing each default.

## Testing

| Suite                  | Result                                                                    |
|------------------------|---------------------------------------------------------------------------|
| Backend unit tests     | Pass, including real FFmpeg runs (publisher, in-band SCTE-35, captions)   |
| Frontend tests         | Pass                                                                      |
| End-to-end, new cases  | 13 / 13 pass                                                              |
| Live regression        | Pass (LV1-LV7, restart R2)                                                |
| UI check               | Form cards, preview and break controls render, no console errors          |

### End-to-end cases (QA stack: MySQL, moto S3, MediaPackage stub, gunicorn, nginx with login)

| Case | What                                                                                      | Result |
|------|-------------------------------------------------------------------------------------------|--------|
| LN1  | Preview: JPEG updates every 2 s, uncached, login required, not uploaded, 404 after stop     | PASS |
| LN2  | ABR master with a separate audio rendition: output has audio                              | PASS |
| LN3  | Scheduled breaks to S3: CUE-OUT/CONT/IN, OATCLS, DATERANGE, same in every rendition       | PASS |
| LN4  | Insert / end break now via the API; second break refused; bad duration refused           | PASS |
| LN5  | HLS input cue tags: CUE-OUT and CUE-IN land on output segments with the same PTS          | PASS |
| LN6  | Remove mode: no markers in the output                                                     | PASS |
| LN7  | MediaPackage: every segment declares SCTE-35; OUT/IN messages in-band; password not logged | PASS |
| LN8  | In-band SCTE-35 in a TS input becomes CUE-OUT / CUE-IN                                    | PASS |
| LN9  | Captions auto: found, kept in segments, listed in the master with its name               | PASS |
| LN10 | Advanced live settings reach FFmpeg and the output; stored on the job                     | PASS |
| LN11 | Bad ad marker / advanced / caption settings refused with clear messages                   | PASS |
| LN12 | Edit and restart keeps ad markers, captions and advanced settings                         | PASS |
| LN13 | VOD with advanced settings completes and uses them                                        | PASS |
| ST1  | Stitched live origin: tags as sent, cut at the break, all subtitle lines on their picture, overlays, FRAME-RATE | PASS |
| ST2  | Service restart resumes the subtitle track; Edit removes it                              | PASS |
| ST3  | Closed captions converted to a subtitle track, looped input, inserted breaks             | PASS |
| ST4  | MediaPackage ingest with a subtitle track (stub)                                         | PASS |
| IN0  | In a browser: three inputs in the form, check, switch, add on air, dead input, auto-switch when the source dies | PASS |
| IN1  | Switches between HLS, SRT and file with a player watching: no error, no stall, no dropped frame | PASS |
| IN2  | MediaPackage (stub): one playlist, one discontinuity, SCTE-35 in every segment, scheduled breaks go on | PASS |
| IN3  | Service restart goes on with the input on air; Start begins with the default             | PASS |
| Real | A public stitched channel for 6.5 minutes: input and output pictures compared at 5 points, 0 frames apart | PASS |
| hls.js | Output with cuts at breaks and subtitles: no errors, one continuous buffer, all lines   | PASS |

### Bugs found and fixed during this work

- Passthrough on a stitched channel kept the input's clock, so a jump at a join became hours of repeated frames.
  The output has its own clock now.

- The caption check read ffprobe output in a shape that hid the side-data names, so auto mode would never have found
  captions. Fixed and covered by a real FFmpeg test.
- FFmpeg 6.1 refuses a `name:` key in `-cc_stream_map`, which stopped a channel with a caption name from starting.
  The publisher now writes the name into the master instead.
- A small backward timestamp jump (a looping input) did not reset open breaks. Fixed.

## Notes

- Marker accuracy is the output segment: a cue between boundaries moves to the nearest one. MediaTailor replaces
  whole segments, so this matches how breaks are filled. Shorter segments give finer placement.
- With a looping file input, input markers are passed through on the first pass only.
- RTMP inputs carry no SCTE-35 PID (FLV), so passthrough applies to HLS and TS inputs.
- `CUE-OUT-CONT` keeps the input's Duration when it differs from CUE-OUT (as in the first sample manifest).
