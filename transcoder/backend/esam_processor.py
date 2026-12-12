import html
import re
import math
import xml.etree.ElementTree as ET
import logging
from pathlib import Path


ESAM_NS = {
    "esam": "urn:cablelabs:iptvservices:esam:xsd:signal:1",
    "sig": "urn:cablelabs:md:xsd:signaling:3.0",
    "common": "urn:cablelabs:iptvservices:esam:xsd:common:1",
}

MCC_NS = {
    "ns2": "http://www.cablelabs.com/namespaces/metadata/xsd/confirmation/2",
    "ns3": "http://www.cablelabs.com/namespaces/metadata/xsd/signaling/2",
}

FLOAT_TOLERANCE = 0.05


def normalize_xml_input(text) -> str:
    """The XML as pasted, made parseable.

    XML copied out of JSON, a Python repr or a log arrives escaped: a literal backslash-n
    for each newline and backslash-quote for each quote (often wrapped in quotes as well).
    The XML parser stops at the first such quote, so every signal was lost. This undoes that
    escaping; well-formed XML is returned unchanged (apart from surrounding whitespace and a
    byte-order mark)."""
    if text is None:
        return ""
    s = str(text).strip().lstrip("\ufeff").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'" and "<" in s:
        s = s[1:-1].strip()
    if '\\"' in s or "\\n" in s or "\\t" in s:
        s = (s.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", "\t")
              .replace('\\"', '"').replace("\\'", "'").replace("\\\\", "\\"))
    return s.strip()


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _child(el, name):
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _parse(xml_string: str):
    """(root, error message). Namespaces do not matter: elements are matched by local name."""
    text = normalize_xml_input(xml_string)
    if not text:
        return None, "it is empty"
    try:
        return ET.fromstring(text.encode("utf-8")), ""
    except ET.ParseError as e:
        return None, f"it is not well-formed XML ({e})"


def scc_problem(xml_string: str) -> str:
    """Why an SCC XML yields no ad signal, or '' when it is usable."""
    root, err = _parse(xml_string)
    if root is None:
        return f"The SCC XML cannot be read: {err}."
    if not parse_esam_scc_xml(xml_string):
        return ("The SCC XML has no ResponseSignal with an NPTPoint nptPoint=... value, so there "
                "is no ad signal to place.")
    return ""


def mcc_problem(xml_string: str) -> str:
    """Why an MCC XML cannot be used, or '' (an empty MCC is fine)."""
    if not normalize_xml_input(xml_string):
        return ""
    root, err = _parse(xml_string)
    return f"The MCC XML cannot be read: {err}." if root is None else ""


def parse_esam_scc_xml(xml_string: str) -> list:
    """Parse ESAM Signal Conditioning XML (SignalProcessingNotification). Sorted events."""
    root, err = _parse(xml_string)
    if root is None:
        if err != "it is empty":
            logging.error(f"Failed to parse ESAM SCC XML: {err}")
        return []

    events = []
    for rs in root.iter():
        if _local(rs.tag) != "ResponseSignal":
            continue
        point = _child(rs, "NPTPoint")
        if point is None:
            continue
        try:
            npt = float(point.get("nptPoint"))
        except (ValueError, TypeError):
            continue
        seginfo = None
        desc = _child(rs, "SCTE35PointDescriptor")
        if desc is not None:
            seginfo = _child(desc, "SegmentationDescriptorInfo")
        ev = {
            "npt": npt,
            "duration": None,
            "segmentTypeId": None,
            "segmentEventId": None,
            "acquisitionSignalID": rs.get("acquisitionSignalID"),
        }
        if seginfo is not None:
            dur_str = seginfo.get("duration") or seginfo.get("Duration")
            if dur_str and dur_str.startswith("PT") and dur_str.endswith("S"):
                try:
                    ev["duration"] = float(dur_str[2:-1])
                except ValueError:
                    pass
            ev["segmentTypeId"] = seginfo.get("segmentTypeId")
            ev["segmentEventId"] = seginfo.get("segmentEventId")
        events.append(ev)

    events.sort(key=lambda x: x["npt"])
    logging.info(f"Parsed {len(events)} ESAM events from SCC XML")
    return events


