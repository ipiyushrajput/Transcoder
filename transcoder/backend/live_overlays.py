"""Overlays on a live channel, changed while it runs and without restarting it.

An FFmpeg graph cannot gain filters once it runs, so a channel with overlays starts with a set
of idle stages ("slots"): one that resizes the video, four for corner images, one ticker and one
clock, in every rendition. Slot pictures are files FFmpeg re-reads once a second; timing and
position are expressions sent to it over stdin. One command reaches every rendition (the filter
instances share a name), so all renditions change on the same frame.

Per overlay the controller: draws the art, puts it in a free slot ahead of time, waits until
FFmpeg has surely read it, then sends the expressions with the exact start and end. Clock times
become stream times through FFmpeg's own progress reports (output time against wall time).
"""
import logging
import os
import statistics
import subprocess
import threading
import time
from collections import deque
from typing import Dict, List, Optional

import overlay_art as art
import overlay_assets
import overlay_graph as graph
import overlays

IMAGE_SLOTS = overlays.MAX_IMAGE_LAYERS
TILE = (0.55, 0.5)            # a corner image slot, in frame widths / heights
STRIP_W = 12288               # the ticker text slot, in pixels at 1080 lines
LOAD_AHEAD_S = 60.0
SETTLE_S = 8.0                # a replaced picture is on every frame after this long
NOW_LEAD_S = 1.5              # frames already inside FFmpeg's filters cannot change any more


