"""Overlay types, images and previews (/api/overlays/...)."""
import logging
import os
import shutil
import subprocess
import tempfile
import threading

from flask import Blueprint, Response, jsonify, request, send_file

import overlay_assets
import overlays
from config import get_settings

overlay_bp = Blueprint("overlays", __name__, url_prefix="/api/overlays")

UPLOAD_PATH = "/api/overlays/assets"
UPLOAD_LIMIT = overlay_assets.MAX_BYTES + 64 * 1024        # the image plus the form around it
_previews = threading.BoundedSemaphore(2)
PREVIEW_W, PREVIEW_H = 960, 540


@overlay_bp.route("/types", methods=["GET"])
def types():
    resp = jsonify({"types": overlays.public_types(), "max_overlays": overlays.MAX_OVERLAYS,
                    "live_lead_s": overlays.LIVE_LEAD_S})
    resp.headers["Cache-Control"] = "max-age=3600"
    return resp


@overlay_bp.route("/assets", methods=["POST"])
def add_asset():
    """An image by upload (multipart: type, file) or from a URL (JSON: type, url)."""
    try:
        if request.files.get("file") is not None:
            f = request.files["file"]
            asset = overlay_assets.add(request.form.get("type", ""), f.read(overlay_assets.MAX_BYTES + 1))
        else:
            data = request.get_json(silent=True)
            data = data if isinstance(data, dict) else {}
            t, url = data.get("type"), data.get("url")
            if t not in overlays.TYPES:
                return jsonify({"error": "Unknown overlay type"}), 400
            if not isinstance(url, str) or not url.strip():
                return jsonify({"error": "Choose an image or enter its URL"}), 400
            asset = overlay_assets.add_url(t, url)
    except overlay_assets.AssetError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(asset), 200


@overlay_bp.route("/assets/<asset_id>", methods=["GET"])
def get_asset(asset_id):
    try:
        path = overlay_assets.path_of(asset_id)
    except overlay_assets.AssetError as e:
        return jsonify({"error": str(e)}), 404
    resp = send_file(path, mimetype="image/png")
    resp.headers["Cache-Control"] = "private, max-age=86400"      # the id names the content
    return resp


@overlay_bp.route("/preview", methods=["POST"])
def preview():
    """How an overlay looks once it has settled: one frame through the graph jobs use."""
    data = request.get_json(silent=True)
    item = (data or {}).get("overlay") if isinstance(data, dict) else None
    kind = "live" if isinstance(data, dict) and data.get("kind") == "live" else "vod"
    if not isinstance(item, dict):
        return jsonify({"error": "overlay is required"}), 400
    shown = dict(item, id="preview", all_time=True, start=None, end=None)
    err = overlays.problem([shown], kind) or overlay_assets.missing([shown])
    if err:
        return jsonify({"error": err.split(": ", 1)[-1].capitalize()}), 400
    shown = overlays.clean([shown])[0]
    if shown["type"] == "clock":
        o = shown["options"] = dict(overlays.options_of(shown))
        if o["mode"] == "countdown":
            o["target"] = 600
        elif kind == "live":
            import time
            t = int(time.time() + float(o["tz_offset_minutes"]) * 60) % 86400
            o["clock_start"] = f"{t // 3600:02d}:{t % 3600 // 60:02d}"
    if not _previews.acquire(timeout=5):
        return jsonify({"error": "Previews are busy. Try again in a moment."}), 429
    work = tempfile.mkdtemp(prefix="ovprev_")
    try:
        return Response(_render(shown, work), mimetype="image/jpeg", headers={"Cache-Control": "no-store"})
    except Exception as e:
        logging.exception(f"Overlay preview failed: {e}")
        return jsonify({"error": "The preview could not be made; see the server log."}), 500
    finally:
        _previews.release()
        shutil.rmtree(work, ignore_errors=True)


def _render(item: dict, work: str) -> bytes:
    import overlay_graph
    from fractions import Fraction
    rung = {"name": "p", "width": PREVIEW_W, "height": PREVIEW_H, "pix_fmt": "yuv420p", "fps": Fraction(25)}
    v = overlay_graph.VodOverlays([item], [rung], {"color_space": "bt709"}, work, 3600.0)
    args, index = v.inputs([0], 1)
    chains = v.chains([rung], [0], index, 0.0)
    sample = os.path.join(work, "sample.png")
    _sample_frame().save(sample)
    # The ticker starts off screen: show it 4 s in.
    at = 4.0 if item["type"] == "ticker" else 0.5
    cmd = [get_settings().ffmpeg_path, "-y", "-hide_banner", "-nostdin", "-v", "error",
           "-loop", "1", "-framerate", "10", "-t", str(at + 0.2), "-i", sample, *args, "-filter_complex",
           f"[0:v]scale={PREVIEW_W}:{PREVIEW_H}:out_color_matrix=bt709,setsar=1[vr0];" + ";".join(chains)
           + f";[vo0]trim=start={at},scale=in_color_matrix=bt709:out_color_matrix=bt601:out_range=full,format=yuvj420p[o]",
           "-map", "[o]", "-frames:v", "1", "-q:v", "4", "-f", "mjpeg", "-"]
    r = subprocess.run(cmd, capture_output=True, timeout=30)
    if r.returncode or not r.stdout:
        raise RuntimeError(r.stderr.decode("utf-8", "replace")[-800:])
    return r.stdout


def _sample_frame():
    """A stand-in for the video: a neutral dusk scene, so any art reads clearly on it."""
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (PREVIEW_W, PREVIEW_H))
    d = ImageDraw.Draw(im)
    for y in range(PREVIEW_H):
        k = y / PREVIEW_H
        d.line([(0, y), (PREVIEW_W, y)], fill=(int(70 + 120 * k), int(96 + 60 * k), int(140 + 10 * k)))
    d.ellipse([610, 210, 730, 330], fill=(246, 214, 160))
    d.polygon([(0, 400), (220, 250), (420, 390), (600, 280), (820, 410), (960, 330), (960, 540), (0, 540)],
              fill=(52, 66, 92))
    d.polygon([(0, 470), (300, 380), (560, 470), (800, 400), (960, 460), (960, 540), (0, 540)], fill=(32, 42, 62))
    return im
