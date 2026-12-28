import os
import time
import uuid
import shutil
import logging
import tempfile
import subprocess
import threading
from datetime import datetime
from typing import List, Optional
from concurrent.futures import ThreadPoolExecutor

from s3_uploader import build_s3_client, effective_s3_location, s3_playback_url
from live_publisher import LivePublisher, S3Sink, MediaPackageSink, LocalSink
import live_cues
import live_inputs
import scte35
from config import get_settings
from av1_utils import is_av1, variants_use_av1, av1_video_args
from hls_input import resolve_live_input, should_loop, looks_like_hls
import live_input_cues
from live_input_cues import ManifestCueWatcher, InbandCueReader
from live_timeline import FfmpegLog, InputTimeline
import media

_live_channels = {}
_live_locks = {}
# One supervisor thread per running channel, so the pool must fit the cap.
_executor = ThreadPoolExecutor(max_workers=max(1, get_settings().max_live_channels) + 2)
_channel_log_paths = {}  # channel_id -> log_path (survives cleanup for log retrieval)

# Loop supervision: a run shorter than this is treated as a failed start rather
# than a source that genuinely played to its end, so a broken input cannot spin
# in a hot restart loop.
_MIN_HEALTHY_RUN_SECONDS = 5.0
_MAX_CONSECUTIVE_FAST_RESTARTS = 5
_RESTART_BACKOFF_SECONDS = 2.0

PREVIEW_FILE = "preview.jpg"
OUTPUT_PREVIEW_FILE = "preview_output.jpg"

_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
_LOGS_DIR = str(get_settings().log_dir)
# Created lazily (at job start): an unwritable directory must not stop the API from
# importing; /api/health reports it instead.


def _sanitize_filename(name: str) -> str:
    import re
    safe = re.sub(r'[^\w\-]', '_', name.strip())
    return safe[:80] or "channel"


def staged_hls_flags(flags: str) -> str:
    """HLS flags for output that is uploaded and then removed from this server.

    temp_file: FFmpeg writes each segment and playlist to name.tmp and renames it when
    complete, so the uploader never sees a half-written file. delete_segments is dropped:
    the uploader deletes each segment itself once S3 has it."""
    parts = [f for f in (flags or "").split("+") if f and f != "delete_segments"]
    if "temp_file" not in parts:
        parts.append("temp_file")
    return "+".join(parts)


