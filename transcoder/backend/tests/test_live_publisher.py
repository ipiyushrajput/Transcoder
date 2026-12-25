"""The live publisher: staging dir -> destination, segments before playlists, tags kept on
their segments across the sliding window, retries, window trimming, and a real FFmpeg run."""
import os
import shutil
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import live_publisher as lp  # noqa: E402
import ts_pts  # noqa: E402


class MemSink(lp.Sink):
    label = "memory"

    def __init__(self, fail=None):
        self.files, self.events, self.deleted = {}, [], []
        self.fail = fail or set()

    def put_file(self, name, path):
        if name in self.fail:
            raise IOError("boom")
        with open(path, "rb") as f:
            self.files[name] = f.read()
        self.events.append(name)

    def put_bytes(self, name, data):
        if name in self.fail:
            raise IOError("boom")
        self.files[name] = data
        self.events.append(name)

    def delete(self, name):
        self.deleted.append(name)


def _playlist(seq, names, dur=4.0):
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:4", f"#EXT-X-MEDIA-SEQUENCE:{seq}"]
    for n in names:
        lines += [f"#EXTINF:{dur:.6f},", n]
    return "\n".join(lines) + "\n"


def _write(d, name, data):
    with open(os.path.join(d, name), "w" if isinstance(data, str) else "wb") as f:
        f.write(data)
    # mtime_ns resolution: make each rewrite distinguishable
    st = os.stat(os.path.join(d, name))
    os.utime(os.path.join(d, name), ns=(st.st_atime_ns, st.st_mtime_ns + int(time.time_ns() % 1000) + 1))


MASTER = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=640x360\nlive_360p.m3u8\n"


def test_parse_keeps_ffmpeg_segment_tags_and_sequence():
    text = ("#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:7\n#EXT-X-PROGRAM-DATE-TIME:2026-12-17T06:14:40.680Z\n"
            "#EXTINF:6.000,\na.ts\n#EXT-X-DISCONTINUITY\n#EXTINF:2.18,\nb.ts\n#EXT-X-ENDLIST\n")
    header, segs, trailer = lp.parse_media_playlist(text)
    assert header == ["#EXTM3U", "#EXT-X-MEDIA-SEQUENCE:7"]
    assert [(s.uri, s.duration, s.seq) for s in segs] == [("a.ts", 6.0, 7), ("b.ts", 2.18, 8)]
    assert segs[0].pre == ["#EXT-X-PROGRAM-DATE-TIME:2026-12-17T06:14:40.680Z"]
    assert segs[1].pre == ["#EXT-X-DISCONTINUITY"]
    assert trailer == ["#EXT-X-ENDLIST"]


def test_segments_go_before_their_playlist_and_master_after_a_variant(tmp_path):
    d = str(tmp_path)
    _write(d, "live.m3u8", MASTER)
    _write(d, "s1.ts", b"one")
    _write(d, "live_360p.m3u8", _playlist(1, ["s1.ts"]))
    sink = MemSink()
    pub = lp.LivePublisher(d, sink)
    pub.scan_once()
    assert sink.events == ["s1.ts", "live_360p.m3u8", "live.m3u8"]
    assert not os.path.exists(os.path.join(d, "s1.ts"))           # removed once sent
    _write(d, "s2.ts", b"two")
    _write(d, "live_360p.m3u8", _playlist(1, ["s1.ts", "s2.ts"]))
    pub.scan_once()
    assert sink.events[3:] == ["s2.ts", "live_360p.m3u8"]          # master not resent
    assert sink.files["live_360p.m3u8"].decode().count("#EXTINF") == 2


class Tagger:
    def __init__(self):
        self.calls = []

    def tags(self, variant, info):
        self.calls.append(info["uri"])
        return ["#EXT-X-CUE-OUT:DURATION=8.000"] if info["uri"] == "s2.ts" else []


def test_tags_are_decided_once_and_stay_on_their_segment_as_the_window_slides(tmp_path):
    d = str(tmp_path)
    tagger = Tagger()
    pub = lp.LivePublisher(d, MemSink(), tagger=tagger)
    for i in range(1, 5):
        _write(d, f"s{i}.ts", b"x")
        names = [f"s{j}.ts" for j in range(max(1, i - 2), i + 1)]
        _write(d, "live_a.m3u8", _playlist(max(1, i - 2), names))
        pub.scan_once()
    assert tagger.calls == ["s1.ts", "s2.ts", "s3.ts", "s4.ts"]
    text = pub.sink.files["live_a.m3u8"].decode()
    assert "#EXT-X-CUE-OUT:DURATION=8.000\n#EXTINF:4.000000,\ns2.ts" in text


