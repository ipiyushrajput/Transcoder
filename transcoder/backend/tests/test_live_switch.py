"""Several inputs on one live channel: the list, and switching with real FFmpeg."""
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import live_inputs as li  # noqa: E402
import live_subtitles as ls  # noqa: E402
import ts_pts  # noqa: E402
from live_cues import CueEngine, RunCues  # noqa: E402
from live_publisher import LivePublisher, Sink  # noqa: E402
from tests.live_origin import Origin  # noqa: E402
from tests.test_config import env  # noqa: E402,F401

HZ = 90000
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")


def item(i, url="https://o.example.com/a.m3u8", kind="HLS", loop=False, name=None):
    return {"id": i, "name": name or f"Camera {i}", "url": url, "type": kind, "loop": loop}


@pytest.fixture()
def no_dns(monkeypatch):
    monkeypatch.setattr("safety.check_input_url", lambda *a, **k: None)


# --------------------------------------------------------------------------- the list ---
def test_a_channel_without_a_list_has_its_one_input():
    cfg = {"input_url": "srt://h:1", "input_type": "SRT", "loop_input": False}
    assert li.inputs_of(cfg) == [{"id": "main", "name": "Input 1", "url": "srt://h:1", "type": "SRT", "loop": False}]
    assert li.starting_input(cfg)["id"] == "main" and not li.auto_switches(dict(cfg, auto_switch=True))
    data = {"input_url": "x", "auto_switch": True}
    assert li.apply(data) == "" and data == {"input_url": "x"}


def test_the_default_input_is_the_channels_own(no_dns):
    data = {"inputs": [item("a"), item("b", "srt://h:2", "srt", name=" Stage ")], "default_input": "b", "active_input": "a"}
    assert li.apply(data) == ""
    assert (data["input_url"], data["input_type"], data["loop_input"]) == ("srt://h:2", "SRT", False)
    assert "active_input" not in data and data["inputs"][1]["name"] == "Stage"
    assert li.starting_input(dict(data, active_input="a"))["id"] == "a"          # a resumed channel
    assert [i["id"] for i in li.candidates({"inputs": [item(x) for x in "abcd"]}, "b")] == ["c", "d", "a"]


@pytest.mark.parametrize("items, says", [
    ([], "at least one"), ([item("a"), item("a")], "Two inputs"), ([item("a"), item("a", name="x")], "unique"),
    ([item("a", url=" ")], "URL"), ([item("a", kind="UDPX")], "type"), ([item(f"i{n}") for n in range(11)], "10 inputs"),
    ([dict(item("a"), name="")], "name"), ([dict(item("a"), loop="yes")], "loop")])
def test_bad_lists_are_refused_clearly(no_dns, items, says):
    assert says in li.problem(items)


def test_every_url_is_checked():
    assert "Camera b" in li.problem([item("a", "https://1.1.1.1/a.m3u8"), item("b", "http://169.254.169.254/latest")])


def test_rtmp_output_has_one_input(no_dns):
    assert "HLS output" in li.apply({"inputs": [item("a"), item("b")], "output_type": "RTMP"})


# ----------------------------------------------------------------------- the playlist ---
class Memory(Sink):
    def __init__(self):
        self.files, self.deleted = {}, []

    def put_file(self, name, path):
        self.files[name] = open(path, "rb").read()

    def put_bytes(self, name, data):
        self.files[name] = data.decode()

    def delete(self, name):
        self.deleted.append(name)


def _write(folder, first, count, end=False, ext="ts", init=None, duration=4):
    os.makedirs(folder, exist_ok=True)
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{duration}", f"#EXT-X-MEDIA-SEQUENCE:{first}"]
    if init:
        lines.append(f'#EXT-X-MAP:URI="{init}"')
        open(os.path.join(folder, init), "w").write(folder)
    for n in range(first, first + count):
        name = f"seg_a_{n:05d}.{ext}"
        lines += [f"#EXTINF:{duration}.000000,", name]
        path = os.path.join(folder, name)
        if name not in _write.done.setdefault(folder, set()):
            open(path, "w").write(f"{os.path.basename(folder)} {n}")
            _write.done[folder].add(name)
    open(os.path.join(folder, "live_a.m3u8"), "w").write("\n".join(lines + (["#EXT-X-ENDLIST"] if end else [])) + "\n")


_write.done = {}