def mediapackage_target(url: str, user: str = "", password: str = "") -> dict:
    """Split a MediaPackage HLS ingest URL (…/in/v2/<id>/<id>/channel) into the directory
    FFmpeg PUTs into and the file stem, with the ingest credentials in the URL (MediaPackage
    authenticates ingest with HTTP digest, which FFmpeg answers from the URL's userinfo)."""
    from urllib.parse import quote, urlsplit, urlunsplit
    parts = urlsplit((url or "").strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("MediaPackage ingest URL must be an http(s) URL")
    path = parts.path.rstrip("/")
    directory, _, last = path.rpartition("/")
    stem = last[:-5] if last.endswith(".m3u8") else last
    if not stem:
        raise ValueError("MediaPackage ingest URL has no channel name (…/channel)")
    netloc = parts.hostname + (f":{parts.port}" if parts.port else "")
    if user:
        netloc = f"{quote(user, safe='')}:{quote(password or '', safe='')}@{netloc}"
    return {"base": urlunsplit((parts.scheme, netloc, directory, "", "")), "stem": stem}


def redact(text: str) -> str:
    """Hide credentials in URLs (scheme://user:secret@host) before anything is logged."""
    import re
    return re.sub(r"(://[^/\s:@]+):[^/\s@]*@", r"\1:***@", text)


def _av1_segment_ext(variants: list) -> str:
    """Media-segment extension for a live fMP4 output. The live HLS muxer emits
    one segment pattern for all variants, so we use the extension of the first
    AV1 variant that sets one (defaults to 'm4s')."""
    for v in variants or []:
        if is_av1(v.get("video_codec", "")):
            ext = str(v.get("av1_segment_ext", "m4s")).lstrip(".").lower()
            return "mp4" if ext == "mp4" else "m4s"
    return "m4s"


def build_live_hls_command(
    input_url: str,
    output_dir: str,
    variants: list,
    segment_size: int,
    master_filename: str,
    preset: str = "ultrafast",
    hls_list_size: int = 6,
    hls_flags: str = "delete_segments+append_list",
    ffmpeg_path: str = "ffmpeg",
    input_type: str = "HLS",
    loop_input: bool = False,
    remote: Optional[dict] = None,
    resolved: Optional[dict] = None,
    audio_url: Optional[str] = None,
    preview_path: Optional[str] = None,
    preview_height: int = 270,
    preview_interval: float = 2.0,
    copy_ts: bool = False,
    scte35_out: Optional[str] = None,
    captions: Optional[dict] = None,
    advanced: Optional[dict] = None,
    overlay_slots=None,
    output_preview_path: Optional[str] = None,
    pieces: bool = False,
    log_info: bool = False,
    caption_dir: Optional[str] = None,
    silent_audio: bool = False,
) -> List[str]:
    """Build FFmpeg command for live HLS output.

    `resolved` (from resolve_live_params) carries the rungs with every "follow source"
    value filled in from a probe of the input — resolution, frame rate (fps filter), GOP,
    video format, colour tags — plus deinterlace, aspect handling, audio sample rate and
    channels, and whether the input has audio at all. Without it the raw variants are used
    as before.

    `remote` = {"base": <URL directory, credentials included>, "stem": <name>} makes FFmpeg
    push the whole output with HTTP PUT (MediaPackage ingest) instead of writing files on
    this server: playlists <stem>.m3u8 / <stem>_<rung>.m3u8 and segments next to them.

    `loop_input` restarts a finite source from the beginning when it ends
    (-stream_loop -1), so the live output keeps running indefinitely. Callers
    decide whether looping applies (see hls_input.should_loop); this builder
    just emits the flag.

    `audio_url` is a second input for the sound: an ABR master whose top variant names a
    separate audio rendition (EXT-X-MEDIA TYPE=AUDIO) carries no audio in the video playlist.

    `preview_path` adds a thumbnail of the input picture (before deinterlace and scaling),
    rewritten every `preview_interval` seconds from the same decode: no second connection
    to the input, a few kilobytes on disk.

    `copy_ts` keeps the input's timestamps on the output (-copyts, no mux delay), so ad
    markers read from the input land on the output segment with the same PTS.
    `scte35_out` writes the input's SCTE-35 data stream, raw, to that path (a FIFO read by
    live_input_cues.InbandCueReader).

    `captions` (live_captions.plan): keep or drop embedded 608/708 captions, and list them
    in the master playlist.

    `pieces`: a keyframe wherever the source has one, and one small file per keyframe
    (live_pieces.PieceJoiner makes the segments). `log_info`: the log live_timeline reads.
    `silent_audio`: the input has no sound and the output must have it.
    `caption_dir`: a tiny copy of the input picture with its captions (live_subtitles).

    `advanced` (advanced_options.resolve(..., "live")): encoder, audio, packaging and input
    settings; their defaults give the command this builder always produced.
    """
    # Overlay slots (live_overlays.LiveOverlays) sit between the scaled rung and its encoder;
    # `output_preview_path` is a thumbnail of what comes out of them.
    import advanced_options as ao
    adv = advanced if advanced is not None else ao.resolve({}, "live")
    num = len(variants)
    has_audio = True if resolved is None else bool(resolved.get("has_audio"))
    if audio_url:
        has_audio = True
    audio_in = "1:a" if audio_url or silent_audio else "0:a"
    outs = num + (1 if preview_path else 0)
    split_labels = "".join(f"[v{i}]" for i in range(num)) + ("[vprev]" if preview_path else "")

    if resolved is not None:
        deint = f"{media.YADIF}," if resolved.get("deinterlace") else ""
        if preview_path or caption_dir:
            # Both show the input as it arrives, so they branch off before deinterlace.
            side = (["[vprev]"] if preview_path else []) + (["[vcc]"] if caption_dir else [])
            filter_parts = [f"[0:v]split={1 + len(side)}[vin]{''.join(side)}", f"[vin]{deint}split={num}"
                            + "".join(f"[v{i}]" for i in range(num))]
        else:
            filter_parts = [f"[0:v]{deint}split={num}{split_labels}"]
        repack = ",ccrepack" if (captions or {}).get("keep") and (captions or {}).get("repack", True) else ""
        for i, v in enumerate(variants):
            filter_parts.append(
                f"[v{i}]{media.filter_for_rung(v, resolved.get('aspect_mode', 'pad'))}{repack}"
                + (f"[vr{i}]" if overlay_slots else f"[v{i}out]"))
        if overlay_slots:
            shown = None
            if output_preview_path:
                # The smallest rendition the thumbnail does not have to enlarge.
                big = [i for i, v in enumerate(variants) if v["height"] >= preview_height]
                shown = min(big or range(num), key=lambda i: variants[i]["height"] if big else -variants[i]["height"])
            filter_parts += overlay_slots.chains(variants, 2 if audio_url or silent_audio else 1, shown)
            if shown is not None:
                filter_parts.append(preview_filter("[vfinal]", "[vfinalout]", preview_height, preview_interval))
    else:
        filter_parts = [f"[0:v]split={outs}{split_labels}"]
        for i, v in enumerate(variants):
            w, h = v["width"], v["height"]
            filter_parts.append(
                f"[v{i}]scale=w={w}:h={h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2[v{i}out]"
            )
    if preview_path:
        filter_parts.append(preview_filter("[vprev]", "[vprevout]", preview_height, preview_interval))
    if caption_dir:
        filter_parts.append("[vcc]scale=160:90:flags=fast_bilinear,format=yuv420p[vccout]")
    if has_audio:
        afilters = ao.audio_filters(adv, loudnorm=bool(adv.get("live_loudnorm")))
        if adv.get("live_loudnorm"):
            afilters.append(f"loudnorm=I={float(adv.get('live_loudnorm_i') or -23):g}:LRA=7:TP=-2")
        achain = ",".join(afilters + [f"asplit={num}"])
        filter_parts.append(
            f"[{audio_in}]{achain}{''.join(f'[a{i}out]' for i in range(num))}"
        )
    filter_complex = "; ".join(filter_parts)

    cmd = [ffmpeg_path, "-y", "-hide_banner", "-loglevel", "info" if log_info else "warning"]
    if log_info:
        cmd.append("-nostats")
    if copy_ts:
        cmd.append("-copyts")

    # Read the input at its native frame rate. This is essential for a LIVE
    # output: without -re, a file or VOD playlist is transcoded as fast as the
    # CPU allows, so a 3s clip can emit hours of "live" segments in seconds
    # (and looping makes it unbounded). Live transports pace themselves, but
    # -re is harmless there and keeps one consistent path.
    if adv.get("realtime_read", True):
        cmd.extend(["-re"])
    cmd.extend(_input_options(adv, input_url, input_type))

    # For RTMP/SRT, avoid reconnect issues
    if input_type == "SRT":
        cmd.extend(["-fflags", "+genpts"])

    if loop_input:
        # -stream_loop must precede -i. +genpts keeps timestamps monotonic
        # across the wrap point so the HLS muxer does not see time going
        # backwards when the source restarts.
        if input_type != "SRT":
            cmd.extend(["-fflags", "+genpts"])
        cmd.extend(["-stream_loop", "-1"])

    cmd.extend(["-i", input_url])
    if audio_url:
        if adv.get("realtime_read", True):
            cmd.extend(["-re"])
        cmd.extend(_input_options(adv, audio_url, "HLS"))
        if loop_input:
            cmd.extend(["-stream_loop", "-1"])
        cmd.extend(["-i", audio_url])
    elif silent_audio:
        rate = ((resolved or {}).get("audio") or {}).get("sample_rate") or 48000
        cmd.extend(["-f", "lavfi", "-i", f"anullsrc=r={rate}:cl=stereo"])
    if overlay_slots:
        cmd.extend(overlay_slots.inputs())
    cmd.extend(["-filter_complex", filter_complex])

    audio_opts = (resolved or {}).get("audio") or {}
    for i, v in enumerate(variants):
        codec = v.get("video_codec", "libx264")
        bitrate = int(v.get("video_bitrate") or 2000000)
        framerate = v.get("framerate") or "25"
        gop = int(v["gop_frames"]) if resolved is not None else int(v.get("gop") or 60)
        # Rows restored after a restart carry None for values never set: use the defaults.
        ref = int(v.get("reference_frames") or 2)
        profile = v.get("profile") or "main"
        level = v.get("level") or "4.1"
        audio_codec = v.get("audio_codec") or "aac"
        audio_bitrate = v.get("audio_bitrate") or 128000
        sample_rate = v.get("sample_rate") or 48000
        maxrate = int(v.get("maxrate") or 0) or bitrate
        bufsize = int(v.get("bufsize") or 0) or 2 * maxrate
        crf_mode = resolved is not None and (v.get("rate_control") or "cbr").lower() == "crf"

        cmd.extend(["-map", f"[v{i}out]"])
        if has_audio:
            cmd.extend(["-map", f"[a{i}out]"])

        if is_av1(codec):
            # AV1: library-specific encoder args (low-latency tuning for live);
            # no -profile/-level (encoder derives level). -preset here is the
            # numeric AV1 speed knob, set inside av1_video_args.
            cmd.extend(av1_video_args(codec, i, bitrate, gop,
                                      v.get("av1_preset"), low_latency=True))
        else:
            cmd.extend([f"-c:v:{i}", codec])
            rc = (f"vbv-maxrate={maxrate // 1000}:vbv-bufsize={bufsize // 1000}" if crf_mode else
                  f"nal-hrd=cbr:bitrate={bitrate // 1000}:vbv-maxrate={maxrate // 1000}:"
                  f"vbv-bufsize={bufsize // 1000}")
            if codec == "libx264":
                parts = ao.x26x_params(adv, codec) + [f"ref={ref}", rc]
                if resolved is not None:
                    parts += ao.gop_params(adv, gop) + ["repeat-headers=1"]
                cmd.extend([f"-x264-params:v:{i}", ":".join(parts)])
                cmd.extend(ao.tune_args(adv, i))
                if str(profile or "auto").lower() != "auto":
                    prof = profile
                    if resolved is not None and "10" in v.get("pix_fmt", "") and \
                            str(profile).lower() in ("main", "high", "baseline"):
                        prof = "high10"
                    cmd.extend([f"-profile:v:{i}", prof])
                if str(level or "auto").lower() not in ("auto", ""):
                    cmd.extend([f"-level:v:{i}", str(level)])
            elif codec == "libx265":
                rc265 = rc.replace("nal-hrd=cbr:", "").replace(f"bitrate={bitrate // 1000}:", "")
                parts = ao.x26x_params(adv, codec) + [f"ref={ref}", rc265]
                if resolved is not None:
                    parts += ao.gop_params(adv, gop) + ["repeat-headers=1"]
                cmd.extend([f"-x265-params:v:{i}", ":".join(parts), f"-tag:v:{i}", "hvc1"])
                cmd.extend(ao.tune_args(adv, i))
            if crf_mode:
                cmd.extend([f"-crf:v:{i}", str(v.get("crf"))])
            else:
                cmd.extend([f"-b:v:{i}", str(bitrate)])
            cmd.extend([
                f"-g:v:{i}", str(gop),
                f"-preset:v:{i}", str(v.get("preset") or preset),
            ])
            if pieces:
                cmd.extend([f"-force_key_frames:v:{i}", "source", f"-forced-idr:v:{i}", "1"])
            if captions is not None and codec in ("libx264", "libx265"):
                cmd.extend([f"-a53cc:v:{i}", "1" if captions.get("keep") else "0"])

        if resolved is not None:
            # Frame rate comes from the fps filter in the graph.
            cmd.extend([f"-pix_fmt:v:{i}", v["pix_fmt"], f"-color_range:v:{i}", v["color_range"]])
            if v.get("color_tags"):
                prim, trc, spc = v["color_tags"]
                for opt, val in (("color_primaries", prim), ("color_trc", trc), ("colorspace", spc)):
                    if val:
                        cmd.extend([f"-{opt}:v:{i}", val])
        else:
            cmd.extend([f"-r:v:{i}", str(framerate), f"-pix_fmt:v:{i}", "yuv420p"])
        if has_audio:
            cmd.extend([f"-c:a:{i}", audio_codec, f"-b:a:{i}", str(audio_bitrate)])
            sr = audio_opts.get("sample_rate") if resolved is not None else sample_rate
            if sr:
                cmd.extend([f"-ar:a:{i}", str(sr)])
            if audio_opts.get("channels"):
                cmd.extend([f"-ac:a:{i}", str(audio_opts["channels"])])
            if adv.get("audio_language"):
                cmd.extend([f"-metadata:s:a:{i}", f"language={adv['audio_language']}"])

    signal_cc = bool((captions or {}).get("signal"))
    stream_map = " ".join(
        (f"v:{i},a:{i}" if has_audio else f"v:{i}")
        + (",ccgroup:cc" if signal_cc else "")
        + f",name:{v.get('name') or str(v.get('height', i)) + 'p'}"
        for i, v in enumerate(variants)
    )
    cmd.extend(["-var_stream_map", stream_map])
    if silent_audio:
        cmd.append("-shortest")            # the silence has no end of its own
    if signal_cc:
        import live_captions
        cmd.extend(["-cc_stream_map", live_captions.cc_stream_map(captions)])

    use_av1 = variants_use_av1(variants)

    if remote:
        # MediaPackage (or any HLS ingest that accepts PUT): nothing is written locally.
        base, stem = remote["base"].rstrip("/"), remote["stem"]
        cmd.extend([
            "-f", "hls",
            "-method", "PUT",
            # Keep the channel up through a transient ingest error rather than exiting.
            "-ignore_io_errors", "1",
            "-start_number", "1",
            "-hls_time", str(segment_size),
            "-hls_list_size", str(hls_list_size),
            "-master_pl_name", f"{stem}.m3u8",
            "-hls_flags", hls_flags,
        ])
        if use_av1:
            seg_ext = _av1_segment_ext(variants)
            cmd.extend([
                "-hls_segment_type", "fmp4",
                "-hls_fmp4_init_filename", f"{stem}_init_%v.mp4",
                "-hls_segment_filename", f"{base}/{stem}_%v_%05d.{seg_ext}",
            ])
        else:
            cmd.extend([
                "-hls_segment_type", "mpegts",
                "-hls_segment_filename", f"{base}/{stem}_%v_%05d.ts",
            ])
        cmd.append(f"{base}/{stem}_%v.m3u8")
        return cmd + preview_output_args("[vprevout]", preview_path)

    # AV1 cannot be carried in MPEG-TS: switch the whole output to fragmented
    # MP4 (CMAF) when any variant is AV1. fMP4 is valid for AVC/HEVC too, so a
    # mixed ladder stays consistent.
    #
    # For fMP4 we use BARE output names and the caller runs ffmpeg with
    # cwd=output_dir: FFmpeg splits the playlist path on '/' only when locating
    # the init segment, so a Windows path would leave the init in the process
    # CWD (init 404). Bare names + cwd fixes it on every OS. TS output keeps the
    # existing absolute paths (no init segment, so it is unaffected).
    if copy_ts:
        cmd.extend(["-muxdelay", "0", "-muxpreload", "0"])
    # AV1 needs fMP4; other ladders use the container chosen in Advanced (MPEG-TS by default).
    fmp4 = use_av1 or adv.get("hls_segment_type") == "fmp4"
    flags = hls_flags
    for flag, on in (("program_date_time", adv.get("program_date_time")),
                     ("independent_segments", adv.get("independent_segments"))):
        if on and flag not in flags.split("+"):
            flags = f"{flags}+{flag}" if flags else flag
    common = ["-f", "hls", "-start_number", str(int(adv.get("start_number") or 1)),
              "-hls_time", "0.1" if pieces else str(segment_size),
              "-hls_list_size", "200" if pieces else str(hls_list_size), "-master_pl_name", f"{master_filename}.m3u8", "-hls_flags", flags]
    if fmp4:
        seg_ext = _av1_segment_ext(variants) if use_av1 else "m4s"
        variant_playlist = "live_%v.m3u8"
        cmd.extend(common + [
            "-hls_segment_type", "fmp4",
            "-hls_fmp4_init_filename", "init_%v.mp4",
            "-hls_segment_filename", f"seg_%v_%05d.{seg_ext}",
        ])
    else:
        variant_playlist = os.path.join(output_dir, "live_%v.m3u8")
        cmd.extend(common + [
            "-hls_segment_type", "mpegts",
            "-hls_segment_filename", os.path.join(output_dir, "seg_%v_%05d.ts"),
        ])

    cmd.append(variant_playlist)
    return (cmd + preview_output_args("[vprevout]", preview_path)
            + (preview_output_args("[vfinalout]", output_preview_path) if overlay_slots else [])
            + caption_output_args(caption_dir)
            + scte35_output_args(scte35_out))


def _input_options(adv: dict, url: str, input_type: str) -> List[str]:
    """Per-input options from the advanced settings (placed before that input's -i)."""
    out: List[str] = []
    u = (url or "").lower()
    if u.startswith(("http://", "https://")):
        if (input_type or "").upper() == "HLS" or u.split("?", 1)[0].endswith(".m3u8"):
            if int(adv.get("live_start_index", -3)) != -3:
                out += ["-live_start_index", str(int(adv["live_start_index"]))]
        if adv.get("reconnect"):
            out += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_on_network_error", "1",
                    "-reconnect_delay_max", str(int(adv.get("reconnect_delay_max") or 10))]
    if int(adv.get("rw_timeout") or 0) > 0 and not u.startswith(("udp://", "rtp://")):
        out += ["-rw_timeout", str(int(adv["rw_timeout"]) * 1_000_000)]
    return out