def test_a_failed_segment_is_retried_and_its_playlist_waits(tmp_path):
    d = str(tmp_path)
    _write(d, "s1.ts", b"x")
    _write(d, "live_a.m3u8", _playlist(1, ["s1.ts"]))
    sink = MemSink(fail={"s1.ts"})
    pub = lp.LivePublisher(d, sink, retries=1)
    pub.scan_once()
    assert "live_a.m3u8" not in sink.files and os.path.exists(os.path.join(d, "s1.ts"))
    assert pub.failed == 1
    sink.fail.clear()
    pub.scan_once()                      # same playlist version: retried anyway
    assert sink.events == ["s1.ts", "live_a.m3u8"]


def test_segments_that_left_the_window_are_forgotten_and_deleted_at_the_sink(tmp_path):
    d = str(tmp_path)
    sink = MemSink()
    pub = lp.LivePublisher(d, sink, window_grace=1)
    for i in range(1, 8):
        _write(d, f"s{i}.ts", b"x")
        names = [f"s{j}.ts" for j in range(max(1, i - 2), i + 1)]
        _write(d, "live_a.m3u8", _playlist(max(1, i - 2), names))
        pub.scan_once()
    assert sink.deleted[:3] == ["s1.ts", "s2.ts", "s3.ts"]
    assert len(pub._published["live_a"]) <= 4


def test_local_sink_refuses_paths_outside_its_folder(tmp_path):
    sink = lp.LocalSink(str(tmp_path / "out"))
    with pytest.raises(IOError):
        sink.put_bytes("../escape.m3u8", b"x")
    sink.put_bytes("a/b.m3u8", b"ok")
    assert (tmp_path / "out" / "a" / "b.m3u8").read_bytes() == b"ok"


def test_mediapackage_sink_puts_with_digest_auth(monkeypatch):
    calls = []

    class Resp:
        status_code = 201

    sink = lp.MediaPackageSink("https://mp.example.com/in/v2/1/2", "user", "pw")
    monkeypatch.setattr(sink.session, "put", lambda url, **kw: calls.append((url, kw)) or Resp())
    sink.put_bytes("channel.m3u8", b"#EXTM3U")
    url, kw = calls[0]
    assert url == "https://mp.example.com/in/v2/1/2/channel.m3u8"
    assert kw["headers"]["Content-Type"] == "application/vnd.apple.mpegurl"
    assert kw["auth"].username == "user"


def test_mediapackage_sink_raises_on_http_error(monkeypatch):
    class Resp:
        status_code = 403

    sink = lp.MediaPackageSink("https://mp.example.com/in/v2/1/2", "u", "p")
    monkeypatch.setattr(sink.session, "put", lambda url, **kw: Resp())
    with pytest.raises(IOError):
        sink.put_bytes("x.ts", b"")


def test_pts_diff_wraps():
    assert ts_pts.pts_diff(10, ts_pts.PTS_WRAP - 10) == 20
    assert ts_pts.pts_diff(ts_pts.PTS_WRAP - 10, 10) == -20


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_real_ffmpeg_output_is_published_with_pts(tmp_path):
    stage, out = tmp_path / "stage", tmp_path / "out"
    stage.mkdir()
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-re", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=25",
           "-t", "5", "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-muxdelay", "0",
           "-f", "hls", "-hls_time", "1", "-hls_list_size", "3", "-hls_flags", "temp_file",
           "-master_pl_name", "live.m3u8", "-var_stream_map", "v:0,name:a",
           "-hls_segment_filename", str(stage / "seg_%v_%05d.ts"), str(stage / "live_%v.m3u8")]
    tagged = []

    class T:
        def tags(self, variant, info):
            tagged.append(info["pts"])
            return []

    pub = lp.LivePublisher(str(stage), lp.LocalSink(str(out)), tagger=T(), poll=0.1,
                           master_name="live.m3u8").start()
    subprocess.run(cmd, check=True, timeout=60)
    pub.stop()
    assert (out / "live.m3u8").exists() and (out / "live_a.m3u8").exists()
    listed = [ln for ln in (out / "live_a.m3u8").read_text().splitlines() if ln.endswith(".ts")]
    assert listed and all((out / n).exists() for n in listed)
    assert tagged and all(p is not None for p in tagged) and tagged == sorted(tagged)
    assert not list(stage.glob("*.ts"))


def test_orphaned_segments_are_swept_after_they_age(tmp_path):
    d = str(tmp_path)
    _write(d, "old.ts", b"x")
    os.utime(os.path.join(d, "old.ts"), (time.time() - 600, time.time() - 600))
    _write(d, "s1.ts", b"x")
    _write(d, "live_a.m3u8", _playlist(1, ["s1.ts"]))
    pub = lp.LivePublisher(d, MemSink(), orphan_age=60)
    pub.scan_once()
    assert not os.path.exists(os.path.join(d, "old.ts")) and pub.dropped == 1