def parse_mcc_xml_asset_tags(xml_string: str) -> dict:
    """Parse MCC XML (ManifestConfirmConditionNotification) -> {acquisitionSignalID:
    '#EXT-X-ASSET:...'}."""
    root, err = _parse(xml_string)
    if root is None:
        if err != "it is empty":
            logging.error(f"Failed to parse MCC XML: {err}")
        return {}

    asset_tags_map = {}
    for manifest_response in root.iter():
        if _local(manifest_response.tag) != "ManifestResponse":
            continue
        acq_id = manifest_response.get("acquisitionSignalID")
        if not acq_id:
            continue
        asset_tag = None
        for tag_el in manifest_response.iter():
            if _local(tag_el.tag) != "Tag":
                continue
            value = tag_el.get("value")
            if value:
                decoded = html.unescape(value)
                m = re.search(r"(#EXT-X-ASSET:[^\n<]*)", decoded)
                if m:
                    asset_tag = m.group(1).strip()
                    if asset_tag.endswith("-->"):
                        asset_tag = asset_tag[:-3].strip()
                    break
        if asset_tag:
            asset_tags_map[acq_id] = asset_tag
        else:
            logging.warning(f"No #EXT-X-ASSET tag for acquisitionSignalID '{acq_id}'")

    logging.info(f"Parsed {len(asset_tags_map)} asset tag(s) from MCC XML")
    return asset_tags_map


def prepare_esam_events(events: list, clips_sec: list, fps, snap_frames: int = 10) -> list:
    """AI-Transcoder's pre-processing on the SOURCE timeline: de-duplicate by NPT (first
    wins) and snap an event within `snap_frames` of a clip's end onto that end frame, so a
    break meant for a clip boundary lands exactly on it."""
    unique, seen = [], set()
    for ev in events:
        if ev.get("npt") is None or ev["npt"] in seen:
            continue
        seen.add(ev["npt"])
        unique.append(dict(ev))
    if len(unique) != len(events):
        logging.info(f"ESAM: de-duplicated {len(events)} events to {len(unique)} by NPT")
    f = float(fps) if fps else 0.0
    if f > 0 and clips_sec:
        ends = [math.floor(float(ce) * f) for _, ce in clips_sec]
        for ev in unique:
            frame = math.floor(float(ev["npt"]) * f)
            nearest = min(ends, key=lambda cf: abs(cf - frame))
            if abs(frame - nearest) <= snap_frames and frame != nearest:
                logging.info(f"ESAM: snapping {ev['npt']:.3f}s to the clip end {nearest / f:.3f}s")
                ev["npt"] = nearest / f
    return unique


def remap_esam_events_for_merged_clips(events: list, clips_sec: list) -> list:
    """Remap ESAM NPT values from the source timeline to the compacted output timeline.

    clips_sec: (start, end) source windows **in playback order** (the order the clips are
    encoded and merged). An event inside a clip maps to its position in that clip's output;
    an event in a gap maps to the output start of the clip that follows it in source time;
    an event after every clip maps to the end of the timeline."""
    if not events:
        return []
    if not clips_sec:
        return [dict(e) for e in events]
    clips = [(float(s), float(e)) for s, e in clips_sec if float(e) > float(s)]
    if not clips:
        return []
    offsets, acc = [], 0.0
    for cs, ce in clips:
        offsets.append(acc)
        acc += ce - cs
    total = acc

    remapped = []
    for ev in events:
        npt = float(ev["npt"])
        new_npt = None
        for (cs, ce), off in zip(clips, offsets):
            if cs - FLOAT_TOLERANCE <= npt < ce + FLOAT_TOLERANCE:
                new_npt = min(max(npt - cs, 0.0), ce - cs) + off
                break
        if new_npt is None:
            later = [(cs, off) for (cs, _), off in zip(clips, offsets) if cs >= npt]
            new_npt = min(later)[1] if later else total
        ev2 = dict(ev)
        ev2["npt"] = round(new_npt, 3)
        remapped.append(ev2)
    remapped.sort(key=lambda x: x["npt"])
    logging.info(f"Remapped {len(remapped)} ESAM events to the compacted timeline")
    return remapped