def test_one_playlist_over_several_runs(tmp_path):
    one, two, three = (str(tmp_path / x) for x in ("one", "two", "three"))
    sink = Memory()
    pub = LivePublisher(one, sink)
    _write(one, 1, 4)
    pub.scan_once()
    before = sink.files["live_a.m3u8"]
    assert "DISCONTINUITY" not in before
    pub.keep_open = True
    _write(one, 1, 5, end=True)                                    # the old run ends with a last segment
    pub.scan_once()
    assert "ENDLIST" not in sink.files["live_a.m3u8"]
    _write(two, 1, 2, duration=6)
    pub.hand_over(1000, two, 4, ["live_a"], skip=1)
    pub.keep_open = False
    pub.scan_once()
    text = sink.files["live_a.m3u8"].splitlines()
    assert [x for x in text if x.endswith(".ts")] == [f"seg_a_{n:05d}.ts" for n in (3, 4, 5, 6)]
    assert sink.files["seg_a_00006.ts"] == b"two 2"                # the overlapping first one is left out
    assert text[text.index("seg_a_00005.ts") + 1] == "#EXT-X-DISCONTINUITY"
    assert "#EXT-X-MEDIA-SEQUENCE:3" in text and "#EXT-X-DISCONTINUITY-SEQUENCE:0" in text
    assert "#EXT-X-TARGETDURATION:6" in text
    _write(three, 1, 1)
    pub.hand_over(2000, three, 4, ["live_a"])
    pub.scan_once()
    _write(three, 1, 5)
    pub.scan_once()
    text = sink.files["live_a.m3u8"].splitlines()
    assert [x for x in text if x.endswith(".ts")] == [f"seg_a_{n:05d}.ts" for n in (8, 9, 10, 11)]
    assert "#EXT-X-DISCONTINUITY" not in text and "#EXT-X-DISCONTINUITY-SEQUENCE:2" in text
    assert "#EXT-X-TARGETDURATION:6" in text                       # it never shrinks
    assert set(sink.deleted) >= {"seg_a_00003.ts", "seg_a_00005.ts"} and not set(sink.deleted) & {"seg_a_00008.ts"}
    _write(three, 1, 5, end=True)
    pub.scan_once()
    assert sink.files["live_a.m3u8"].rstrip().endswith("#EXT-X-ENDLIST")


def test_fmp4_runs_keep_their_own_init_segment(tmp_path):
    one, two = str(tmp_path / "one"), str(tmp_path / "two")
    sink = Memory()
    pub = LivePublisher(one, sink)
    _write(one, 1, 3, ext="m4s", init="init_a.mp4")
    pub.scan_once()
    _write(two, 1, 1, ext="m4s", init="init_a.mp4")
    pub.hand_over(1000, two, 3, ["live_a"])
    pub.scan_once()
    text = sink.files["live_a.m3u8"]
    assert text.index('URI="init_a.mp4"') < text.index("seg_a_00002") < text.index('URI="init_a_r1000.mp4"') < text.index("seg_a_00004")
    assert sink.files["init_a.mp4"].endswith(b"one") and sink.files["init_a_r1000.mp4"].endswith(b"two")
    _write(two, 1, 4, ext="m4s", init="init_a.mp4")
    pub.scan_once()
    text = sink.files["live_a.m3u8"]
    assert text.count("#EXT-X-MAP") == 1 and "init_a_r1000.mp4" in text


# -------------------------------------------------------------------------- ad breaks ---
def test_a_switch_ends_the_break_and_keeps_the_schedule():
    e = CueEngine({"input": "passthrough", "insertion": {"enabled": True, "interval": 200, "duration": 10, "first_offset": 100}})
    for n in range(4):
        e.tags("v", {"pts": (1000 + n * 10) * HZ, "duration": 10})
    e.manual_out(None)
    assert "#EXT-X-CUE-OUT" in " ".join(e.tags("v", {"pts": 1040 * HZ, "duration": 10}))
    new = RunCues(e, 1000)
    new.add_input_cue("out", 6 * HZ, duration=4.0)                 # read while the old input is on air
    assert new.cut_points() == [6 * HZ, 10 * HZ] and e.cut_points() == []
    first = e.tags("v", {"pts": 2 * HZ, "duration": 4, "joined": True, "run": 1000})
    assert "#EXT-X-CUE-IN" in first and not any("CUE-OUT" in x for x in first)
    assert any("CUE-OUT" in x for x in e.tags("v", {"pts": 6 * HZ, "duration": 4, "run": 1000}))
    assert "#EXT-X-CUE-IN" in e.tags("v", {"pts": 10 * HZ, "duration": 4, "run": 1000})
    # The scheduled break was due 50 s after the moment of the switch, and still is.
    due = [t for t in range(14, 70, 4) if any("CUE-OUT:" in x for x in e.tags("v", {"pts": t * HZ, "duration": 4, "run": 1000}))]
    assert due == [54] or due == [50]