def caption_output_args(directory: Optional[str]) -> List[str]:
    if not directory:
        return []
    return ["-map", "[vccout]", "-an", "-sn", "-dn", "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "60k",
            "-a53cc", "1", "-bf", "0", "-threads", "1", "-force_key_frames", "expr:gte(t,n_forced*2)",
            "-f", "segment", "-segment_time", "2", "-segment_format", "mpegts",
            os.path.join(directory, "cc_%08d.ts")]


def scte35_output_args(path: Optional[str]) -> List[str]:
    """The input's first SCTE-35 data stream, unchanged, as raw sections."""
    if not path:
        return []
    return ["-map", "0:d:0", "-c:d", "copy", "-f", "data", path]


def preview_filter(src: str, dst: str, height: int = 270, interval: float = 2.0) -> str:
    """One small frame every `interval` seconds, scaled to `height` lines (even width)."""
    interval = min(max(float(interval or 2.0), 0.5), 10.0)
    height = int(height or 270) // 2 * 2 or 270
    return f"{src}fps=1/{interval:g},scale=-2:{height}:flags=fast_bilinear,format=yuvj420p{dst}"


def preview_output_args(label: str, preview_path: Optional[str]) -> List[str]:
    """A JPEG rewritten in place (atomically: written to a temp name, then renamed), so a
    reader never sees half a picture."""
    if not preview_path:
        return []
    return ["-map", label, "-an", "-sn", "-dn", "-c:v", "mjpeg", "-q:v", "6",
            "-f", "image2", "-update", "1", "-atomic_writing", "1", preview_path]


LIVE_OPTION_KEYS = ("deinterlace", "aspect_mode", "output_aspect", "color",
                    "audio_sample_rate", "audio_channels", "ad_markers", "captions", "advanced",
                    "overlays", "overlays_on_air", "subtitles",
                    "inputs", "default_input", "active_input", "auto_switch")


class InputRun:
    """One FFmpeg run of a channel whose input is followed: when its first segment is ready,
    the input's and the output's clocks are tied together."""

    def __init__(self, timeline, cues, log):
        self.timeline, self.cues, self.log = timeline, cues, log
        self.watcher = self.text = self.store = None
        self.runs, self._pts, self._done = 1, None, False

    def restart(self) -> None:
        self.runs, self._pts, self._done = self.runs + 1, None, False
        if self.timeline:
            self.timeline.reset()
        for x in (self.watcher, self.text):
            if x is not None:
                x.restart()

    def first_output(self, info: dict) -> None:
        """Called for new output; acts on the first of a run (its later calls retry)."""
        if self._done or info.get("pts") is None or (self.runs > 1 and self._pts is None and not info.get("joined")):
            return
        if self._pts is None:
            self._pts = info["pts"]
            if self.runs > 1:
                self.cues.input_restarted()
                if self.store:
                    self.store.new_run()
        if self.text is not None and hasattr(self.text, "first_output"):
            self.text.first_output(self._pts)
        if self.timeline is None:
            self._done = self.text is None or self.text._shift is not None
            return
        if self.watcher is None or not self.watcher.polled.wait(5) or not self.timeline.anchor(self._pts):
            return
        self._done = True
        self.watcher.anchored(self._pts)


def exact_cuts_possible(resolved: dict, adv: dict) -> bool:
    """Pieces are joined as MPEG-TS, and every source keyframe must reach every rendition."""
    fps = resolved["probe"].get("fps")
    return bool(fps) and adv.get("hls_segment_type") != "fmp4" and not adv.get("open_gop") and all(
        (r.get("video_codec") or "libx264") in ("libx264", "libx265") and abs(float(r["fps"]) - float(fps)) < 0.01
        for r in resolved["rungs"])


def _needs_probe(cfg: dict) -> bool:
    """True when some value can only come from the input (follow source)."""
    for v in cfg.get("variants") or []:
        if str(v.get("resolution", "")).lower() == "source" or media.is_source_dim(v.get("width")):
            return True
        if media.is_source(v.get("framerate", "source")) or str(v.get("framerate")).lower() == "half":
            return True
        if media.is_source(v.get("video_format", "source")):
            return True
    return False


def _carries_ts(url: str, input_type: str) -> bool:
    """Inputs whose SCTE-35 (if any) arrives in an MPEG-TS PID FFmpeg can hand over:
    SRT, UDP, RTP and TS over HTTP. RTMP (FLV) has none; HLS markers are read from the
    playlist instead."""
    u = (url or "").lower()
    if u.startswith(("srt://", "udp://", "rtp://")):
        return True
    return (input_type or "").upper() not in ("HLS", "RTMP") and u.split("?", 1)[0].endswith(".ts")