class LiveOverlays:
    """The overlay slots of one channel and the thread that drives them."""

    def __init__(self, items, rungs: List[dict], probe: dict, work_dir: str, start_time: Optional[float] = None,
                 log=logging.info, fps: float = 25.0):
        self.log = log
        self.fps = float(rungs[0].get("fps") or fps)
        self.dir = os.path.join(work_dir, "overlays")
        os.makedirs(self.dir, exist_ok=True)
        top = max(rungs, key=lambda r: r["height"])
        k = min(1.0, 1920 / top["width"], 1080 / top["height"])
        self.w, self.h = art.even(top["width"] * k), art.even(top["height"] * k)
        self.tile = (art.even(self.w * TILE[0]), art.even(self.h * TILE[1]))
        self.bar_h = art.even(self.h * art.TICKER_H)
        self.strip_w = art.even(STRIP_W * self.h / 1080)
        self.mat = graph.matrix(dict(probe or {}, height=(probe or {}).get("height") or top["height"]))
        self.full_range = top.get("color_range") == "pc"
        self.start_time = start_time          # the input's clock, when the output keeps it (-copyts)
        self._lock = threading.RLock()
        self._items: Dict[str, dict] = {}     # id -> {"item", "state", "slot", "loaded_at", "sent", ...}
        self._slots: Dict[str, Optional[str]] = {s: None for s in self._slot_names()}
        self._stop = threading.Event()
        self._proc: Optional[subprocess.Popen] = None
        self._anchor: deque = deque(maxlen=30)
        self._first_pts: Optional[float] = None
        self._thread: Optional[threading.Thread] = None
        for s in self._slots:
            self._blank(s)
        for it in items or []:
            self._add(it)
        # What is due now goes into its slot before FFmpeg starts: no waiting for a re-read.
        self._load_due(time.time(), settled=True)

    # ------------------------------------------------------------------------ files ---
    @staticmethod
    def _slot_names():
        return ["layout"] + [f"image{i}" for i in range(IMAGE_SLOTS)] + ["ticker", "clock"]

    def _file(self, name: str) -> str:
        return os.path.join(self.dir, name)

    def _put(self, name: str, im) -> None:
        tmp = self._file(f".{name}.new")
        im.save(tmp, "PNG", compress_level=1)
        os.replace(tmp, self._file(name))

    def _put_text(self, name: str, text: str) -> None:
        with open(self._file(f".{name}.new"), "w") as f:
            f.write(text)
        os.replace(self._file(f".{name}.new"), self._file(name))

    def _blank(self, slot: str) -> None:
        from PIL import Image

        def clear(w, h):
            return Image.new("RGBA", (w, h), (0, 0, 0, 0))
        if slot == "layout":
            self._put("bottom.png", Image.new("RGB", (self.w, self.h)))
            self._put("top.png", clear(self.w, self.h))
        elif slot == "ticker":
            self._put("bar.png", clear(self.w, self.bar_h))
            self._put("text.png", clear(self.strip_w, self.bar_h))
        elif slot == "clock":
            self._put("clock.png", clear(*art.CLOCK_PLATE))
            self._put_text("clock.txt", " ")
        else:
            self._put(f"{slot}.png", clear(*self.tile))

    # ----------------------------------------------------------------- command line ---
    def inputs(self) -> List[str]:
        """Input arguments for the slot pictures, in the order chains() expects."""
        out = []
        for name in ["bottom.png", "top.png"] + [f"image{i}.png" for i in range(IMAGE_SLOTS)] + \
                ["bar.png", "text.png", "clock.png"]:
            if self.start_time is not None:
                # The output keeps the input's clock: put the pictures on it too, a little early.
                out += ["-itsoffset", f"{self.start_time - 10:.3f}"]
            out += ["-thread_queue_size", "1", "-f", "image2", "-loop", "1", "-framerate",
                    "2" if name == "clock.png" else "1", "-i", self._file(name)]
        return out

    def chains(self, rungs: List[dict], first_input: int, preview_from: Optional[int] = None) -> List[str]:
        """Graph from [vr{i}] to [v{i}out] for every rung (and [vfinal] for the output preview)."""
        n, k = len(rungs), first_input
        begin = self._from_first_frame()
        names = ["bot", "top"] + [f"g{i}" for i in range(IMAGE_SLOTS)] + ["bar", "txt", "clk"]
        out = []
        for name in names:
            pre = f"[{k}:v]"
            if name == "clk":
                pre += graph.clock_draw(self._file("clock.txt"), reload=True) + ","
            out.append(f"{pre}split={n}" + "".join(f"[{name}r{i}]" for i in range(n)))
            k += 1
        for i, r in enumerate(rungs):
            W, H = r["width"], r["height"]
            frame_fmt, ov, art_fmt = graph.formats(r["pix_fmt"])

            def scaled(name, w, h, fmt=art_fmt):
                out.append(graph.art_chain(f"[{name}r{i}]", f"[{name}s{i}]", w, h, fmt, self.mat, self.full_range,
                                           flags="bilinear"))
                return f"[{name}s{i}]"
            layout_now = {k2: begin.get(tc, graph.IDLE_LAYOUT[k2]) for k2, tc in {
                "w": ("scale@ovsq", "w"), "h": ("scale@ovsq", "h"), "x": ("overlay@ovpk", "x"),
                "y": ("overlay@ovpk", "y"), "bottom": ("overlay@ovbt", "x"),
                "top": ("overlay@ovtp", "x")}.items()}
            out.append(f"[vr{i}]format={frame_fmt}[o0r{i}]")
            out += graph.layout_stage(f"[o0r{i}]", f"[o1r{i}]", scaled("bot", W, H, frame_fmt), scaled("top", W, H),
                                      layout_now, ov, f"r{i}", ("@ovsq", "@ovbt", "@ovpk", "@ovtp"),
                                      endless=True)
            cur = 1

            def add(pad, name):
                nonlocal cur
                x = begin.get((f"overlay@{name}", "x"), graph.HIDDEN)
                y = begin.get((f"overlay@{name}", "y"), "0")
                out.append(graph.image_stage(f"[o{cur}r{i}]", f"[o{cur + 1}r{i}]", pad, x, y, ov, f"@{name}",
                                             endless=True))
                cur += 1
            for j in range(IMAGE_SLOTS):
                add(scaled(f"g{j}", art.even(W * TILE[0]), art.even(H * TILE[1])), f"ovg{j}")
            bh = art.even(H * art.TICKER_H)
            add(scaled("bar", W, bh), "ovbar")
            add(scaled("txt", art.even(self.strip_w * W / self.w), bh), "ovtxt")
            # The clock's size can change: its scale takes commands as well.
            out.append(f"[clkr{i}]scale={art.even(H * 0.225)}:{art.even(H * 0.075)}:flags=bilinear:"
                       f"out_color_matrix={self.mat}{':out_range=full' if self.full_range else ''},"
                       f"scale@ovck=w=iw:h=ih:eval=frame,format={art_fmt}[clks{i}]")
            add(f"[clks{i}]", "ovck")
            if preview_from == i:
                out.append(f"[o{cur}r{i}]split[v{i}out][vfinal]")
            else:
                out.append(f"[o{cur}r{i}]null[v{i}out]")
        return out

    def _from_first_frame(self) -> dict:
        """{(filter, command): value} for all-time overlays already in their slots: they are
        part of the graph, so they show from the very first frame of this run."""
        out = {}
        with self._lock:
            for e in self._items.values():
                e["first"] = bool(e["item"].get("all_time") and e["slot"] and e["state"] not in ("removing", "ended")
                                  and e["item"]["type"] != "clock" and time.time() >= e["loaded_at"] + SETTLE_S)
                if e["first"]:
                    out.update({(t, c): v for t, c, v in self._commands(e, None, None)})
        return out

    # --------------------------------------------------------------------- lifecycle ---
    def spawn(self, cmd: List[str], **kw) -> subprocess.Popen:
        """Start FFmpeg with a command pipe and a progress pipe, and drive this run."""
        r, w = os.pipe()
        try:
            proc = subprocess.Popen(cmd[:1] + ["-progress", f"pipe:{w}", "-stats_period", "1"] + cmd[1:],
                                    stdin=subprocess.PIPE, pass_fds=(w,), **kw)
        except Exception:
            os.close(r)
            raise
        finally:
            os.close(w)
        with self._lock:
            self._proc = proc
            self._anchor.clear()
            self._first_pts = None
            for e in self._items.values():        # a new process: every other slot is idle again
                e["sent"] = (None, None) if e.get("first") else None
                if e.get("first"):
                    e.update(state="armed", run=proc, on_since=None)
        threading.Thread(target=self._read_progress, args=(r, proc), daemon=True, name="overlay-clock").start()
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True, name="overlays")
            self._thread.start()
        return proc

    def stop(self) -> None:
        self._stop.set()
        proc, self._proc = self._proc, None
        try:
            if proc and proc.stdin:
                proc.stdin.close()
        except OSError:
            pass

    def _read_progress(self, fd: int, proc) -> None:
        frame, base = 0, 0.0 if self.start_time is None else None
        with os.fdopen(fd, "r", errors="replace") as f:
            for line in f:
                key, _, value = line.strip().partition("=")
                if key == "frame" and value.isdigit():
                    frame = int(value)
                if key != "out_time_us":
                    continue
                try:
                    out = int(value) / 1e6
                except ValueError:
                    continue                      # N/A before the first packet
                if base is None:
                    # With -copyts FFmpeg reports time since its first report. The first
                    # segment's own timestamp plus the frames written since gives the real one.
                    if self._first_pts is None:
                        continue
                    base = self._first_pts + frame / self.fps - out
                with self._lock:
                    if self._proc is proc:
                        self._anchor.append(time.time() - out - base)

    def segment(self, info: dict) -> None:
        """Told of every published segment: the first one's timestamp ties stream time down."""
        if self._first_pts is None and info.get("pts") is not None:
            self._first_pts = info["pts"] / 90000

    def anchor(self) -> Optional[float]:
        """Wall time of stream time 0, or None until FFmpeg has produced output."""
        with self._lock:
            return statistics.median(self._anchor) if len(self._anchor) >= 3 else None

    # ------------------------------------------------------------------------ overlays ---
    def _add(self, item: dict) -> None:
        self._items[item["id"]] = {"item": item, "state": "scheduled", "slot": None, "loaded_at": None, "sent": None}

    def items(self) -> List[dict]:
        with self._lock:
            return [e["item"] for e in self._items.values() if e["state"] != "removing"]

    def update(self, items: List[dict]) -> None:
        """Make this the channel's list. A changed picture or option is a new overlay; changed
        times move the existing one."""
        with self._lock:
            new = {it["id"]: it for it in items}
            for oid, e in list(self._items.items()):
                it = new.get(oid)
                same = it is not None and all(it.get(k) == e["item"].get(k) for k in ("type", "asset_id", "options"))
                if same:
                    if it != e["item"]:
                        e["item"], e["sent"] = it, None
                        if e["state"] in ("ended", "removing"):
                            self._release(e)
                            e.update(state="scheduled", loaded_at=None)
                    continue
                if e["slot"] is None:
                    del self._items[oid]
                else:
                    # Shown or about to be: let it leave the picture, then free its slot.
                    del self._items[oid]
                    e["state"], e["remove_at"] = "removing", None
                    self._items[f"{oid}~{time.time():.3f}"] = e
            for oid, it in new.items():
                if oid not in self._items:
                    self._add(it)

    def _release(self, e: dict) -> None:
        if e["slot"]:
            slot, e["slot"] = e["slot"], None
            self._slots[slot] = None
            self._blank(slot)

    def _free_slot(self, overlay_type: str) -> Optional[str]:
        ln = overlays.lane(overlay_type)
        want = [s for s in self._slots if s.startswith("image")] if ln == "image" else [ln]
        return next((s for s in want if self._slots[s] is None), None)

    def _load_due(self, now: float, settled: bool = False) -> None:
        for e in sorted(self._items.values(), key=lambda e: overlays.window(e["item"], "live")[0] or 0):
            if e["state"] != "scheduled" or e["loaded_at"] is not None:
                continue
            start, end = overlays.window(e["item"], "live")
            if end is not None and end <= now:
                e["state"] = "ended"
                continue
            if start is not None and start - now > LOAD_AHEAD_S:
                continue
            slot = self._free_slot(e["item"]["type"])
            if slot is None:
                continue
            try:
                e["geo"] = self._draw(e["item"], slot)
            except Exception as err:
                self.log(f"Overlay {overlays.TYPES[e['item']['type']]['label']} cannot be shown: {err}")
                e.update(state="failed", error=str(err))
                self._blank(slot)
                continue
            self._slots[slot] = e["item"]["id"]
            e.update(slot=slot, loaded_at=now - SETTLE_S if settled else now)

    def _draw(self, item: dict, slot: str) -> dict:
        """Put the overlay's pictures in the slot; returns what its expressions need."""
        from PIL import Image
        picture = art.load(overlay_assets.art_for(item))
        ln = overlays.lane(item["type"])
        o = overlays.options_of(item)
        if ln == "layout":
            bottom, top = art.layout_planes(item["type"], picture, self.w, self.h)
            self._put("bottom.png", bottom)
            self._put("top.png", top or Image.new("RGBA", (self.w, self.h), (0, 0, 0, 0)))
            return {}
        if ln == "ticker":
            bar, strip = art.ticker_images(item, picture, self.w, self.h, max_width=self.strip_w)
            full = Image.new("RGBA", (self.strip_w, self.bar_h), (255, 255, 255, 0))
            full.paste(strip, (0, 0))
            self._put("bar.png", bar)
            self._put("text.png", full)
            return {"text_w": strip.width / self.w, "speed": float(o["speed"]) * self.h / 1080 / self.w}
        if ln == "clock":
            self._put("clock.png", art.clock_plate(picture))
            x, y, bw, bh = art.clock_box(item, self.w, self.h)
            return {"x": x / self.w, "y": y / self.h, "k": bh / (self.h * 0.075), "corner": o["corner"]}
        im, x, y, corner = art.image_layer(item, picture, self.w, self.h)
        tw, th = self.tile
        tx = self.w - tw if corner.endswith("right") else 0
        ty = 0 if corner.startswith("top") else self.h - th
        tile = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
        tile.paste(im, (max(0, x - tx), max(0, y - ty)))
        self._put(f"{slot}.png", tile)
        return {"corner": corner}

    # ------------------------------------------------------------------------- driving ---
    def _run(self) -> None:
        while not self._stop.wait(0.5):
            try:
                self.tick()
            except Exception as e:
                logging.exception(f"Live overlays: {e}")

    def tick(self, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            zero = self.anchor()
            for oid, e in list(self._items.items()):
                if e["state"] == "removing":
                    if e["slot"] is None or zero is None and e["sent"] is None:
                        self._release(e)
                        del self._items[oid]
                    elif zero is None:
                        continue
                    elif e.get("remove_at") is None:
                        a, b = e["sent"] or (None, None)
                        t = now - zero
                        if e["sent"] is None or (a is not None and a > t + NOW_LEAD_S):
                            self._hide(e)
                            e["remove_at"] = now + 2
                        else:
                            self._show(e, a, t + NOW_LEAD_S + overlays.RAMP)
                            e["remove_at"] = now + NOW_LEAD_S + overlays.RAMP + 2
                    elif now >= e["remove_at"]:
                        self._release(e)
                        del self._items[oid]
                    continue
                start, end = overlays.window(e["item"], "live")
                if end is not None and now > end + 2 and e["state"] != "ended":
                    e["state"] = "ended"
                    self._release(e)
            self._load_due(now)
            if zero is None:
                return
            t = now - zero
            for e in self._items.values():
                if e["state"] in ("removing", "ended", "failed") or e["loaded_at"] is None or \
                        now < e["loaded_at"] + SETTLE_S:
                    continue
                start, end = overlays.window(e["item"], "live")
                a = None if start is None else start - zero
                b = None if end is None else end - zero
                if e["sent"] is None:
                    if a is not None and a < t + NOW_LEAD_S:
                        # Already due (a restart, or the picture came late): bring it in now.
                        # The one that is on screen and only got a new end keeps its start.
                        a = e.get("on_since") if e["state"] == "on_air" and e.get("run") is self._proc else t + NOW_LEAD_S
                    elif a is None and e.get("run") is not self._proc and e["item"]["type"] in overlays.LAYOUTS:
                        a = t + NOW_LEAD_S
                    self._show(e, a, b)
                    e["on_since"], e["run"] = a, self._proc
                    e["state"] = "armed"
                elif e["state"] == "armed":
                    if e["sent"][0] is None or e["sent"][0] <= t:
                        e["state"] = "on_air"
                    elif start is not None and a > t + 4 and abs(a - e["sent"][0]) > 1.0:
                        self._show(e, a, b)       # the stream drifted against the clock
                        e["on_since"] = a

    def _commands(self, e: dict, a: Optional[float], b: Optional[float]) -> list:
        """[(filter, command, value)] that show the overlay over stream times [a, b)."""
        it, slot, g = e["item"], e["slot"], e.get("geo") or {}
        ln, o = overlays.lane(it["type"]), overlays.options_of(it)
        cmds = []
        if ln == "layout":
            x = graph.layout_exprs(it["type"], a, b)
            cmds = [("scale@ovsq", "w", x["w"]), ("scale@ovsq", "h", x["h"]), ("overlay@ovpk", "y", x["y"]),
                    ("overlay@ovtp", "x", x["top"]), ("overlay@ovpk", "x", x["x"]),
                    ("overlay@ovbt", "x", x["bottom"])]
        elif ln == "image":
            name = f"overlay@ovg{slot[5:]}"
            right, top = g["corner"].endswith("right"), g["corner"].startswith("top")
            x = graph.corner_x("(main_w-overlay_w)" if right else "0", g["corner"], a, b, o["animation"] != "none")
            cmds = [(name, "y", "0" if top else "main_h-overlay_h"), (name, "x", x)]
        elif ln == "ticker":
            since = a if a is not None else e.get("on_since") or 0.0
            x = graph.ticker_exprs(a, b, g["speed"], g["text_w"], since=since)
            cmds = [("overlay@ovbar", "y", x["y"]), ("overlay@ovtxt", "y", x["y"]), ("overlay@ovbar", "x", x["bar"]),
                    ("overlay@ovtxt", "x", x["x"])]
        else:
            zero = self.anchor() or 0.0
            if o["mode"] == "countdown":
                text = art.clock_text("countdown", (overlays.epoch(o["target"]) or 0) - zero)
            else:
                text = art.clock_text("clock", zero + float(o["tz_offset_minutes"]) * 60)
            self._put_text("clock.txt", text)
            cmds = [("scale@ovck", "w", f"trunc(iw*{g['k']:.4f}/2)*2"), ("scale@ovck", "h", f"trunc(ih*{g['k']:.4f}/2)*2"),
                    ("overlay@ovck", "y", f"main_h*{g['y']:.5f}"),
                    ("overlay@ovck", "x", graph.corner_x(f"(main_w*{g['x']:.5f})", g["corner"], a, b, True))]
        return cmds

    def _show(self, e: dict, a: Optional[float], b: Optional[float]) -> None:
        """Send the overlay's timing to every rendition."""
        it = e["item"]
        for c in self._commands(e, a, b):
            self._send(*c)
        e["sent"] = (a, b)
        when = "now" if a is None else f"at stream time {a:.2f} s"
        self.log(f"Overlay {overlays.TYPES[it['type']]['label']}: shown {when}"
                 + ("" if b is None else f" until {b:.2f} s"))

    def _hide(self, e: dict) -> None:
        ln = overlays.lane(e["item"]["type"])
        for name in {"layout": ("ovtp", "ovbt", "ovpk"), "ticker": ("ovbar", "ovtxt"),
                     "clock": ("ovck",)}.get(ln) or (f"ovg{e['slot'][5:]}",):
            self._send(f"overlay@{name}", "x", graph.HIDDEN)

    def _send(self, target: str, command: str, value: str) -> None:
        """FFmpeg's own keyboard command: C<target> <time> <command> <argument>, -1 = now."""
        if len(value) > 254:
            raise ValueError("overlay expression too long for FFmpeg")
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return
        try:
            proc.stdin.write(f"C{target} -1 {command} {value}\n".encode("ascii"))
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass                                  # it just ended; a relaunch sends everything again

    def status(self) -> dict:
        with self._lock:
            return {"ready": self.anchor() is not None, "lead_s": overlays.LIVE_LEAD_S,
                    "items": [dict(e["item"], state="scheduled" if e["state"] == "armed" else e["state"],
                                   error=e.get("error")) for e in self._items.values() if e["state"] != "removing"]}