# -------------------------------------------------------------------------- real ones ---
@pytest.fixture(scope="module")
def origin(tmp_path_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is not installed")
    o = Origin(tmp_path_factory.mktemp("cameras"))
    o.add("red")
    o.add("blue", size="180x320", rate="30000/1001", sound=False, clock=5000)
    o.add("green", size="640x360", rate="50", clock=90)
    yield o
    o.close()


class Channel:
    def __init__(self, tmp_path, inputs, **extra):
        import live_transcoder as lt
        self.lt, self.out, self.ended, self.states = lt, tmp_path / "out", threading.Event(), []
        ladder = [{"name": n, "width": w, "height": h, "resolution": r, "framerate": "source", "video_bitrate": 200000,
                   "video_codec": "libx264", "video_format": "yuv420p"}
                  for n, w, h, r in (("180p", 320, 180, "source"), ("90p", 160, 90, "160x90"))]
        self.id = f"sw-{tmp_path.name}"
        cfg = {"channel_id": self.id, "name": "switch", "output_type": "HLS", "output_destination": "LOCAL",
               "local_path": str(self.out), "segment_length": 2, "hls_list_size": 60, "preset": "ultrafast",
               "variants": ladder, "inputs": inputs, "default_input": inputs[0]["id"], "input_url": inputs[0]["url"],
               "input_type": inputs[0]["type"], **extra}
        self.result = lt.start_live_channel(cfg, self._state)
        assert self.result["success"], self.result

    def _state(self, _id, status, _pid, error=None):
        self.states.append((status, error))
        if status != "RUNNING":
            self.ended.set()

    def wait(self, check, seconds=25):
        end = time.time() + seconds
        while not check():
            assert time.time() < end, (self.lt.live_inputs_status(self.id), self.states)
            time.sleep(0.1)

    def segments(self, name="180p"):
        try:
            return [x for x in (self.out / f"live_{name}.m3u8").read_text().splitlines() if x.endswith(".ts")]
        except OSError:
            return []

    def more(self, count=2):
        have = len(self.segments())
        self.wait(lambda: len(self.segments()) >= have + count)

    def switch(self, to, seconds=25):
        import live_switch
        r = live_switch.request(self.id, to)
        assert r["success"], r
        self.wait(lambda: self.lt.live_inputs_status(self.id)["switching"] is None, seconds)
        return self.lt.live_inputs_status(self.id)

    def stop(self):
        self.lt.stop_live_channel(self.id)

    def pictures(self, name="180p"):
        """[(colour of the middle, colour at the left edge)] of every frame that was published."""
        data = b"".join((self.out / x).read_bytes() for x in self.segments(name))
        w, h = (320, 180) if name == "180p" else (160, 90)
        raw = subprocess.run(["ffmpeg", "-v", "quiet", "-i", "pipe:0", "-map", "0:v", "-fps_mode", "passthrough", "-vf",
                              f"scale={w}:{h},format=rgb24,split[a][b];[a]crop=2:2:{w // 2}:{h // 2}[m];[b]crop=2:2:4:{h // 2}[l];"
                              "[m][l]hstack,scale=2:1:flags=neighbor", "-f", "rawvideo", "-"],
                             input=data, capture_output=True).stdout

        def colour(px):
            known = {"red": (253, 0, 0), "blue": (0, 0, 254), "green": (0, 127, 0), "black": (0, 0, 0)}
            return min(known, key=lambda k: sum(abs(a - b) for a, b in zip(known[k], px)))
        return [(colour(raw[i:i + 3]), colour(raw[i + 3:i + 6])) for i in range(0, len(raw), 6)]


def _use(env, tmp_path):
    env(TRANSCODER_ENV="dev", DB_ENGINE="sqlite", INPUT_ALLOW_PRIVATE_HOSTS="true", INPUT_ALLOW_LOCAL_FILES="true",
        LOCAL_OUTPUT_ENABLED="true", TRANSCODER_OUTPUT_ROOT=str(tmp_path), TRANSCODER_WORK_DIR=str(tmp_path / "work"))


def _runs(values):
    out = []
    for v in values:
        if not out or out[-1][0] != v:
            out.append([v, 0])
        out[-1][1] += 1
    return out


@needs_ffmpeg
def test_switching_between_live_inputs(env, tmp_path, origin):
    _use(env, tmp_path)
    c = Channel(tmp_path, [item("r", origin.url("red")), item("b", origin.url("blue")), item("g", origin.url("green")),
                           item("x", origin.url("gone"), name="Dead")])
    try:
        c.wait(lambda: len(c.segments()) >= 2)
        started = time.time()
        assert c.switch("b")["active"] == "b"
        took = time.time() - started
        c.more(3)
        dead = c.switch("x")                                        # nothing there: blue stays on air
        assert dead["active"] == "b" and dead["error"]["input"] == "x"
        c.more(1)
        assert c.switch("g")["active"] == "g"
        c.more(2)
        lengths = [float(x) for x in re.findall(r"#EXTINF:([\d.]+)", (c.out / "live_180p.m3u8").read_text())]
        on_air = time.time() - started
    finally:
        c.stop()
    assert took < 12
    for name in ("180p", "90p"):
        seen = _runs(m for m, _ in c.pictures(name))
        assert [x for x, _ in seen] == ["red", "blue", "green"], seen                 # never black, never mixed
    # A portrait camera gets borders: the output keeps its shape.
    assert {left for m, left in c.pictures() if m == "blue"} == {"black"}
    playlist = (c.out / "live_180p.m3u8").read_text()
    assert (c.out / "live_90p.m3u8").read_text() == playlist.replace("180p", "90p")
    assert playlist.count("#EXT-X-DISCONTINUITY\n") - playlist.split("#EXTINF")[0].count("#EXT-X-DISCONTINUITY\n") == 2
    assert playlist.count("ENDLIST") == 1 and playlist.rstrip().endswith("ENDLIST")
    names = c.segments()
    assert names == [f"seg_180p_{n:05d}.ts" for n in range(1, len(names) + 1)]
    # Time on air and time in the playlist agree: viewers do not fall behind with every switch.
    assert abs(sum(lengths) - on_air - 5) < 6
    # An input without sound has silence, in the output's own format.
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height,r_frame_rate,sample_rate,channels",
                            "-of", "csv=p=0", str(c.out / names[-5])], capture_output=True, text=True).stdout
    assert "video,320,180,25/1" in probe and "audio,48000,1" in probe
    assert not list((tmp_path / "work").glob("live_*"))