def resolve_live_params(cfg: dict, source_url: str, log=logging.info,
                        audio_url: Optional[str] = None, force_probe: bool = False,
                        locked: Optional[dict] = None) -> dict:
    """Probe the input and resolve every follow-source value for the live command.

    Raises media.ResolveError when a value that must follow the source cannot be read.
    A probe failure is tolerated when nothing needs it (the old behaviour).
    `locked` (live_inputs.output_shape): the output is fixed already, whatever this input is."""
    seg = float(cfg.get("segment_length") or 4)
    opts = {k: cfg[k] for k in LIVE_OPTION_KEYS if k in cfg}
    push_input = str(source_url).lower().startswith(("rtmp://", "rtmps://", "srt://", "udp://", "rtsp://"))
    try:
        if push_input and (locked or not _needs_probe(cfg)) and not force_probe:
            # A live push source may accept a single connection: do not spend it on a probe
            # when every rendition has fixed values.
            raise media.ResolveError("not probed (fixed ladder on a live push input)")
        probe = media.probe_media(source_url)
        log(f"Source: {media.describe_source(probe)}")
    except media.ResolveError as e:
        if locked and not push_input:
            raise media.ResolveError(f"The input could not be read ({e})")
        if _needs_probe(cfg) and not locked:
            raise media.ResolveError(f"The input could not be probed ({e}), and the ladder "
                                     f"follows the source for resolution, frame rate or format.")
        log(f"Input probe failed ({e}); using the ladder's fixed values.")
        probe = {"has_video": True, "has_audio": True, "fps": None, "bit_depth": 8,
                 "color_range": "tv", "is_interlaced": None}
    if audio_url:
        # The video playlist has no sound: the audio rendition is its own input.
        probe = dict(probe, has_audio=True)
        try:
            aprobe = media.probe_media(audio_url)
            for k in ("audio_codec", "audio_sample_rate", "audio_channels", "audio_layout"):
                if aprobe.get(k):
                    probe[k] = aprobe[k]
            log(f"Audio rendition: {aprobe.get('audio_codec')} {aprobe.get('audio_sample_rate')} Hz, "
                f"{aprobe.get('audio_channels')} ch")
        except media.ResolveError as e:
            log(f"Audio rendition probe failed ({e}); using the fixed audio values.")
    variants = [dict(v) for v in cfg.get("variants") or []]
    rungs = [dict(r) for r in locked["rungs"]] if locked else media.resolve_variants(variants, opts, probe, seg)
    import live_captions
    cc_cfg = live_captions.normalize(cfg.get("captions"))
    detected = None
    if cc_cfg["mode"] == "auto" and not push_input and probe.get("has_video", True) and "codec" in probe:
        detected = media.detect_closed_captions(source_url)
        log("Embedded captions: " + ("found" if detected else "none found" if detected is False else "not checked"))
    captions = live_captions.plan(cc_cfg, detected)
    if captions["keep"] and any(is_av1(r.get("video_codec", "")) for r in rungs):
        log("AV1 renditions cannot carry embedded captions; they are dropped on those renditions.")
    return {"rungs": rungs, "captions": captions, "audio": dict(locked["audio"]) if locked else media.resolve_audio(opts, probe, variants),
            "deinterlace": media.should_deinterlace(opts.get("deinterlace", "auto"), probe),
            "aspect_mode": opts.get("aspect_mode") or "pad",
            "has_audio": bool(probe.get("has_audio", True)), "probe": probe}


def build_live_rtmp_passthrough_command(
    input_url: str,
    rtmp_output_url: str,
    ffmpeg_path: str = "ffmpeg",
    loop_input: bool = False,
    preview_path: Optional[str] = None,
    preview_height: int = 270,
    preview_interval: float = 2.0,
) -> List[str]:
    """Simple RTMP passthrough / re-stream command. With `preview_path`, the video is also
    decoded for the thumbnail (the re-stream itself stays a copy)."""
    cmd = [ffmpeg_path, "-y", "-hide_banner", "-re"]
    if loop_input:
        cmd.extend(["-fflags", "+genpts", "-stream_loop", "-1"])
    cmd.extend([
        "-i", input_url,
        "-map", "0:v?", "-map", "0:a?",
        "-c", "copy",
        "-f", "flv",
        rtmp_output_url,
    ])
    if preview_path:
        cmd.extend(["-filter_complex",
                    preview_filter("[0:v]", "[vprevout]", preview_height, preview_interval)])
        cmd.extend(preview_output_args("[vprevout]", preview_path))
    return cmd


# Held from the last "was it cancelled?" check until the channel is registered, so a stop
# either prevents the start or finds the channel (see cancel_start).
_launch_lock = threading.Lock()
LIVE_PROBE_SECONDS = 30          # per ffprobe read of a live input that does not answer


def cancel_start(event: threading.Event) -> None:
    """Cancel a start_live_channel call that was given `event` as `cancelled`."""
    with _launch_lock:
        event.set()


class CannotStart(Exception):
    """A run could not be prepared; the message is for the user."""


class LiveRun:
    """One FFmpeg run of a channel on one input: where it reads, where it writes, its command
    and what follows the input beside it. A channel starts with one; switching the input makes
    another (live_switch.py)."""
    audio_url = slots = build_cmd = pieces_dir = scte35_fifo = sub_track = timeline = caption_dir = None
    resolved = cmd = cwd = None
    input_run = joiner = subtitles = store = watcher = inband = None
    copy_ts = exact = loop_active = passthrough = False

    def log(self, message: str) -> None:
        logging.info(f"[LIVE:{self.name}] {message}")

    def watchers(self) -> dict:
        return {"cue_watcher": self.watcher, "inband": self.inband, "overlays": self.slots, "subtitles": self.subtitles}


