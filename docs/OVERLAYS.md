# Overlays in VOD and Live

Overlays are burned into every rendition while transcoding. Types and coordinates come from the Instream-Overlay tool.

| Resize the video (one at a time) | On top of the video (can be combined) |
|---|---|
| L-band, Right L, Top band, Bottom band, PIP, Double box | Logo, Lower third, Ticker, Clock / countdown, QR code |

"PIP" means the main video shrinks into a window over your art.

## Using them

**Overlays** card under Input (closed by default): choose a type, add an image or text, set the times or tick
**All time**, check the preview, **Apply**. Then add the next one. Up to 20 per job.

- **Images:** built-in, upload, or a URL. PNG, JPEG or WebP, up to 10 MB, still pictures only.
  - L-band, Right L and the bands need a 16:9 PNG of at least 1280x720 with a transparent area where the video shows.
  - PIP and Double box need a 16:9 image of at least 1280x720.
  - A URL is read once, when it is added. Changing the file at that URL later does not change the overlay.
- **VOD times** are on the output (after clips are joined) and cannot go past its end.
- **Live times** are clock times: when the frame leaves the transcoder. Viewers see it later by their player's delay.
- **Text** is Latin letters only (the bundled Poppins font).
- Overlays are part of the picture: they cannot be removed from the output afterwards.
- An RTMP re-stream copies the video, so it cannot have overlays.

**While a channel runs**, job details list its overlays. They can be added, changed or removed without a restart if
the channel started with an overlay or with **Allow overlays while running** ticked.

- A new overlay needs at least 15 seconds of notice.
- Leave 15 seconds between two overlays that resize the video, two tickers or two clocks.
- At most 4 logos, QR codes and lower thirds at a time.
- The preview has an **Output** view that shows what viewers get.

## How it works

- `overlays.py` holds the types and rules, `overlay_art.py` draws every still part with Pillow, `overlay_graph.py`
  builds the FFmpeg graph used by VOD, Live and the preview.
- The original frame stays the base and each layer is parked outside the picture until its window. Frames outside the
  window are unchanged; captions, 10-bit and the frame count are kept.
- Live channels with overlays start with idle slots. `live_overlays.py` puts the art in a slot ahead of time and sends
  timed expressions to the running FFmpeg over stdin. One command reaches every rendition, so all change on the same frame.
- Clock times become stream times through FFmpeg's progress reports, also when the input's clock is kept (ad-marker
  passthrough). After a loop relaunch, an Edit or a service restart, everything is sent again.
- FFmpeg 6.1's `enable` option is not used: it is evaluated on a frame read ahead, which showed as single wrong frames.

## Server

- Images are kept at `s3://<S3_BUCKET>/<S3_PREFIX>/_overlay-assets/`. The instance role needs `s3:PutObject` and
  `s3:GetObject` there. A local cache is pruned after 7 unused days. Jobs cannot write to that path.
- Images in S3 are not deleted automatically, because Clone and restarts need them.
- nginx allows 11 MB on `/api/overlays/assets` and on the internal login check. **Re-render the locations file on deploy**
  (`deploy/install.sh` does this).
- New Python packages: Pillow, segno.
- **CPU:** the idle slots add about 0.3 of a core per channel for five renditions (measured with 1080p to 240p). VOD pays
  only for the clips an overlay is in.

## API

| Call | Does |
|---|---|
| `GET /api/overlays/types` | Types, defaults, limits |
| `POST /api/overlays/assets` | Add an image: form `type` + `file`, or JSON `type` + `url` |
| `GET /api/overlays/assets/<id>` | The stored image |
| `POST /api/overlays/preview` | JPEG of the finished look |
| `GET`, `PUT /api/live/<id>/overlays` | A running channel's list |
| `overlays: [...]` in a VOD or Live start | `{id, type, asset_id, all_time, start, end, options}`; VOD seconds, Live ISO times |

## Tests

30 backend tests, most of them on real FFmpeg output: every type is checked frame by frame just before, during and after
its window. End to end on the QA stack (nginx with login, MySQL, S3):

| Case | What | Result |
|---|---|---|
| OV1 | Upload (6 MB) and URL images, checks, S3, login, preview | PASS |
| OV2 | Overlapping layouts, unsupported text, missing image and late times are refused clearly | PASS |
| OV3 | VOD, four overlays, L-band across a clip join, on time in every rendition | PASS |
| OV4 | Live: set before start, added and removed on air; same FFmpeg process, no discontinuity, ad markers kept | PASS |
| OV5 | Service restart in the middle: the channel and its overlays come back | PASS |
| OV6 | With ad-marker passthrough and captions: markers unmoved, overlay on time | PASS |
| UI | VOD, Live and job details in a browser, light and dark | PASS |