def esam_force_times(remapped_events: list, clip_join_times: list, fps,
                     total_duration: float, debounce_frames: int = 5) -> list:
    """Times (output timeline) where every rendition must start a new segment: each ad
    signal plus each clip join, debounced at `debounce_frames` (AI-Transcoder's
    -hls_force_times, here fed to the segment muxer and to -force_key_frames)."""
    f = float(fps) if fps else 25.0
    pts = sorted({round(float(e["npt"]), 6) for e in remapped_events}
                 | {round(float(t), 6) for t in clip_join_times})
    pts = [t for t in pts if 0.0 < t < total_duration - 0.5 / f]
    out = []
    min_gap = debounce_frames / f
    for t in pts:
        if not out or t - out[-1] > min_gap:
            out.append(t)
        else:
            logging.info(f"ESAM: debouncing force time {t:.6f}s (too close to {out[-1]:.6f}s)")
    return out


def parse_variant_segments(m3u8_path: Path):
    """Parse an HLS media playlist.

    Returns (lines, segments, total_duration) where each segment is
    (seg_start, seg_end, seg_uri, uri_line_index).
    """
    text = Path(m3u8_path).read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    segments = []
    total = 0.0
    i = 0
    while i < len(lines):
        ln = lines[i].strip()
        if ln.startswith("#EXTINF:"):
            try:
                dur = float(ln.split(":", 1)[1].split(",", 1)[0])
            except (ValueError, IndexError):
                dur = 0.0
            if i + 1 < len(lines):
                seg_file = lines[i + 1].strip()
                segments.append((total, total + dur, seg_file, i + 1))
            total += dur
            i += 2
        else:
            i += 1
    return lines, segments, total


def _has_marker_near(lines, insert_index, prefixes, window=1):
    start = max(0, insert_index - window)
    end = min(len(lines), insert_index + window + 1)
    for k in range(start, end):
        ln = lines[k].strip()
        for p in prefixes:
            if ln.startswith(p):
                return True
    return False


def _bump_segment_lines(segments, from_line, delta=1):
    for k in range(len(segments)):
        s, e, f, ln = segments[k]
        if ln >= from_line:
            segments[k] = (s, e, f, ln + delta)


def _is_master_playlist(lines) -> bool:
    return any(ln.strip().startswith("#EXT-X-STREAM-INF") for ln in lines)


def _find_variant_paths(lines, basepath: Path) -> list:
    variants = []
    i = 0
    while i < len(lines):
        ln = lines[i].strip()
        if ln.startswith("#EXT-X-STREAM-INF"):
            j = i + 1
            while j < len(lines) and lines[j].strip() == "":
                j += 1
            if j < len(lines):
                uri = lines[j].strip()
                variants.append((uri, (basepath / uri).resolve()))
            i = j
        else:
            i += 1
    return variants


def _find_subtitle_playlist_paths(lines, basepath: Path) -> list:
    paths = []
    for line in lines:
        ln = line.strip()
        if "TYPE=SUBTITLES" in ln:
            m = re.search(r'URI="([^"]+)"', ln)
            if m:
                paths.append((m.group(1), (basepath / m.group(1)).resolve()))
    return paths


MARKER_SNAP_SECONDS = 0.5


def _nearest_segment_start(segments, npt: float):
    best = None
    for idx, (sstart, _e, _f, _l) in enumerate(segments):
        start = round(float(sstart), 3)
        if best is None or abs(npt - start) < abs(npt - best[1]):
            best = (idx, start)
    return best