def prepare_run(channel_config: dict, tmp_dir: str, locked: Optional[dict] = None, silent: bool = False) -> LiveRun:
    """Read the input and work out the run's command. Raises CannotStart.

    `locked` = {"rungs", "audio", "has_audio"} of the channel's first run: another input is
    fitted to what the output already is. `silent`: the input has no sound, the output does."""
    run = LiveRun()
    run.name = name = channel_config.get("name", channel_config.get("channel_id"))
    ffmpeg_path = get_settings().ffmpeg_path
    # FFmpeg writes every HLS output into the staging directory; the live publisher sends
    # each segment and playlist on to the destination and deletes it here:
    #   S3           -> the bucket (instance role);
    #   MEDIAPACKAGE -> the ingest URL, HTTP PUT with digest auth;
    #   LOCAL        -> the channel's folder (under TRANSCODER_OUTPUT_ROOT on a server).
    # So ad markers can be written into the playlists (and SCTE-35 into the segments) on
    # the way out, and only a few seconds of output are ever on this disk.
    dest = channel_config.get("output_destination", "LOCAL").upper()
    run.dir = tmp_dir
    run.output_dir = output_dir = os.path.join(tmp_dir, "hls")
    os.makedirs(output_dir, exist_ok=True)

    input_url = channel_config["input_url"]
    input_type = channel_config.get("input_type", "HLS").upper()
    run.output_type = output_type = channel_config.get("output_type", "HLS").upper()

    segment_size = int(channel_config.get("segment_length", 4))
    run.master_filename = channel_config.get("master_filename", "live")
    preset = channel_config.get("preset", "ultrafast")
    variants = channel_config.get("variants", [])

    if not variants:
        raise CannotStart("No output variants specified")

    # Resolve an ABR master playlist down to its highest-quality variant so
    # FFmpeg reads one media playlist directly instead of re-fetching the
    # master. Failures here degrade to the original URL (never block a start).
    from safety import check_input_url
    run.resolution = resolution = resolve_live_input(input_url, input_type,
                                                     guard=lambda u: check_input_url(u, "Variant URL"))
    if resolution.get("refused"):
        raise CannotStart(resolution["error"])
    for warn in resolution.get("warnings", []):
        logging.warning(f"[LIVE:{name}] {warn}")
    if resolution.get("is_master") and resolution.get("selected_variant"):
        sel = resolution["selected_variant"]
        run.log(f"ABR master resolved -> {sel.get('resolution')} ({sel.get('bandwidth')} bps): {resolution['url']}")
    run.source_url = source_url = resolution.get("url") or input_url
    run.input_type = input_type
    run.audio_url = audio_url = resolution.get("audio_url")
    run.preview_path = preview_path = os.path.join(tmp_dir, PREVIEW_FILE)
    import advanced_options
    run.adv = adv_live = advanced_options.resolve(channel_config.get("advanced"), "live")
    run.ad_cfg = ad_cfg = live_cues.normalize(channel_config.get("ad_markers"))
    run.passthrough = passthrough = output_type == "HLS" and ad_cfg["input"] == "passthrough"
    import live_subtitles
    run.sub_cfg = sub_cfg = live_subtitles.normalize(channel_config.get("subtitles") if output_type == "HLS" else None)
    if sub_cfg["mode"] == "input":
        run.sub_track = live_subtitles.pick_track(resolution.get("renditions"), sub_cfg["language"])
        if run.sub_track is None and locked is None:
            if resolution.get("error"):
                logging.error(f"[LIVE:{name}] {resolution['error']}")
                raise CannotStart("The input playlist could not be read, so its subtitle track was not found. "
                                  "Check that the input is up.")
            raise CannotStart("The input has no subtitle track. Use the URL of an HLS master "
                              "playlist that lists one, or convert its closed captions.")
        if run.sub_track is None:
            run.log("This input has no subtitle track: subtitles stay empty while it is on air")
        else:
            run.log(f"Input subtitles: {run.sub_track.get('name')} ({run.sub_track.get('language')})")
    # An HLS input whose segments must be found again in the output (ad markers, subtitles).
    if output_type == "HLS" and looks_like_hls(source_url, input_type) and (passthrough or run.sub_track):
        run.timeline = InputTimeline(log=run.log)
    if sub_cfg["mode"] == "captions":
        run.caption_dir = os.path.join(tmp_dir, "cc")
        os.makedirs(run.caption_dir)

    # Looping only applies to a source that actually ends.
    run.finite = resolution.get("finite")
    run.loop_requested = bool(channel_config.get("loop_input", False))
    run.loop_active = should_loop(run.loop_requested, input_type, resolution.get("finite"))
    if run.loop_requested and not run.loop_active:
        run.log("Loop input requested but the source is continuous; looping not applied.")
    elif run.loop_active:
        run.log("Loop input enabled — source will restart on end.")

    # Build command
    if output_type == "RTMP":
        rtmp_url = channel_config.get("rtmp_output_url", "")
        if not rtmp_url:
            raise CannotStart("RTMP output URL required")
        run.cmd = build_live_rtmp_passthrough_command(
            source_url, rtmp_url, ffmpeg_path, loop_input=run.loop_active, preview_path=preview_path)
    else:
        hls_list_size = int(channel_config.get("hls_list_size", 6))
        requested_flags = channel_config.get("hls_flags", "delete_segments+append_list")
        hls_flags = staged_hls_flags(requested_flags)
        if live_cues.needs_program_date_time(channel_config.get("ad_markers")) and \
                "program_date_time" not in hls_flags:
            hls_flags += "+program_date_time"          # EXT-X-DATERANGE needs START-DATE
        if (run.timeline or run.caption_dir) and "append_list" not in hls_flags:
            hls_flags += "+append_list"                 # marks where a new FFmpeg run starts
        if dest == "MEDIAPACKAGE":
            try:
                target = mediapackage_target(channel_config.get("mediapackage_url", ""))
            except ValueError as e:
                raise CannotStart(str(e))
            # The ingest URL names the channel's master playlist (…/channel).
            run.master_filename = target["stem"]
        try:
            with media.probe_limit(LIVE_PROBE_SECONDS):
                run.resolved = resolved = resolve_live_params(
                    channel_config, source_url, log=run.log, audio_url=audio_url,
                    force_probe=passthrough and _carries_ts(source_url, input_type), locked=locked)
        except (media.ResolveError, ValueError) as e:
            raise CannotStart(str(e))
        silent = silent or bool(locked and locked["has_audio"] and not resolved["has_audio"])
        if locked:
            resolved["has_audio"] = locked["has_audio"]
            if silent:
                run.log("This input has no sound: silence is sent while it is on air")
        run.log("Resolved rungs: " + ", ".join(
            f"{r['name']} {r['width']}x{r['height']}@{media.fps_str(r['fps'])} gop={r['gop_frames']} "
            f"{r['pix_fmt']}" for r in resolved["rungs"]))
        if passthrough and resolved["probe"].get("has_scte35") and _carries_ts(source_url, input_type):
            run.scte35_fifo = os.path.join(tmp_dir, "scte35.fifo")
            run.log("The input carries SCTE-35: in-band markers are passed through")
        # Input timestamps are kept only for a TS feed (one clock, in-band markers). A playlist
        # may join shows with clocks of their own: the timeline follows those instead.
        run.copy_ts = passthrough and _carries_ts(source_url, input_type)
        run.exact = passthrough and bool(run.timeline or run.scte35_fifo) and exact_cuts_possible(resolved, adv_live)
        if passthrough and not run.exact:
            run.log("Ad markers go to the nearest segment (exact cuts need H.264/HEVC in "
                    "MPEG-TS at the source's frame rate)")
        if run.exact:
            run.pieces_dir = os.path.join(tmp_dir, "pieces")
            os.makedirs(run.pieces_dir)
        if channel_config.get("overlays") or channel_config.get("overlays_on_air"):
            from live_overlays import LiveOverlays
            try:
                run.slots = LiveOverlays(channel_config.get("overlays"), resolved["rungs"], resolved["probe"], tmp_dir,
                                         start_time=(resolved["probe"].get("start_time") or 0.0) if run.copy_ts else None,
                                         log=run.log)
            except Exception as e:
                logging.exception(f"[LIVE:{name}] Overlays could not be prepared")
                raise CannotStart(f"The overlays could not be prepared: {e}")
        # Built again for a loop relaunch: all-time overlays are part of the graph.
        run.build_cmd = lambda: build_live_hls_command(
            overlay_slots=run.slots,
            output_preview_path=os.path.join(tmp_dir, OUTPUT_PREVIEW_FILE) if run.slots else None,
            copy_ts=run.copy_ts,
            pieces=bool(run.pieces_dir),
            log_info=run.timeline is not None,
            caption_dir=run.caption_dir,
            scte35_out=run.scte35_fifo,
            captions=resolved.get("captions"),
            advanced=adv_live,
            preview_height=int(adv_live.get("preview_height") or 270),
            input_url=source_url,
            output_dir=run.pieces_dir or output_dir,
            variants=resolved["rungs"],
            resolved=resolved,
            segment_size=segment_size,
            master_filename=run.master_filename,
            preset=preset,
            hls_list_size=hls_list_size,
            hls_flags=hls_flags,
            ffmpeg_path=ffmpeg_path,
            input_type=input_type,
            # With a timeline the supervisor restarts FFmpeg instead: a pass inside FFmpeg
            # would repeat the input's clock unseen.
            loop_input=run.loop_active and run.timeline is None,
            audio_url=audio_url,
            preview_path=preview_path,
            silent_audio=silent,
        )
        run.cmd = run.build_cmd()
        # For fMP4/AV1 output we use bare filenames, so run ffmpeg with cwd=output
        # dir (see build_live_hls_command) — this keeps the init segment and media
        # segments together regardless of OS path separators.
        if variants_use_av1(variants) or adv_live.get("hls_segment_type") == "fmp4":
            run.cwd = output_dir
    run.segment_size = segment_size
    return run


def attach_run(run: LiveRun, channel_config: dict, cues) -> None:
    """What stands between the run's output and the publisher: exact cuts, clocks, subtitles.
    `cues`: the channel's cue engine, or its live_cues.RunCues for a run after a switch."""
    import live_subtitles
    mode = run.sub_cfg["mode"]
    if run.timeline is not None or run.caption_dir:
        run.input_run = InputRun(run.timeline, cues, run.log)
    if run.pieces_dir:
        from live_pieces import PieceJoiner
        run.joiner = PieceJoiner(run.pieces_dir, run.output_dir, run.segment_size,
                                 int(channel_config.get("hls_list_size", 6)),
                                 int(run.adv.get("start_number") or 1), breaks=cues.cut_points,
                                 master_name=f"{run.master_filename}.m3u8",
                                 on_start=run.input_run.first_output if run.input_run else None)
    if mode != "off":
        run.store = live_subtitles.CueStore()
        if run.sub_track:
            run.subtitles = live_subtitles.InputSubtitles(run.sub_track["url"], run.timeline, run.store,
                                                          live_input_cues._http_text, log=run.log)
        elif run.caption_dir:
            run.subtitles = live_subtitles.CaptionText(run.caption_dir, run.store, get_settings().ffmpeg_path,
                                                       run.sub_cfg["channel"], log=run.log)
        else:
            run.subtitles = live_subtitles.NoText()
        if run.input_run:
            run.input_run.text = run.subtitles
            run.input_run.store = run.store


def segment_hook(run: LiveRun, write_scte):
    """What the publisher calls with every segment before it is sent."""
    if not run.slots:
        return write_scte

    def hook(info):
        run.slots.segment(info)
        if write_scte:
            write_scte(info)
    return hook


