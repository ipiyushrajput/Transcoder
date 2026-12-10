"""Check a finished HLS package before anything is published (AI-Transcoder parity).

A job used to report COMPLETED as long as no step raised, so a rendition whose packaging
went wrong could go missing while the master still pointed at it, and a truncated encode
published as if it were whole. This looks at what is on disk and fails the job, naming
every problem, before a broken package can reach S3 or be reported as done.

Adapted from AI-Transcoder ``hls_toolkit/package_validator.py`` for this transcoder's
names (``<master>.m3u8``, ``variant_<rung>.m3u8``) and for AV1 fMP4 playlists
(EXT-X-MAP init segments are checked too).
"""
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

_URI_ATTRIBUTE = re.compile(r'URI="([^"]+)"')


class PackageInvalid(RuntimeError):
    """The package failed validation; the message lists the problems."""


def _read_lines(path: Path) -> List[str]:
    return path.read_text(encoding="utf-8", errors="replace").splitlines()


def master_references(master: Path):
    """(variant playlist URIs, media playlist URIs) listed in a master playlist."""
    variants, media = [], []
    lines = _read_lines(master)
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("#EXT-X-STREAM-INF"):
            for nxt in lines[i + 1:]:
                if nxt.strip() and not nxt.strip().startswith("#"):
                    variants.append(nxt.strip())
                    break
        elif stripped.startswith("#EXT-X-MEDIA"):
            match = _URI_ATTRIBUTE.search(stripped)
            if match:
                media.append(match.group(1))
    return variants, media


def _check_media_playlist(path: Path, problems: List[str]) -> Optional[Dict[str, Any]]:
    lines = _read_lines(path)
    name = path.name
    if not lines or lines[0].strip() != "#EXTM3U":
        problems.append(f"{name}: not an HLS playlist (no #EXTM3U header)")
        return None
    if not any(line.strip() == "#EXT-X-ENDLIST" for line in lines):
        problems.append(f"{name}: incomplete — no #EXT-X-ENDLIST")

    total = 0.0
    segments = 0
    missing: List[str] = []
    empty: List[str] = []
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("#EXT-X-MAP"):
            m = _URI_ATTRIBUTE.search(stripped)
            if m and not (path.parent / m.group(1)).is_file():
                missing.append(m.group(1))
            continue
        if not stripped.startswith("#EXTINF:"):
            continue
        try:
            total += float(stripped.split(":", 1)[1].split(",", 1)[0])
        except ValueError:
            problems.append(f"{name}: unreadable segment duration on line {i + 1}")
        uri = next((n.strip() for n in lines[i + 1:]
                    if n.strip() and not n.strip().startswith("#")), None)
        if uri is None:
            problems.append(f"{name}: segment entry on line {i + 1} has no file")
            continue
        segments += 1
        segment = path.parent / uri
        if not segment.is_file():
            missing.append(uri)
        elif segment.stat().st_size == 0:
            empty.append(uri)
    if segments == 0:
        problems.append(f"{name}: contains no segments")
    if missing:
        problems.append(f"{name}: {len(missing)} file(s) missing, e.g. {', '.join(missing[:3])}")
    if empty:
        problems.append(f"{name}: {len(empty)} segment(s) are empty, e.g. {', '.join(empty[:3])}")
    return {"segments": segments, "duration": round(total, 6)}


def validate_package(output_dir, master_name: str, expected_renditions: List[str],
                     expected_duration: Optional[float] = None, hls_time: float = 6.0,
                     expect_thumbnails: bool = False,
                     scte35_pid: Optional[int] = None) -> Dict[str, Any]:
    """Raise PackageInvalid unless the package is whole; return a summary otherwise.

    Checks that the master exists and lists every expected rendition
    (``variant_<name>.m3u8``); that every playlist it references exists, is complete and
    has all its segments, none empty; that each playlist's total duration matches
    `expected_duration` to within max(1 s, hls_time / 2); that every TS segment declares
    the SCTE-35 PID (when one is set); and that thumbnails exist when requested."""
    from ts_pmt import declares_scte35

    output_dir = Path(output_dir)
    problems: List[str] = []
    master = output_dir / master_name
    if not master.is_file():
        raise PackageInvalid(f"The package has no master playlist ({master_name}).")

    variants, media = master_references(master)
    if not variants:
        problems.append(f"{master_name} lists no renditions")
    for name in expected_renditions:
        playlist = f"variant_{name}.m3u8"
        if playlist not in variants:
            problems.append(f"{master_name} does not list rendition {name} ({playlist})")

    tolerance = max(1.0, 0.5 * float(hls_time or 6.0))
    summary: Dict[str, Any] = {"renditions": {}, "media_playlists": {}}
    for uri in variants + media:
        path = output_dir / uri
        if not path.is_file():
            problems.append(f"{master_name} references {uri}, which does not exist")
            continue
        totals = _check_media_playlist(path, problems)
        if totals is None:
            continue
        (summary["renditions"] if uri in variants else summary["media_playlists"])[uri] = totals
        if expected_duration and expected_duration > 0:
            gap = abs(totals["duration"] - expected_duration)
            if gap > tolerance:
                problems.append(f"{uri}: runs {totals['duration']:.3f}s but "
                                f"{expected_duration:.3f}s was expected (off by {gap:.3f}s; "
                                f"tolerance {tolerance:.1f}s)")

    # Every MPEG-TS rendition must split at the same points, or players cannot switch between
    # them (and ad markers would sit on different boundaries per rendition). A rung whose
    # frame rate does not divide the segment length evenly is the usual cause.
    cuts = {}
    for uri in variants:
        path = output_dir / uri
        if not path.is_file():
            continue
        lines = _read_lines(path)
        if any(ln.startswith("#EXT-X-MAP") for ln in lines):
            continue                                 # fMP4 (AV1) rungs are cut by duration
        t, starts = 0.0, []
        for ln in lines:
            if ln.startswith("#EXTINF:"):
                try:
                    starts.append(round(t, 2))
                    t += float(ln.split(":", 1)[1].split(",", 1)[0])
                except ValueError:
                    pass
        cuts[uri] = starts
    if len(cuts) > 1:
        ref_uri, ref = next(iter(cuts.items()))
        for uri, starts in cuts.items():
            if len(starts) != len(ref) or any(abs(a - b) > 0.1 for a, b in zip(starts, ref)):
                problems.append(f"{uri} is split differently from {ref_uri} ({len(starts)} vs "
                                f"{len(ref)} segments): renditions must share segment boundaries. "
                                f"Check that every rendition's frame rate fits the segment length.")

    if scte35_pid is not None:
        for uri in variants:
            playlist = output_dir / uri
            if not playlist.is_file():
                continue
            segs = [output_dir / ln.strip() for ln in _read_lines(playlist)
                    if ln.strip().endswith(".ts")]
            bad = [s.name for s in segs if s.is_file() and not declares_scte35(s, scte35_pid)]
            if bad:
                problems.append(f"{uri}: {len(bad)} segment(s) do not declare the SCTE-35 PID "
                                f"{scte35_pid:#x} in their PMT, e.g. {bad[0]}")

    if expect_thumbnails and not any((output_dir / "thumbnails").glob("*.jpg")):
        problems.append("thumbnails were requested but none were produced")

    if problems:
        shown = problems[:20]
        more = f"\n  ... and {len(problems) - 20} more" if len(problems) > 20 else ""
        raise PackageInvalid("The package failed validation, so it was not published:\n  "
                             + "\n  ".join(shown) + more)
    return summary


__all__ = ["validate_package", "PackageInvalid", "master_references"]
