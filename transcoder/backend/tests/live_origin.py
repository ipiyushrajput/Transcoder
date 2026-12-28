"""Test helper: live HLS inputs, each one colour, served as a sliding window in real time."""
import http.server
import os
import subprocess
import threading
import time


class Origin:
    """origin.add("red", ...) -> a live playlist at origin.url("red"); origin.kill("red") stops it."""

    def __init__(self, folder: str, seconds: int = 60):
        self.dir, self.seconds, self.started, self.dead, self.tags = str(folder), seconds, time.time() - 14, set(), {}
        outer = self

        class Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **k):
                super().__init__(*a, directory=outer.dir, **k)

            def log_message(self, *a):
                pass

            def do_GET(self):
                name = self.path.lstrip("/").split("/")[0]
                if name in outer.dead:
                    return self.send_error(503)
                if self.path.endswith("/live.m3u8"):
                    body = outer.playlist(name, "ts").encode()
                elif self.path.endswith("/subs.m3u8"):
                    body = outer.playlist(name, "vtt").encode()
                elif self.path.endswith("/master.m3u8"):
                    body = (f'#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="{name}",LANGUAGE="en",DEFAULT=YES,'
                            'URI="subs.m3u8"\n#EXT-X-STREAM-INF:BANDWIDTH=1,SUBTITLES="s"\nlive.m3u8\n').encode()
                else:
                    return super().do_GET()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.handle_error = lambda *a: None
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def url(self, name: str, playlist: str = "live") -> str:
        return f"http://127.0.0.1:{self.server.server_port}/{name}/{playlist}.m3u8"

    def add(self, colour: str, size: str = "320x180", rate: str = "25", sound: bool = True, clock: float = 0,
            tags=None) -> None:
        d = os.path.join(self.dir, colour)
        os.makedirs(d)
        self.tags[colour] = tags or {}
        audio = ["-f", "lavfi", "-i", "sine=r=48000"] if sound else []
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color={colour}:s={size}:r={rate}", *audio,
                        "-t", str(self.seconds), "-c:v", "libx264", "-preset", "ultrafast", "-force_key_frames",
                        "expr:gte(t,n_forced*2)", "-sc_threshold", "0", "-c:a", "aac", "-output_ts_offset", str(clock),
                        "-f", "segment", "-segment_time", "2", "-segment_format", "mpegts", os.path.join(d, "s%03d.ts")],
                       check=True)
        for n in range(self.seconds // 2):
            a, b = clock + n * 2 + 0.2 + 1.4, clock + n * 2 + 1.8 + 1.4            # 1.4: the TS muxer's offset
            with open(os.path.join(d, f"s{n:03d}.vtt"), "w") as f:
                f.write("WEBVTT\nX-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:0\n\n"
                        f"{int(a // 60):02d}:{a % 60:06.3f} --> {int(b // 60):02d}:{b % 60:06.3f}\n{colour} {n}\n")

    def playlist(self, name: str, ext: str) -> str:
        last = min(self.seconds // 2, int((time.time() - self.started) // 2))
        first = max(0, last - 6)
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2", f"#EXT-X-MEDIA-SEQUENCE:{first}"]
        for n in range(first, last):
            lines += (self.tags[name].get(n, []) if ext == "ts" else []) + ["#EXTINF:2.000,", f"s{n:03d}.{ext}"]
        return "\n".join(lines) + "\n"

    def kill(self, name: str) -> None:
        self.dead.add(name)

    def close(self) -> None:
        self.server.shutdown()