def watch_run(run: LiveRun, cues) -> None:
    """Follow the input beside FFmpeg: its playlist, ad markers and subtitles."""
    if run.output_type != "HLS" or not (run.passthrough or run.timeline):
        return
    try:
        if looks_like_hls(run.source_url, run.input_type):
            from safety import check_input_url
            run.watcher = ManifestCueWatcher(run.source_url, cues if run.passthrough else None, run.ad_cfg["triggers"],
                                             log=run.log, timeline=run.timeline,
                                             guard=lambda u: check_input_url(u, "Segment URL"))
            if run.input_run:
                run.input_run.watcher = run.watcher
            run.watcher.start()
            run.log(f"Following the input playlist{' and its ad markers' if run.passthrough else ''}")
        if run.sub_track:
            run.subtitles.start()
        if run.scte35_fifo:
            run.inband = InbandCueReader(run.scte35_fifo, cues, run.ad_cfg["triggers"], log=run.log).start()
    except Exception as e:
        logging.error(f"[LIVE:{run.name}] Input ad markers could not be read: {e}")


def start_live_channel(channel_config: dict, db_update_callback=None,
                       cancelled: Optional[threading.Event] = None) -> dict:
    """
    Start a live transcoding channel. Reading a slow input can take a minute; a set
    `cancelled` event stops it from launching: {"success": False, "cancelled": True}.
    channel_config keys:
        channel_id, name, input_url, input_type,
        inputs, default_input, active_input, auto_switch (live_inputs.py),
        output_type (HLS/RTMP), output_destination (S3/LOCAL/MEDIAPACKAGE),
        s3_bucket, s3_path, s3_cloudfront_domain, local_path,
        mediapackage_url, mediapackage_user, mediapackage_password,
        rtmp_output_url, master_filename, segment_length,
        hls_list_size, hls_flags, preset, variants
    """
    channel_id = channel_config.get("channel_id") or str(uuid.uuid4())
    name = channel_config.get("name", channel_id)
    logging.info(f"[LIVE:{name}] Starting channel {channel_id}")

    work_root = get_settings().work_dir
    work_root.mkdir(parents=True, exist_ok=True)
    tmp_dir = tempfile.mkdtemp(prefix=f"live_{channel_id[:8]}_", dir=str(work_root))
    active = live_inputs.starting_input(channel_config)
    try:
        run = prepare_run(live_inputs.config_for(channel_config, active), tmp_dir)
    except CannotStart as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return {"success": False, "error": str(e)}

    safe_name = _sanitize_filename(name)
    # The id is part of the name: two channels with the same name never share a log.
    log_path = os.path.join(_LOGS_DIR, f"{safe_name}_{channel_id[:8]}_live.log")
    _channel_log_paths[channel_id] = log_path
    logging.info(f"[LIVE:{name}] FFmpeg cmd: {redact(' '.join(run.cmd))}")
    logging.info(f"[LIVE:{name}] FFmpeg log: {log_path}")

    publisher = s3_client = cues = write_scte = None
    if run.output_type == "HLS":
        dest = channel_config.get("output_destination", "LOCAL").upper()
        # Every HLS channel has a cue engine, so an operator can insert a break at any time;
        # with no breaks it adds nothing to the output.
        cues = live_cues.CueEngine(channel_config.get("ad_markers"), log=run.log)
        try:
            sink, where = _build_sink(channel_config, dest, name)
            if isinstance(sink, S3Sink):
                s3_client = sink.client
            # MediaPackage reads ad markers from SCTE-35 inside the segments; other
            # destinations get it too once ad markers are in use (downstream packagers).
            if dest == "MEDIAPACKAGE" or live_cues.is_active(channel_config.get("ad_markers")):
                write_scte = scte35.InbandWriter()
            cc_plan = run.resolved.get("captions")
            import live_master
            rates = {f"live_{r['name']}.m3u8": float(r["fps"]) for r in run.resolved["rungs"]}
            cc_name = cc_plan.get("name") if cc_plan and cc_plan.get("signal") else None

            def master_filter(text):
                return live_master.complete(text, rates, cc_name, run.sub_cfg if run.subtitles else None)
            attach_run(run, channel_config, cues)
            publisher = LivePublisher(run.output_dir, sink, master_name=f"{run.master_filename}.m3u8", tagger=cues,
                                      segment_hook=segment_hook(run, write_scte), master_filter=master_filter,
                                      joiner=run.joiner,
                                      prepare=run.input_run.first_output if run.input_run and not run.joiner else None,
                                      log=lambda m: logging.warning(f"[LIVE:{name}] {m}"))
            if run.subtitles:
                import live_subtitles
                publisher.follow_subtitles(live_subtitles.SubtitleTrack(
                    run.sub_cfg, publisher._send_bytes, sink.delete, run.subtitles, run.store, log=run.log),
                    f"live_{run.resolved['rungs'][0]['name']}")
            publisher.start()
            logging.info(f"[LIVE:{name}] Publishing to {where} (segments removed here once sent)")
        except Exception as e:
            # Without the publisher, segments would pile up on this server and never reach
            # the destination: refuse to start instead.
            logging.error(f"[LIVE:{name}] Output publisher could not start: {e}")
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return {"success": False, "error": f"The output could not be set up: {e}"}

    watch_run(run, cues)

    from logging_setup import rotate_channel_log

    def undo():
        _stop_watchers({"publisher": publisher, **run.watchers()})
        shutil.rmtree(tmp_dir, ignore_errors=True)
        _channel_log_paths.pop(channel_id, None)

    _launch_lock.acquire()
    if _shutting_down.is_set() or (cancelled is not None and cancelled.is_set()):
        _launch_lock.release()
        undo()
        return {"success": False, "cancelled": True, "error": "Stopped before it started."}
    try:
        os.makedirs(_LOGS_DIR, exist_ok=True)
        rotate_channel_log(log_path)
        # Append mode (O_APPEND): after logrotate's copytruncate FFmpeg writes at the new end
        # of the file instead of its old offset (which left the file full of NUL bytes).
        with open(log_path, "a") as log_f:
            process = _spawn(run.cmd, log_f, run.cwd, run.slots, run.timeline)
    except Exception as e:
        logging.error(f"[LIVE:{name}] FFmpeg could not start: {e}")
        _launch_lock.release()
        undo()
        return {"success": False, "error": f"FFmpeg could not start: {e}"}

    lock = threading.Lock()
    _live_locks[channel_id] = lock
    _live_channels[channel_id] = {
        "tmp_dir": tmp_dir,
        "log_path": log_path,
        "channel_config": channel_config,
        "publisher": publisher,
        "cues": cues,
        "write_scte": write_scte,
        "s3_client": s3_client,
        "started_at": datetime.utcnow().isoformat(),
        "status": "RUNNING",
        "master_filename": run.master_filename,
        "output_type": run.output_type,
        "restart_count": 0,
        "manual_stop": False,
        "active_input": active["id"],
        "switch": None,                     # the switch in progress (live_switch.Switch)
        "locked": live_inputs.output_shape(run.resolved) if run.resolved else None,
        **run_fields(run, process),
    }
    if publisher is not None:
        publisher.keep_open = run.loop_active or live_inputs.auto_switches(channel_config)
    try:
        if db_update_callback:
            db_update_callback(channel_id, "RUNNING", process.pid)      # before a stop can write STOPPED
    finally:
        _launch_lock.release()

    _executor.submit(_monitor_live_channel, channel_id, db_update_callback)

    playback_url = _build_live_playback_url(channel_config)
    return {
        "success": True,
        "channel_id": channel_id,
        "status": "RUNNING",
        "playback_url": playback_url,
        "pid": process.pid,
    }


def run_fields(run: LiveRun, process) -> dict:
    """The part of a channel's state that belongs to the run on air."""
    return {
        "process": process,
        "output_dir": run.output_dir,
        # Loop supervision state (see _monitor_live_channel).
        "loop": run.loop_active,
        "loop_requested": run.loop_requested,
        "ffmpeg_cmd": run.cmd,
        "ffmpeg_cwd": run.cwd,
        "source_url": run.source_url,
        "audio_url": run.audio_url,
        "selected_variant": run.resolution.get("selected_variant"),
        "preview_path": run.preview_path,
        "build_cmd": run.build_cmd,
        "timeline": run.timeline,
        "run": run.input_run,
        **run.watchers(),
    }


def _build_sink(cfg: dict, dest: str, name: str):
    """(sink, description) for a channel's HLS destination."""
    if dest == "S3":
        bucket, prefix = effective_s3_location(cfg, name)
        if not bucket:
            raise ValueError("no S3 bucket (job s3_bucket or S3_BUCKET)")
        return S3Sink(build_s3_client(), bucket, prefix), f"s3://{bucket}/{prefix}"
    if dest == "MEDIAPACKAGE":
        target = mediapackage_target(cfg.get("mediapackage_url", ""))
        return (MediaPackageSink(target["base"], cfg.get("mediapackage_user", ""),
                                 cfg.get("mediapackage_password", "")),
                f"MediaPackage {target['base']}/{target['stem']}.m3u8")
    local = (cfg.get("local_path") or "").strip()
    if not local:
        raise ValueError("no output folder")
    keep_window = "delete_segments" in (cfg.get("hls_flags") or "delete_segments")
    return LocalSink(local, keep_window=keep_window), local