@needs_ffmpeg
def test_overlays_ad_breaks_and_subtitles_across_a_switch(env, tmp_path):
    _use(env, tmp_path)
    o = Origin(tmp_path / "cams")
    try:
        o.add("red", clock=300, tags={12: ["#EXT-X-CUE-OUT:60.000"]})
        o.add("green", clock=7000, tags={17: ["#EXT-X-CUE-OUT:4.000"], 19: ["#EXT-X-CUE-IN"]})
        c = Channel(tmp_path, [item("r", o.url("red", "master")), item("g", o.url("green", "master"))],
                    ad_markers={"input": "passthrough"}, subtitles={"mode": "input", "language": "en"},
                    overlays=[{"id": "q", "type": "logo", "asset_id": None, "all_time": True, "start": None, "end": None,
                               "options": {"corner": "top_left", "size": 0.4}}])
        try:
            text = lambda: (c.out / "live_180p.m3u8").read_text() if c.segments() else ""  # noqa: E731
            c.wait(lambda: "CUE-OUT:60" in text())
            c.switch("g")
            c.wait(lambda: "CUE-OUT:4.000" in text() and "CUE-IN" in text().split("CUE-OUT:4.000")[1])
            c.more(1)
        finally:
            c.stop()
        lines = text().splitlines()
        join = [i for i, x in enumerate(lines) if x == "#EXT-X-DISCONTINUITY"][-1]
        assert "#EXT-X-CUE-IN" in lines[join:join + 4]               # the red break ends where red ends
        assert [x for x in lines if x.startswith("#EXT-X-CUE-OUT:")] == ["#EXT-X-CUE-OUT:60.000", "#EXT-X-CUE-OUT:4.000"]
        # Subtitles name the picture they belong to, on both sides of the join.
        subs = (c.out / "live_sub.m3u8").read_text().splitlines()
        assert [x for x in subs if x.startswith("#EXTINF")] == [x for x in lines if x.startswith("#EXTINF")]
        shown = {"red": 0, "green": 0}
        vtts, segs = [x for x in subs if x.endswith(".vtt")], c.segments()
        cut = sum(x.startswith("#EXTINF") for x in lines[:join])
        for n, (v, t) in enumerate(zip(vtts, segs)):
            zero, cues = ls.parse_vtt((c.out / v).read_text())
            first = ts_pts.first_pts(str(c.out / t))
            for a, _b, _s, words in cues:
                assert words.split()[0] == ("red" if n < cut else "green"), (n, cut, words)
                shown[words.split()[0]] += 1
                assert -2.5 * HZ < zero + a * HZ - first < 2.5 * HZ
        assert shown["red"] >= 3 and shown["green"] >= 3, shown
        # The logo is there on every frame of the new input from its first one.
        last = str(c.out / segs[cut])
        px = subprocess.run(["ffmpeg", "-v", "quiet", "-i", last, "-vf", "crop=120:70:0:0,format=gray", "-f", "rawvideo", "-"],
                            capture_output=True).stdout
        frames = [px[i:i + 8400] for i in range(0, len(px), 8400)]
        assert len(frames) > 20 and all(max(f) - min(f) > 60 for f in frames)
    finally:
        o.close()