def inject_markers_into_variant(m3u8_path: Path, events: list,
                                asset_tags_map: dict = None,
                                video_segments: list = None) -> int:
    """Inject Elemental-style ad markers into one media playlist (AI-Transcoder logic).

    * A signal within 0.05 s of a segment start goes before that segment; within 0.5 s it
      is snapped onto that boundary (the encoder split the segment there).
    * A signal inside a segment goes after it; past the end, before #EXT-X-ENDLIST (a
      duplicate CUE-OUT there is suppressed; a CUE-IN there is skipped).
    * 0-duration: CUE-OUT:0 [+ ASSET] + CUE-IN. Otherwise CUE-OUT:<d> [+ ASSET], then
      CUE-OUT-CONT:<elapsed>/<d> after each following segment, CUE-IN when it ends.
    * segmentTypeId 53 alone: CUE-IN."""
    asset_tags_map = asset_tags_map or {}
    m3u8_path = Path(m3u8_path)
    lines, segments, _total = parse_variant_segments(m3u8_path)
    if not segments:
        logging.info(f"{m3u8_path.name}: no segments, skipping ESAM")
        return 0
    ref = video_segments if video_segments else segments
    # Align to the reference by index; a playlist with a different segment count (e.g. an
    # AV1 rung) uses its own timings.
    if len(ref) != len(segments):
        ref = segments

    plans = []
    for ev0 in events:
        ev = dict(ev0)
        npt = round(float(ev.get("npt", 0.0)), 3)
        nearest = _nearest_segment_start(ref, npt)
        if nearest is not None:
            b, boundary = nearest
            distance = abs(npt - boundary)
            playlist_end = round(float(ref[-1][1]), 3)
            nearer_end = abs(npt - playlist_end) <= distance
            if FLOAT_TOLERANCE < distance <= MARKER_SNAP_SECONDS and not nearer_end:
                plans.append({"seg_index": b - 1 if b > 0 else -1, "event": ev,
                              "npt_aligned": boundary})
                continue
        matched = False
        for idx, (sstart, send, _f, _l) in enumerate(ref):
            s0, s1 = round(float(sstart), 3), round(float(send), 3)
            if math.isclose(npt, s0, abs_tol=FLOAT_TOLERANCE):
                plans.append({"seg_index": idx - 1 if idx else -1, "event": ev, "npt_aligned": s0})
                matched = True
                break
            if s0 < npt < s1 + FLOAT_TOLERANCE:
                plans.append({"seg_index": idx, "event": ev, "npt_aligned": s0})
                matched = True
                break
        if not matched:
            last_start, last_end = round(float(ref[-1][0]), 3), round(float(ref[-1][1]), 3)
            if last_start <= npt <= last_end + FLOAT_TOLERANCE:
                plans.append({"seg_index": len(ref) - 1, "event": ev, "npt_aligned": last_start})
            elif npt > last_end + FLOAT_TOLERANCE:
                plans.append({"seg_index": len(ref) - 1, "event": ev, "npt_aligned": last_end,
                              "insert_at_end": True})
            else:
                logging.info(f"{m3u8_path.name}: signal {npt:.3f}s outside segments, skipped")
    if not plans:
        return 0
    plans.sort(key=lambda p: (p["seg_index"], p["npt_aligned"], p["event"].get("npt", 0.0)),
               reverse=True)

    def _dur(ev):
        d = ev.get("duration") if ev.get("duration") is not None else 0.0
        d = round(float(d), 3)
        return 0.0 if d < FLOAT_TOLERANCE else d

    inserted = 0
    for plan in plans:
        idx, ev = plan["seg_index"], plan["event"]
        stype = str(ev.get("segmentTypeId") or "")
        dur = _dur(ev)
        acq = ev.get("acquisitionSignalID")

        if plan.get("insert_at_end"):
            try:
                insert_pos = len(lines) - 1 - next(i for i, ln in enumerate(reversed(lines))
                                                   if ln.strip() == "#EXT-X-ENDLIST")
            except StopIteration:
                insert_pos = len(lines)
            if stype == "53":
                continue
            block = [f"#EXT-X-CUE-OUT:{'0' if dur == 0.0 else f'{dur:.3f}'}\n"]
            if acq and acq in asset_tags_map:
                block.append(f"{asset_tags_map[acq]}\n")
            if dur == 0.0:
                block.append("#EXT-X-CUE-IN\n")
            if _has_marker_near(lines, insert_pos, ["#EXT-X-CUE-OUT"]):
                continue
            for ln in reversed(block):
                lines.insert(insert_pos, ln)
            inserted += len(block)
            continue

        if idx == -1:
            sstart = 0.0
            insert_pos = max(0, segments[0][3] - 1)
        else:
            sstart = segments[idx][0]
            insert_pos = segments[idx][3] + 1

        exists = _has_marker_near(lines, insert_pos,
                                  ["#EXT-X-CUE-OUT", "#EXT-X-CUE-OUT-CONT", "#EXT-X-CUE-IN"])
        aligned = math.isclose(plan["npt_aligned"], round(float(sstart), 3), abs_tol=FLOAT_TOLERANCE)
        if exists and aligned:
            continue

        if stype == "53":
            lines.insert(insert_pos, "#EXT-X-CUE-IN\n")
            _bump_segment_lines(segments, insert_pos)
            inserted += 1
            continue

        block = [f"#EXT-X-CUE-OUT:{'0' if dur == 0.0 else f'{dur:.3f}'}\n"]
        if acq and acq in asset_tags_map:
            block.append(f"{asset_tags_map[acq]}\n")
        if dur == 0.0:
            block.append("#EXT-X-CUE-IN\n")
        for off, ln in enumerate(block):
            lines.insert(insert_pos + off, ln)
        _bump_segment_lines(segments, insert_pos, delta=len(block))
        inserted += len(block)
        if dur == 0.0:
            continue

        anchor = round(float(sstart), 3) if idx >= 0 else 0.0
        j = idx + 1
        while j < len(segments):
            seg_start, _se, _sf, seg_line = segments[j]
            elapsed = round(round(float(seg_start), 3) - anchor, 3)
            pos = seg_line + 1
            if elapsed >= dur - FLOAT_TOLERANCE:
                if not _has_marker_near(lines, pos, ["#EXT-X-CUE-IN"]) or \
                        not math.isclose(elapsed, dur, abs_tol=FLOAT_TOLERANCE):
                    lines.insert(pos, "#EXT-X-CUE-IN\n")
                    _bump_segment_lines(segments, pos)
                    inserted += 1
                break
            if not _has_marker_near(lines, pos, ["#EXT-X-CUE-OUT-CONT"]) or \
                    not math.isclose(elapsed, dur, abs_tol=FLOAT_TOLERANCE):
                lines.insert(pos, f"#EXT-X-CUE-OUT-CONT:{elapsed:.3f}/{dur:.3f}\n")
                _bump_segment_lines(segments, pos)
                inserted += 1
            j += 1
        else:
            pos = segments[-1][3] + 1
            if not _has_marker_near(lines, pos, ["#EXT-X-CUE-IN"]):
                lines.insert(pos, "#EXT-X-CUE-IN\n")
                _bump_segment_lines(segments, pos)
                inserted += 1

    m3u8_path.write_text("".join(lines), encoding="utf-8")
    return inserted