def _build_live_playback_url(config: dict) -> str:
    dest = config.get("output_destination", "LOCAL").upper()
    master = config.get("master_filename", "live")
    if dest == "S3":
        return s3_playback_url(config, master, config.get("name", ""))
    elif dest == "MEDIAPACKAGE":
        return config.get("mediapackage_url", "")
    else:
        local = config.get("local_path", "/tmp/live")
        return f"file://{local}/{master}.m3u8"


def _stop_watchers(pinfo: dict):
    """Stop the publisher after one last pass, so the final segment and the final playlist
    reach the destination before the staging directory is deleted."""
    for key in ("cue_watcher", "inband", "overlays", "subtitles"):
        if pinfo.get(key) is not None:
            try:
                pinfo[key].stop()
            except Exception as e:
                logging.warning(f"{key} stop error: {e}")
    pub = pinfo.get("publisher")
    if pub is not None:
        try:
            pub.stop(final_scan=True)
        except Exception as e:
            logging.warning(f"Publisher stop error: {e}")
    try:
        if pinfo.get("periodic"):
            pinfo["periodic"].stop()
            pinfo["periodic"].settle = 0
            pinfo["periodic"].scan_once()
        if pinfo.get("handler"):
            pinfo["handler"].stop()
        if pinfo.get("observer") and pinfo["observer"].is_alive():
            pinfo["observer"].stop()
            pinfo["observer"].join(timeout=5)
    except Exception as e:
        logging.warning(f"Watcher stop error: {e}")


def _relaunch_ffmpeg(pinfo: dict, name: str):
    """Start a fresh FFmpeg for a looping channel, appending to its log."""
    with open(pinfo["log_path"], "a", errors="replace") as log_f:
        log_f.write(f"\n--- Loop restart #{pinfo['restart_count']} "
                    f"{datetime.utcnow().isoformat()} ---\n")
        log_f.flush()
        slots = pinfo.get("overlays")
        if slots:
            pinfo["ffmpeg_cmd"] = pinfo["build_cmd"]()
        if pinfo.get("run"):
            pinfo["run"].restart()
        return _spawn(pinfo["ffmpeg_cmd"], log_f, pinfo.get("ffmpeg_cwd"), slots, pinfo.get("timeline"))


def _spawn(cmd, log_f, cwd, slots, timeline):
    """Start FFmpeg, logging to `log_f`; with a timeline, its log is read on the way there."""
    process = (slots.spawn if slots else subprocess.Popen)(
        cmd, stdout=log_f, stderr=subprocess.PIPE if timeline else log_f, cwd=cwd)
    if timeline:
        FfmpegLog(process.stderr, log_f.name, timeline).start()
    return process


def _monitor_live_channel(channel_id: str, db_update_callback=None):
    """Supervise a live channel until it is stopped or ends for good.

    With "Loop input" enabled, FFmpeg's own -stream_loop handles most finite
    sources seamlessly. This supervisor is the backstop for inputs where
    -stream_loop is not honoured (some HLS/VOD demuxers): if the process exits
    on its own while looping is active, the source is restarted from the
    beginning so the live output continues.

    A run shorter than _MIN_HEALTHY_RUN_SECONDS counts as a failed start rather
    than a completed pass; after _MAX_CONSECUTIVE_FAST_RESTARTS of those in a
    row the channel is marked FAILED instead of spinning.

    The process on air changes when the user switches the input (live_switch.py); with "Switch
    to the next input" on, this supervisor does so itself when an input fails, ends or stalls.
    """
    import live_switch
    consecutive_fast = 0
    failure = None
    # The run this monitor supervises: an Edit replaces it with a new run (and a new monitor)
    # under the same channel id, and this monitor must then leave the new run alone.
    own = _live_channels.get(channel_id)

    while True:
        pinfo = _live_channels.get(channel_id)
        if not pinfo or pinfo is not own:
            return
        process = pinfo["process"]
        name = pinfo["channel_config"].get("name", channel_id)
        run_started = time.monotonic()

        stalled = False
        try:
            while True:
                try:
                    process.wait(timeout=2)
                    break
                except subprocess.TimeoutExpired:
                    if live_inputs.auto_switches(pinfo["channel_config"]) and not pinfo["switch"] and \
                            _stalled(pinfo, run_started):
                        logging.warning(f"[LIVE:{name}] The input has stalled")
                        stalled = True
                        live_switch._kill(process)
        except Exception as e:
            logging.error(f"[LIVE:{name}] Wait error: {e}")
            return

        ran_for = time.monotonic() - run_started
        returncode = process.returncode

        pinfo = _live_channels.get(channel_id)
        if not pinfo or pinfo.get("manual_stop"):
            return  # stop_live_channel owns teardown
        if _shutting_down.is_set():
            return  # the service is stopping: the row stays RUNNING and the next process resumes it

        # ---- the user is switching, or has switched, to another input ----
        switch = pinfo["switch"]
        if switch and pinfo["process"] is process:
            switch.done.wait()                       # it may still save the channel
        if _live_channels.get(channel_id) is not own or pinfo.get("manual_stop"):
            return
        if pinfo["process"] is not process:
            consecutive_fast = 0
            continue

        # ---- loop restart path -------------------------------------------
        if pinfo.get("loop") and not stalled:
            consecutive_fast = consecutive_fast + 1 if ran_for < _MIN_HEALTHY_RUN_SECONDS else 0
            if consecutive_fast > _MAX_CONSECUTIVE_FAST_RESTARTS:
                logging.error(
                    f"[LIVE:{name}] Loop restart aborted: {consecutive_fast} consecutive "
                    f"failures in under {_MIN_HEALTHY_RUN_SECONDS}s (rc={returncode}). "
                    f"Check the input.")
            else:
                if consecutive_fast:
                    time.sleep(_RESTART_BACKOFF_SECONDS)
                lock = _live_locks.get(channel_id)
                if not lock:
                    return
                with lock:
                    pinfo = _live_channels.get(channel_id)
                    if not pinfo or pinfo.get("manual_stop"):
                        return
                    if pinfo["process"] is not process:
                        continue                     # switched to another input meanwhile
                    pinfo["restart_count"] += 1
                    try:
                        pinfo["process"] = _relaunch_ffmpeg(pinfo, name)
                    except Exception as e:
                        logging.error(f"[LIVE:{name}] Loop restart failed: {e}")
                        break
                    logging.info(f"[LIVE:{name}] Source ended (rc={returncode}); "
                                 f"looped restart #{pinfo['restart_count']}")
                    if db_update_callback:
                        db_update_callback(channel_id, "RUNNING", pinfo["process"].pid)
                continue  # supervise the new process

        # ---- the next input, when the channel is set to -------------------
        if live_inputs.auto_switches(pinfo["channel_config"]):
            if live_switch.next_input(channel_id, pinfo):
                consecutive_fast = 0
                continue
            if pinfo.get("manual_stop") or _shutting_down.is_set():
                return
            failure = "The input on air stopped and no other input could take over."
            last = pinfo.get("switch_error")
            if last:
                failure += f" Last tried: {last['message']}"

        # ---- terminal path -----------------------------------------------
        break

    lock = _live_locks.get(channel_id)
    if not lock:
        return
    with lock:
        pinfo = _live_channels.get(channel_id)
        if not pinfo or pinfo.get("manual_stop"):
            return
        name = pinfo["channel_config"].get("name", channel_id)
        _stop_watchers(pinfo)

        status = "COMPLETED" if returncode == 0 and not failure else "FAILED"
        if returncode != 0:
            logging.error(f"[LIVE:{name}] FFmpeg exited with rc={returncode}")
        pinfo["status"] = status

        if db_update_callback:
            db_update_callback(channel_id, status, None, *([failure] if failure else []))

        try:
            shutil.rmtree(pinfo["tmp_dir"], ignore_errors=True)
        except Exception:
            pass

        _live_channels.pop(channel_id, None)
        _live_locks.pop(channel_id, None)


STALL_SECONDS = 30


def _stalled(pinfo: dict, run_started: float) -> bool:
    """No new segment for a while, although FFmpeg is still there: the input sends nothing."""
    limit = max(STALL_SECONDS, 5 * int(pinfo["channel_config"].get("segment_length") or 4))
    try:
        newest = max((e.stat().st_mtime for e in os.scandir(pinfo["output_dir"]) if e.name.endswith(".m3u8")), default=0)
    except OSError:
        return False
    return time.monotonic() - run_started > limit and time.time() - newest > limit


_shutting_down = threading.Event()