@needs_ffmpeg
def test_the_next_input_takes_over_when_one_fails(env, tmp_path):
    _use(env, tmp_path)
    clip = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=320x180:r=25", "-f", "lavfi", "-i", "sine",
                    "-t", "7", "-shortest", str(clip)], check=True)
    o = Origin(tmp_path / "cams")
    try:
        o.add("green")
        c = Channel(tmp_path, [item("f", str(clip), "FILE"), item("x", o.url("gone"), name="Dead"), item("g", o.url("green"))],
                    auto_switch=True)
        try:
            c.wait(lambda: c.lt.live_inputs_status(c.id)["active"] == "g", 40)   # the clip ends, Dead is tried, then green
            c.more(2)
        finally:
            c.stop()
        assert [x for x, _ in _runs(m for m, _ in c.pictures())] == ["blue", "green"]
        assert (c.out / "live_180p.m3u8").read_text().count("ENDLIST") == 1
        assert not c.ended.is_set()                                                 # it never went off air
    finally:
        o.close()


@needs_ffmpeg
def test_an_input_that_goes_silent_is_replaced(env, tmp_path, origin, monkeypatch):
    import live_transcoder as lt
    _use(env, tmp_path)
    monkeypatch.setattr(lt, "STALL_SECONDS", 3)                    # 10 s with these 2 s segments
    c = Channel(tmp_path, [item("r", origin.url("red")), item("g", origin.url("green"))], auto_switch=True)
    try:
        c.wait(lambda: len(c.segments()) >= 2)
        lt._live_channels[c.id]["process"].send_signal(signal.SIGSTOP)      # alive, and doing nothing
        c.wait(lambda: lt.live_inputs_status(c.id)["active"] == "g", 40)
        c.more(1)
    finally:
        c.stop()
    assert not c.ended.is_set()


@needs_ffmpeg
def test_stop_and_cancel_during_a_switch(env, tmp_path, origin):
    import live_switch
    _use(env, tmp_path)
    c = Channel(tmp_path, [item("r", origin.url("red")), item("g", origin.url("green"))])
    c.wait(lambda: len(c.segments()) >= 1)
    assert live_switch.request(c.id, "g")["success"]
    assert live_switch.request(c.id, "g")["code"] == 409              # one at a time
    assert live_switch.cancel(c.id)["success"]
    c.wait(lambda: c.lt.live_inputs_status(c.id)["switching"] is None)
    assert c.lt.live_inputs_status(c.id)["active"] == "r" and c.lt.live_inputs_status(c.id)["error"] is None
    assert live_switch.request(c.id, "g")["success"]
    time.sleep(1.5)
    c.stop()
    time.sleep(1)
    assert subprocess.run(["pgrep", "-f", str(tmp_path / "work")], capture_output=True).returncode == 1     # no FFmpeg left
    assert not list((tmp_path / "work").glob("live_*"))


@needs_ffmpeg
def test_check_shows_what_an_input_is(env, tmp_path, origin):
    _use(env, tmp_path)
    r = li.check(origin.url("green"), "HLS")
    assert r["ok"] and (r["width"], r["height"], r["fps"], r["has_audio"]) == (640, 360, 50.0, True)
    assert r["image"].startswith("data:image/jpeg;base64,/9j/")
    assert li.check(origin.url("blue"), "HLS")["has_audio"] is False
    bad = li.check(origin.url("gone"), "HLS")
    assert not bad["ok"] and bad["message"]