def process_esam_on_output(output_dir: str, events: list,
                           subtitle_playlist_path: str = None,
                           mcc_xml: str = None,
                           video_segments: list = None) -> int:
    """Inject ESAM markers into all video variants and the subtitle playlist."""
    if not events:
        return 0

    asset_tags_map = parse_mcc_xml_asset_tags(mcc_xml) if mcc_xml else {}
    output_path = Path(output_dir)
    total = 0

    master = None
    for candidate in output_path.glob("*.m3u8"):
        content = candidate.read_text(encoding="utf-8").splitlines(keepends=True)
        if _is_master_playlist(content):
            master = candidate
            break

    if master:
        content = master.read_text(encoding="utf-8").splitlines(keepends=True)
        for uri, abs_path in _find_variant_paths(content, output_path):
            if abs_path.exists():
                cnt = inject_markers_into_variant(abs_path, events, asset_tags_map, video_segments)
                total += cnt
                logging.info(f"  ESAM: {uri}: {cnt} lines injected")
        for uri, abs_path in _find_subtitle_playlist_paths(content, output_path):
            if abs_path.exists():
                cnt = inject_markers_into_variant(abs_path, events, asset_tags_map, video_segments)
                total += cnt
                logging.info(f"  ESAM: subtitle {uri}: {cnt} lines injected")
    else:
        for m3u8 in output_path.glob("*.m3u8"):
            content = m3u8.read_text(encoding="utf-8").splitlines(keepends=True)
            if not _is_master_playlist(content):
                total += inject_markers_into_variant(m3u8, events, asset_tags_map, video_segments)

    if subtitle_playlist_path:
        sub_path = Path(subtitle_playlist_path)
        if sub_path.exists():
            already = False
            if master:
                content = master.read_text(encoding="utf-8").splitlines(keepends=True)
                done = [p for _, p in _find_subtitle_playlist_paths(content, output_path)]
                already = sub_path.resolve() in done
            if not already:
                total += inject_markers_into_variant(sub_path, events, asset_tags_map, video_segments)

    return total