def shutdown() -> None:
    """The process is stopping: end every channel's FFmpeg (so none is orphaned) without
    recording the channels as stopped or failed. Their rows stay RUNNING, and the next
    process starts them again under the same ids (TRANSCODER_RESUME_LIVE)."""
    _shutting_down.set()
    for pinfo in list(_live_channels.values()):
        proc = pinfo.get("process")
        try:
            if pinfo.get("switch"):
                pinfo["switch"].abort()
            if proc and proc.poll() is None:
                proc.terminate()
        except Exception:
            pass
        try:
            _stop_watchers(pinfo)       # last segments and playlists still reach S3
        except Exception:
            pass


def stop_live_channel(channel_id: str, db_update_callback=None) -> dict:
    """Stop a live channel."""
    lock = _live_locks.get(channel_id)
    if not lock:
        return {"success": False, "error": "Channel not found"}
    going = _live_channels.get(channel_id)
    if going and going.get("switch"):
        going["switch"].abort()                 # the lock below waits for the last step of a switch

    with lock:
        pinfo = _live_channels.get(channel_id)
        if not pinfo:
            return {"success": False, "error": "Channel not found"}

        process = pinfo["process"]
        name = pinfo["channel_config"].get("name", channel_id)

        # Claim teardown before killing the process so the loop supervisor
        # never mistakes a deliberate stop for a source that ran to its end
        # and restarts it.
        pinfo["manual_stop"] = True
        pinfo["loop"] = False
        if pinfo.get("switch"):
            pinfo["switch"].abort()

        try:
            process.terminate()
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        except Exception as e:
            logging.error(f"[LIVE:{name}] Stop error: {e}")

        # After FFmpeg has exited, so its last segment and playlist are complete.
        _stop_watchers(pinfo)

        pinfo["status"] = "STOPPED"

        try:
            shutil.rmtree(pinfo["tmp_dir"], ignore_errors=True)
        except Exception:
            pass

        _live_channels.pop(channel_id, None)
        _live_locks.pop(channel_id, None)

        if db_update_callback:
            db_update_callback(channel_id, "STOPPED", None)

        logging.info(f"[LIVE:{name}] Channel {channel_id} stopped")
        return {"success": True, "message": "Channel stopped"}


def get_live_channel_status(channel_id: str) -> dict:
    pinfo = _live_channels.get(channel_id)
    if not pinfo:
        return {"channel_id": channel_id, "status": "NOT_FOUND"}
    return {
        "channel_id": channel_id,
        "status": pinfo.get("status", "RUNNING"),
        "started_at": pinfo.get("started_at"),
        "pid": pinfo["process"].pid if pinfo.get("process") else None,
        # Live has no known end, so there is no meaningful completion
        # percentage — the UI shows "In Progress" instead of a progress bar.
        "progress_pct": None,
        "loop": pinfo.get("loop", False),
        "loop_requested": pinfo.get("loop_requested", False),
        "restart_count": pinfo.get("restart_count", 0),
        "source_url": pinfo.get("source_url"),
        "audio_url": pinfo.get("audio_url"),
        "selected_variant": _variant_summary(pinfo.get("selected_variant")),
        "preview": bool(pinfo.get("preview_path")),
        "ad_markers": pinfo["cues"].status() if pinfo.get("cues") else None,
        "overlays": pinfo["overlays"].status() if pinfo.get("overlays") else None,
        "inputs": live_inputs_status(channel_id),
    }


def live_inputs_status(channel_id: str) -> Optional[dict]:
    """The inputs of a running HLS channel, which one is on air, and a switch in progress."""
    pinfo = _live_channels.get(channel_id)
    if not pinfo or pinfo["output_type"] != "HLS":
        return None
    cfg, sw = pinfo["channel_config"], pinfo.get("switch")
    return {"items": live_inputs.inputs_of(cfg), "default_input": live_inputs.default_id(cfg),
            "auto_switch": bool(cfg.get("auto_switch")), "active": pinfo["active_input"],
            "switching": {"input": sw.item["id"], "automatic": sw.automatic,
                          "seconds": round(time.time() - sw.started)} if sw else None,
            "error": pinfo.get("switch_error"), "max": live_inputs.MAX_INPUTS}


def set_live_inputs(channel_id: str, items: list, default: str, auto_switch: bool) -> str:
    """Change a running channel's list. The input on air, and one being switched to, stay as
    they are. Returns a problem or ''."""
    pinfo = _live_channels[channel_id]
    with _live_locks[channel_id]:
        cfg = pinfo["channel_config"]
        for i in {pinfo["active_input"], pinfo["switch"].item["id"] if pinfo["switch"] else None} - {None}:
            now = live_inputs.find(cfg, i)
            new = next((x for x in items if x["id"] == i), None)
            if new is None or any(new[k] != now[k] for k in ("url", "type", "loop")):
                return f"{now['name']} is on air: switch to another input before you change or remove it."
        main = next(i for i in items if i["id"] == default)
        cfg.update(inputs=items, default_input=default, auto_switch=auto_switch, input_url=main["url"],
                   input_type=main["type"], loop_input=main["loop"])
        if pinfo["publisher"]:
            pinfo["publisher"].keep_open = bool(pinfo["loop"]) or live_inputs.auto_switches(cfg)
    return ""


def live_overlays_of(channel_id: str):
    """The overlay controller of a channel running here, or None."""
    return (_live_channels.get(channel_id) or {}).get("overlays")


def set_live_overlays(channel_id: str, items: list) -> None:
    """Apply a new overlay list to a running channel, and keep it for its next restart."""
    pinfo = _live_channels[channel_id]
    pinfo["overlays"].update(items)
    pinfo["channel_config"]["overlays"] = items
    coming = pinfo.get("switch")
    if coming and coming.slots:
        coming.slots.update(items)              # the input being switched to has them too


def live_cue(channel_id: str, action: str, duration=None) -> dict:
    """Operator ad break: action 'out' starts one on the next segment (optionally with a
    duration, after which it ends by itself), 'in' ends the running one on the next segment."""
    pinfo = _live_channels.get(channel_id)
    if not pinfo:
        return {"success": False, "error": "The channel is not running here.", "code": 404}
    cues = pinfo.get("cues")
    if cues is None:
        return {"success": False, "error": "Ad breaks need an HLS output.", "code": 400}
    try:
        if action == "out":
            b = cues.manual_out(duration)
            msg = f"Ad break starts on the next segment (event {b.event_id})"
        elif action == "in":
            b = cues.manual_in()
            msg = f"Ad break ends on the next segment (event {b.event_id})"
        else:
            return {"success": False, "error": "action must be out or in", "code": 400}
    except RuntimeError as e:
        return {"success": False, "error": str(e), "code": 409}
    name = pinfo["channel_config"].get("name", channel_id)
    logging.info(f"[LIVE:{name}] {msg}")
    return {"success": True, "message": msg, "event_id": b.event_id}


def _variant_summary(v: Optional[dict]) -> Optional[dict]:
    if not v:
        return None
    return {k: v.get(k) for k in ("resolution", "bandwidth", "frame_rate", "codecs")}


def get_live_preview(channel_id: str, output: bool = False) -> Optional[dict]:
    """The latest input thumbnail of a running channel: {'path', 'age'} or None."""
    pinfo = _live_channels.get(channel_id)
    path = (pinfo or {}).get("preview_path")
    if path and output:
        path = os.path.join(os.path.dirname(path), OUTPUT_PREVIEW_FILE)
    if not path:
        return None
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    return {"path": path, "age": max(0.0, time.time() - mtime)}


def list_active_live_channels() -> list:
    return [
        {"channel_id": cid, "status": info.get("status", "RUNNING"),
         "name": info["channel_config"].get("name", cid),
         "started_at": info.get("started_at")}
        for cid, info in _live_channels.items()
    ]


def _live_log_path(channel_id: str) -> str:
    pinfo = _live_channels.get(channel_id)
    if pinfo:
        return pinfo.get("log_path", "")
    path = _channel_log_paths.get(channel_id, "")
    if path:
        return path
    # After a restart the in-memory map is empty: the file name carries the id.
    import glob
    found = sorted(glob.glob(os.path.join(_LOGS_DIR, f"*_{channel_id[:8]}_live.log")))
    return found[-1] if found else ""


def get_live_channel_logs(channel_id: str, tail: int = 100, max_bytes: int = 1024 * 1024) -> str:
    """The last `tail` lines of a channel's FFmpeg log (running or finished). Only the end of
    the file is read, NUL bytes are dropped, and credentials in URLs are masked: FFmpeg prints
    the ingest URL, password included, in its own error messages."""
    log_path = _live_log_path(channel_id)
    if not log_path or not os.path.exists(log_path):
        return ""
    try:
        with open(log_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().replace(b"\x00", b"").decode("utf-8", errors="replace")
        lines = data.splitlines(keepends=True)
        if size > max_bytes and lines:
            lines = lines[1:]          # the first line is probably cut
        return redact("".join(lines[-tail:]))
    except Exception:
        return ""