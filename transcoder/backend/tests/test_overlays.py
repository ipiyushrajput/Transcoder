"""Overlays: rules, images, the shared filter graph (real FFmpeg) and the live controller."""
import io
import os
import subprocess
import sys
import time
from fractions import Fraction

import pytest
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import overlay_art as art  # noqa: E402
import overlay_assets as assets  # noqa: E402
import overlay_graph as graph  # noqa: E402
import overlays as ov  # noqa: E402


def item(t="logo", start=1.0, end=5.0, oid=None, **options):
    base = {"ticker": {"text": "Breaking news"}, "lower_third": {"title": "Headline"},
            "qr": {"url": "https://example.com"}}.get(t, {})
    return {"id": oid or t, "type": t, "asset_id": None, "all_time": start is None, "start": start, "end": end,
            "options": {**base, **options}}


@pytest.fixture()
def store(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SERVER_DATA_DIR", tmp_path / "none")
    monkeypatch.setenv("TRANSCODER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("S3_BUCKET", raising=False)
    config.reset_settings()
    yield tmp_path
    config.reset_settings()


def png(w=1920, h=1080, color=(200, 30, 30, 255), hole=None):
    im = Image.new("RGBA", (w, h), color)
    if hole:
        im.paste((0, 0, 0, 0), hole)
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


# --------------------------------------------------------------------------- rules ---
def test_every_type_is_accepted_with_its_defaults():
    for t in ov.TYPES:
        assert ov.problem([item(t)], "vod", 10) == "", t
    assert len(ov.TYPES) == 11 and all(art.builtin(t).exists() for t in ov.TYPES)


def test_vod_times():
    assert "after the video does" in ov.problem([item(end=11.0)], "vod", 10)
    assert ov.problem([item(end=11.0)], "vod") == ""                    # length not known yet
    assert "after the start" in ov.problem([item(start=5.0, end=5.0)], "vod", 10)
    assert "at least 2 seconds" in ov.problem([item(start=5.0, end=6.0)], "vod", 10)
    assert "before the video" in ov.problem([item(start=-1.0)], "vod", 10)
    assert "All time" in ov.problem([dict(item(), start=None)], "vod", 10)
    assert ov.problem([item(start=float("nan"))], "vod", 10)
    assert ov.problem([item(start=None, end=None)], "vod", 10) == ""


def test_two_layouts_cannot_overlap_but_graphics_can():
    a, b = item("lband", 0.0, 5.0), item("pip", 4.0, 8.0)
    assert "resize the video" in ov.problem([a, b], "vod", 10)
    assert ov.problem([a, dict(b, start=5.0)], "vod", 10) == ""
    assert "resize the video" in ov.problem([dict(a, all_time=True), b], "vod", 10)
    stack = [item("logo", 0.0, 9.0, f"l{i}") for i in range(4)]
    assert ov.problem([a, *stack, item("ticker"), item("clock")], "vod", 10) == ""
    assert "At most 4" in ov.problem([*stack, item("qr", 1.0, 5.0)], "vod", 10)
    assert "Tickers" in ov.problem([item("ticker", oid="a"), item("ticker", oid="b")], "vod", 10)


def test_live_times_need_notice_on_a_running_channel():
    now = 1_800_000_000.0

    def live(s, e, **k):
        return dict(item(**k), start=ov.iso(now + s), end=ov.iso(now + e))
    assert ov.problem([live(5, 30)], "live", now=now) == ""                       # before the start: any time
    assert "at least 15 s" in ov.problem([live(5, 30)], "live", now=now, running={})
    assert ov.problem([live(16, 30)], "live", now=now, running={}) == ""
    on_air = ov.clean([live(-20, 30)])[0]
    assert ov.problem([on_air], "live", now=now, running={"logo": on_air}) == ""
    longer = dict(on_air, end=ov.iso(now + 90))
    assert ov.problem([longer], "live", now=now, running={"logo": on_air}) == ""   # only the end moved
    assert "has passed" in ov.problem([live(-20, -5)], "live", now=now)
    assert "All time" in ov.problem([item()], "live", now=now)                     # seconds, not a time
    assert "leave at least 15 s" in ov.problem([live(20, 30, t="lband"), live(35, 60, t="pip")], "live", now=now)


def test_options_and_text():
    for bad in (item("logo", size=0.9), item("logo", corner="middle"), item("logo", opacity=0),
                item("ticker", text=" "), item("ticker", speed=5000), item("lower_third", title="x" * 81),
                item("qr", url="javascript:alert(1)"), item("clock", mode="sundial"),
                item("clock", clock_start="25:00"), dict(item(), asset_id="../../etc/passwd"),
                dict(item(), asset_id="lband-" + "a" * 24), dict(item(), id="a b"), {"type": "nope"}, "x"):
        assert ov.problem([bad], "vod", 10), bad
    assert "Latin" in ov.problem([item("ticker", text="नमस्ते")], "vod", 10)
    assert ov.problem([item("ticker", text="It's 100% “ok”: a, b; [c] \\ d")], "vod", 10) == ""
    assert "duplicate" in ov.problem([item(), item()], "vod", 10)
    assert ov.clean([dict(item(), extra=1, options={"size": 0.1, "evil": 1})])[0]["options"] == {"size": 0.1}


# -------------------------------------------------------------------------- images ---
def test_images_are_checked_and_stored_as_clean_png(store):
    a = assets.add("logo", png(300, 100))
    assert a["id"].startswith("logo-") and assets.path_of(a["id"]).exists()
    assert assets.add("logo", png(300, 100))["id"] == a["id"]              # same picture, same id
    px = [int(1920 * 0.25), 0, 1920, 760]
    assert assets.add("lband", png(hole=px))["width"] == 1920
    for t, data, why in (("lband", png(), "transparent area"), ("pip", png(1000, 1000), "16:9"),
                         ("pip", png(640, 360), "1280x720"), ("logo", b"<svg/>", "not an image"),
                         ("logo", b"", "empty"), ("logo", png(8, 8), "too small"), ("logo", png(5000, 20), "largest side"),
                         ("logo", b"x" * (assets.MAX_BYTES + 1), "larger than")):
        with pytest.raises(assets.AssetError, match=why):
            assets.add(t, data)
    gif = io.BytesIO()
    Image.new("P", (50, 50)).save(gif, "GIF")
    with pytest.raises(assets.AssetError):
        assets.add("logo", gif.getvalue())
    with pytest.raises(assets.AssetError):
        assets.path_of("logo-" + "0" * 24)
    with pytest.raises(assets.AssetError):
        assets.path_of("../secret")


def test_images_go_to_s3_and_come_back_from_it(store, monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "b")
    monkeypatch.setenv("S3_PREFIX", "stg")
    config.reset_settings()
    kept = {}

    class S3:
        def upload_file(self, path, bucket, key, ExtraArgs=None):
            kept[bucket, key] = open(path, "rb").read()

        def download_file(self, bucket, key, path):
            open(path, "wb").write(kept[bucket, key])
    import s3_uploader
    monkeypatch.setattr(s3_uploader, "build_s3_client", lambda: S3())
    a = assets.add("logo", png(200, 100))
    assert list(kept) == [("b", f"stg/_overlay-assets/{a['id']}.png")]
    path = assets.path_of(a["id"])
    os.utime(path, (1, 1))
    assert assets.prune_cache() == 1 and not path.exists()
    assert assets.path_of(a["id"]).exists()
    assert s3_uploader.s3_path_problem("_overlay-assets/x")


def test_url_images_check_every_hop(store, monkeypatch):
    import requests
    import safety
    seen = []

    class R:
        def __init__(self, status, headers=None, body=b""):
            self.status_code, self.headers, self.body = status, headers or {}, body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def iter_content(self, n):
            return [self.body[i:i + n] for i in range(0, len(self.body), n)]
    pages = {"https://cdn.example.com/a.png": R(302, {"Location": "http://169.254.169.254/latest"}),
             "https://cdn.example.com/ok.png": R(200, body=png(100, 50)),
             "https://cdn.example.com/big.png": R(200, body=b"0" * (assets.MAX_BYTES + 10)),
             "https://cdn.example.com/no.png": R(404)}
    monkeypatch.setattr(requests, "get", lambda u, **k: seen.append(u) or pages[u])
    monkeypatch.setattr(safety, "_resolve", lambda h: {__import__("ipaddress").ip_address("93.184.216.34")})
    with pytest.raises(assets.AssetError):
        assets.fetch("https://cdn.example.com/a.png")
    assert seen == ["https://cdn.example.com/a.png"]                       # the inner host was never asked
    assert assets.add_url("logo", "https://cdn.example.com/ok.png")["width"] == 100
    for u, why in (("big", "larger"), ("no", "404")):
        with pytest.raises(assets.AssetError, match=why):
            assets.fetch(f"https://cdn.example.com/{u}.png")
    for u in ("file:///etc/passwd", "ftp://x/y.png", "/etc/passwd"):
        with pytest.raises(assets.AssetError, match="http"):
            assets.fetch(u)


def test_upload_limit_applies_to_the_upload_route_only(store, monkeypatch):
    monkeypatch.setenv("TRANSCODER_ENV", "local")
    monkeypatch.setenv("AUTH_REQUIRED", "false")
    config.reset_settings()
    import app as app_module
    c = app_module.create_app().test_client()
    noise = Image.frombytes("RGB", (1300, 1000), os.urandom(3_900_000))
    b = io.BytesIO()
    noise.save(b, "PNG")
    assert len(b.getvalue()) > 3_000_000
    r = c.post("/api/overlays/assets", data={"type": "logo", "file": (io.BytesIO(b.getvalue()), "a.png")})
    assert r.status_code == 200, r.data[:300]
    assert c.get(f"/api/overlays/assets/{r.get_json()['id']}").mimetype == "image/png"
    assert c.post("/api/vod/start", data=b"x" * 3_000_000, content_type="application/json").status_code in (400, 413)
    assert c.post("/api/overlays/preview", json={"overlay": {"type": "ticker"}}).status_code == 400
    p = c.post("/api/overlays/preview", json={"overlay": item("lband")})
    assert p.status_code == 200 and p.data[:2] == b"\xff\xd8"


# --------------------------------------------------------------------------- graph ---
W, H = 640, 360
FPS = 25


def burn(tmp_path, items, seconds, rungs=None, offset=0.0, total=None, src="color=0x808080"):
    """Run the VOD graph on a grey source; returns the first rung's RGB frames."""
    import media
    rungs = rungs or [{"name": "a", "width": W, "height": H, "pix_fmt": "yuv420p", "fps": Fraction(FPS)}]
    v = graph.VodOverlays(items, rungs, {"color_space": "bt709"}, str(tmp_path), total or offset + seconds)
    show = v.visible(offset, seconds)
    args, index = v.inputs(show, 1)
    n = len(rungs)
    chains = [f"[0:v]split={n}" + "".join(f"[v{i}]" for i in range(n))]
    chains += [f"[v{i}]{media.filter_for_rung(r, 'pad')}[{'vr' if show else 'vo'}{i}]" for i, r in enumerate(rungs)]
    if show:
        chains += v.chains(rungs, show, index, offset)
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", f"{src}:s={W}x{H}:r={FPS}:d={seconds}", *args,
           "-filter_complex", ";".join(chains)]
    outs = []
    for i, r in enumerate(rungs):
        outs.append(str(tmp_path / f"o{i}.rgb"))
        cmd += ["-map", f"[vo{i}]", "-vf", "scale=in_color_matrix=bt709", "-pix_fmt", "rgb24", "-f", "rawvideo", "-y", outs[-1]]
    cmd = [c for k, c in enumerate(cmd) if not (c == "-vf" or (k and cmd[k - 1] == "-vf"))]
    subprocess.run(cmd, check=True, timeout=60)
    out = []
    for r, path in zip(rungs, outs):
        data, size = open(path, "rb").read(), r["width"] * r["height"] * 3
        out.append([data[k:k + size] for k in range(0, len(data), size)])
    return out


def changed(frame, plain, w, box):
    x0, y0, x1, y1 = box
    return any(abs(frame[(y * w + x) * 3 + c] - plain[(y * w + x) * 3 + c]) > 40
               for y in range(y0, y1, 3) for x in range(x0, x1, 3) for c in range(3))


SPOT = {"lband": (0, 120, 20, 240), "rband": (620, 100, 640, 240), "top_band": (0, 0, 640, 40),
        "bottom_band": (0, 300, 640, 360), "pip": (0, 60, 300, 300), "double_box": (420, 60, 640, 300),
        "logo": (520, 16, 620, 50), "lower_third": (32, 250, 320, 330), "ticker": (0, 334, 640, 360),
        "clock": (26, 18, 110, 46), "qr": (520, 250, 616, 342)}


@pytest.mark.parametrize("t", list(ov.TYPES))
def test_each_overlay_shows_exactly_in_its_window(tmp_path, t):
    frames = burn(tmp_path, [item(t, 1.0, 3.0)], 4)[0]
    plain = frames[0]
    assert len(frames) == 4 * FPS                                   # the frame count is kept
    assert all(f == plain for f in frames[:FPS])                    # not one frame early
    assert all(f == plain for f in frames[3 * FPS:])                # nor late
    shown = [changed(f, plain, W, SPOT[t]) for f in frames]
    first, last = shown.index(True), len(shown) - 1 - shown[::-1].index(True)
    assert FPS <= first <= FPS + 9 and last >= 3 * FPS - 9
    assert all(shown[first:last + 1])                               # no flicker in between


def test_overlays_reach_every_rendition_and_keep_ten_bit(tmp_path):
    rungs = [{"name": "a", "width": W, "height": H, "pix_fmt": "yuv420p10le", "fps": Fraction(FPS)},
             {"name": "b", "width": 320, "height": 180, "pix_fmt": "yuv420p", "fps": Fraction(FPS)}]
    a, b = burn(tmp_path, [item("lband", None, None), item("logo", None, None)], 1, rungs)
    for frames, w, h in ((a, W, H), (b, 320, 180)):
        px = frames[-1]
        inside, art_px = ((h // 4) * w + w // 2) * 3, ((h // 2) * w + 2) * 3
        assert abs(px[inside] - 128) < 8 and px[art_px] < 80


def test_an_overlay_carries_on_across_a_clip_join(tmp_path):
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    whole = burn(tmp_path / "one", [item("ticker", 1.0, 5.0), item("lband", 1.0, 5.0)], 6)[0]
    second = burn(tmp_path / "two", [item("ticker", 1.0, 5.0), item("lband", 1.0, 5.0)], 3, offset=3.0, total=6)[0]
    for k in (0, 10, 40, 49, 60):                                   # same picture at the same output time
        assert max(abs(p - q) for p, q in zip(second[k], whole[75 + k])) < 60, k
        assert sum(abs(p - q) > 24 for p, q in zip(second[k], whole[75 + k])) < 400, k


def test_expressions_fit_ffmpegs_command_limit():
    for t in ov.LAYOUTS:
        for v in graph.layout_exprs(t, 123456.789, 987654.321).values():
            assert len(v) < 255
    for v in graph.ticker_exprs(123456.789, 987654.321, 0.123456, 6.123456).values():
        assert len(v) < 255
    assert len(graph.corner_x("(main_w-overlay_w)", "top_right", 123456.789, 987654.321, True)) < 255


def test_no_overlays_leaves_the_vod_command_alone():
    import inspect
    import vod_transcoder
    assert inspect.signature(vod_transcoder._video_clip_cmd).parameters["burn"].default is None


# ---------------------------------------------------------------------------- live ---
RUNGS = [{"name": "a", "width": 1280, "height": 720, "pix_fmt": "yuv420p", "fps": Fraction(25)},
         {"name": "b", "width": 640, "height": 360, "pix_fmt": "yuv420p", "fps": Fraction(25)}]


class Pipe:
    def __init__(self):
        self.stdin, self.lines = self, []

    def poll(self):
        return None

    def write(self, b):
        self.lines.append(b.decode())

    def flush(self):
        pass

    def close(self):
        pass


@pytest.fixture()
def live(store, tmp_path, monkeypatch):
    import types
    import live_overlays
    from live_overlays import LiveOverlays
    now = float(int(time.time()))          # whole seconds: times are kept to the millisecond
    # A fixed clock: drawing the art takes a while on a busy machine.
    monkeypatch.setattr(live_overlays, "time", types.SimpleNamespace(time=lambda: now))

    def make(items):
        c = LiveOverlays(items, RUNGS, {}, str(tmp_path / "ch"), log=lambda m: None)
        c._proc = Pipe()
        c._anchor.extend([now - 100] * 5)          # stream time 100 s = now
        return c
    make.now = now
    make.at = lambda s, e, t="logo", oid=None, **o: dict(item(t, oid=oid, **o), start=ov.iso(now + s), end=ov.iso(now + e))
    return make


def test_live_all_time_logo_is_in_the_graph_from_the_first_frame(live):
    c = live([item("logo", None, None)])
    text = ";".join(c.chains(RUNGS, 1))
    assert "overlay@ovg0=x='(main_w-overlay_w)'" in text and "overlay@ovg1=x='main_w'" in text
    assert text.count("overlay@ovg0") == 2 and c.inputs().count("-i") == 9


def test_live_overlay_is_loaded_ahead_then_timed_exactly(live):
    n = live.now
    c = live([live.at(90, 120)])
    c.tick(n)
    assert not c._proc.lines and c._items["logo"]["slot"] is None           # too early to load
    c.tick(n + 40)
    assert c._items["logo"]["slot"] == "image0" and not c._proc.lines       # FFmpeg is still reading it
    c.tick(n + 49)
    assert any("gte(t,190.000)*lt(t,220.000)" in x for x in c._proc.lines)
    assert all(x.startswith("Coverlay@ovg0 -1 ") and x.endswith("\n") for x in c._proc.lines)
    c.tick(n + 91)
    assert c.status()["items"][0]["state"] == "on_air"
    c.tick(n + 123)
    assert c.status()["items"][0]["state"] == "ended" and c._slots["image0"] is None


def pocket_x(c):
    return [x for x in c._proc.lines if "ovpk -1 x" in x]


def test_live_changes_while_on_air(live):
    n = live.now
    a = live.at(3, 60, "lband")
    c = live([a])
    c.tick(n + 1)
    c.tick(n + 5)
    assert len(pocket_x(c)) == 1 and "gte(t,103.000)*lt(t,160.000)" in pocket_x(c)[0]
    assert c.status()["items"][0]["state"] == "on_air"
    c.update([dict(a, end=ov.iso(n + 90))])                                  # longer: same start, new end
    c.tick(n + 6)
    assert "gte(t,103.000)*lt(t,190.000)" in pocket_x(c)[-1]
    c.tick(n + 7)
    c.update([])                                                             # removed: leaves, then frees the slot
    c.tick(n + 8)
    assert c.items() == [] and "gte(t,103.000)*lt(t,110.100)" in pocket_x(c)[-1]
    c.tick(n + 20)
    assert c._slots["layout"] is None and not c._items


def test_live_relaunch_and_late_start_show_the_rest(live):
    n = live.now
    c = live([live.at(-30, 60, "lband")])                                    # resumed in the middle
    c.tick(n + 1)
    assert "gte(t,102.500)*lt(t,160.000)" in pocket_x(c)[-1]
    c = live([live.at(-30, -5)])
    c.tick(n + 1)
    assert c.status()["items"][0]["state"] == "ended" and not c._proc.lines


def test_live_command_text_never_carries_user_text(live):
    c = live([live.at(1, 60, "ticker", text="x y q C all -1 quit"), live.at(1, 60, "lower_third", title="q")])
    c.tick(live.now + 1)
    assert c._proc.lines and not any("quit" in x or x.count("\n") != 1 for x in c._proc.lines)


def test_overlays_api_on_a_running_channel(live, monkeypatch):
    from flask import Flask
    import live_transcoder as lt
    import routes.live_routes as lr
    app = Flask(__name__)
    app.register_blueprint(lr.live_bp)
    monkeypatch.setattr(lr, "get_db", lambda: None)
    http = app.test_client()
    assert http.put("/api/live/c/overlays", json={"overlays": []}).status_code == 409
    c = live([item("logo", None, None)])
    monkeypatch.setitem(lt._live_channels, "c", {"overlays": c, "channel_config": {}})
    logo = c.items()[0]
    r = http.put("/api/live/c/overlays", json={"overlays": [logo, live.at(3, 30, "ticker")]})
    assert r.status_code == 400 and "15 s" in r.get_json()["error"] and r.get_json()["earliest_start"]
    r = http.put("/api/live/c/overlays", json={"overlays": [logo, live.at(30, 60, "ticker"), live.at(-60, -30, "qr")]})
    assert r.status_code == 200 and [i["type"] for i in r.get_json()["items"]] == ["logo", "ticker"]
    assert [i["type"] for i in lt._live_channels["c"]["channel_config"]["overlays"]] == ["logo", "ticker"]
    assert http.get("/api/live/c/overlays").get_json()["lead_s"] == 15
