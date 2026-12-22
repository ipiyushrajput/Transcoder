"""FFmpeg filter graph pieces for overlays, shared by VOD and Live.

The original frame stays the base and every layer is parked just outside the picture until its
window, so frames outside it are untouched, embedded captions stay on their frames, and the
frame count does not change. (Not `enable`: FFmpeg 6.1 evaluates it on the frame overlay has read
ahead, which showed as single wrong frames; x and y are evaluated on the frame being drawn.) VOD writes the timing into the graph. Live starts with idle
stages and sends the same expressions to a running FFmpeg (live_overlays).

A layout (L-band, PIP, ...) is three overlays: the art on black, the shrinking video, then the
band art again on top once the video has settled. So the art is revealed as the video moves.
"""
from typing import List, Optional

import overlays
from overlays import GRAPHIC_RAMP, RAMP

_OVERLAY_FORMAT = {"yuv420p": ("yuv420", "yuva420p"), "yuv420p10le": ("yuv420p10", "yuva420p10le"),
                   "yuv422p": ("yuv422", "yuva422p"), "yuv422p10le": ("yuv422p10", "yuva422p10le"),
                   "yuv444p": ("yuv444", "yuva444p")}


def formats(pix_fmt: str) -> tuple:
    """(frame format, overlay's `format` option, art pixel format) for a rung."""
    if pix_fmt in _OVERLAY_FORMAT:
        return (pix_fmt,) + _OVERLAY_FORMAT[pix_fmt]
    ten = "10" in (pix_fmt or "") or "12" in (pix_fmt or "")
    base = "yuv420p10le" if ten else "yuv420p"
    return (base,) + _OVERLAY_FORMAT[base]


def matrix(probe: dict) -> str:
    """The YUV matrix of the source, so art keeps its colours (`out_color_matrix`)."""
    cs = str((probe or {}).get("color_space") or "unknown").lower()
    if cs == "bt709":
        return "bt709"
    if cs in ("smpte170m", "bt470bg", "fcc", "bt601"):
        return "bt601"
    if cs.startswith("bt2020"):
        return "bt2020"
    return "bt709" if int((probe or {}).get("height") or 720) >= 720 else "bt601"


# --------------------------------------------------------------------- expressions ---
def ease(a: Optional[float], b: Optional[float], ramp: float) -> str:
    """Leaves the smoothstep factor in register 1: 0 -> 1 over [a, a+ramp], 1 -> 0 over
    [b-ramp, b]. None means that side never moves. Short: FFmpeg takes 255 characters."""
    parts = []
    if a is not None:
        parts.append(f"clip((t-({a:.3f}))/{ramp:g},0,1)")
    if b is not None:
        parts.append(f"(1-clip((t-({b:.3f}))/{ramp:g}+1,0,1))")
    if not parts:
        return "st(1,1)"
    return f"st(0,{'*'.join(parts)});st(1,ld(0)*ld(0)*(3-2*ld(0)))"


def gate(a: Optional[float], b: Optional[float], x: str = "0") -> str:
    """`x` inside [a, b), otherwise outside the picture."""
    parts = ([f"gte(t,{a:.3f})"] if a is not None else []) + ([f"lt(t,{b:.3f})"] if b is not None else [])
    return f"if({'*'.join(parts)},{x},main_w)" if parts else x


HIDDEN = "main_w"


def layout_exprs(overlay_type: str, a, b) -> dict:
    fw, fh, fx, fy = overlays.POCKETS[overlay_type]
    e = ease(a, b, RAMP)
    top = gate(None if a is None else a + RAMP, None if b is None else b - RAMP)
    x = gate(a, b, "main_w*%.6f*ld(1)" % fx)
    return {"w": f"{e};floor(iw*(1-{1 - fw:.6f}*ld(1))/2)*2", "h": f"{e};floor(ih*(1-{1 - fh:.6f}*ld(1))/2)*2",
            "x": f"{e};{x}", "y": f"{e};main_h*{fy:.6f}*ld(1)",
            "bottom": gate(a, b), "top": HIDDEN if overlay_type in overlays.ART_BEHIND else top}


def corner_x(x: str, corner: str, a, b, slide: bool) -> str:
    """The x of a corner graphic; with `slide` it comes in from its own side of the frame."""
    if not slide or (a is None and b is None):
        return gate(a, b, x)
    away = f"+(1-ld(1))*(main_w-{x})" if corner.endswith("right") else f"-(1-ld(1))*({x}+overlay_w)"
    return f"{ease(a, b, GRAPHIC_RAMP)};{gate(a, b, x + away)}"


def ticker_exprs(a, b, speed: float, text_w: float, since: Optional[float] = None, on=None) -> dict:
    """speed: frame widths per second; text_w: the text's width in frame widths; since: when
    the crawl began (default: a); on: the window, when it is not the same as the moves."""
    t0 = since if since is not None else (a or 0.0)
    on = on or (a, b)
    crawl = f"main_w*(1-mod((t-({t0:.3f}))*{speed:.6f},{1 + text_w:.6f}))"
    return {"y": f"{ease(a, b, GRAPHIC_RAMP)};main_h-overlay_h*ld(1)", "bar": gate(*on), "x": gate(*on, crawl)}


IDLE_LAYOUT = {"w": "iw", "h": "ih", "x": HIDDEN, "y": "0", "bottom": HIDDEN, "top": HIDDEN}


# -------------------------------------------------------------------------- stages ---
def art_chain(src: str, dst: str, w: int, h: int, fmt: str, mat: str, full_range: bool = False,
              extra: str = "", flags: str = "lanczos") -> str:
    rng = ":out_range=full" if full_range else ""
    return f"{src}scale={w}:{h}:flags={flags}:out_color_matrix={mat}{rng},format={fmt}{extra}{dst}"


def layout_stage(src: str, dst: str, bottom: str, top: Optional[str], ex: dict, ov_fmt: str, p: str,
                 names=("", "", "", ""), endless: bool = False) -> List[str]:
    """bottom/top: pads with the art already at the rung's size and format. `endless`: the art
    is a stream that never ends (not a single picture), so the output must end with the video."""
    ov_fmt += ":shortest=1" if endless else ""
    sq, bt, pk, tp = names
    out = [f"{src}split[{p}m][{p}s]",
           f"[{p}s]scale{sq}=w='{ex['w']}':h='{ex['h']}':eval=frame:flags=bicubic,setsar=1[{p}q]",
           f"[{p}m]{bottom}overlay{bt}=x='{ex['bottom']}':y=0:eval=frame:format={ov_fmt}[{p}x]"]
    end = f"[{p}y]" if top else dst
    out.append(f"[{p}x][{p}q]overlay{pk}=x='{ex['x']}':y='{ex['y']}':eval=frame:format={ov_fmt}{end}")
    if top:
        out.append(f"[{p}y]{top}overlay{tp}=x='{ex['top']}':y=0:eval=frame:format={ov_fmt}{dst}")
    return out


def image_stage(src: str, dst: str, art: str, x: str, y: str, ov_fmt: str, name: str = "",
                endless: bool = False) -> str:
    end = ":shortest=1" if endless else ""
    return f"{src}{art}overlay{name}=x='{x}':y='{y}':eval=frame:format={ov_fmt}{end}{dst}"


def fade_chain(a, b) -> str:
    """An alpha fade on a still picture (VOD): it has to become a stream of frames first."""
    out = ",loop=loop=-1:size=1:start=0"
    if a is not None and a > 0:
        out += f",fade=t=in:st={a:.3f}:d={GRAPHIC_RAMP}:alpha=1"
    if b is not None and b > GRAPHIC_RAMP:
        out += f",fade=t=out:st={b - GRAPHIC_RAMP:.3f}:d={GRAPHIC_RAMP}:alpha=1"
    return out


def quoted_path(path) -> str:
    return "'" + str(path).replace("\\", "/").replace("'", "").replace(":", "\\:") + "'"


def clock_draw(textfile, reload: bool = False) -> str:
    """The clock's digits, drawn on its plate (overlay_art.CLOCK_PLATE)."""
    from overlay_art import ART
    return (f"drawtext=fontfile={quoted_path(ART / 'fonts' / 'Poppins-700.ttf')}:textfile={quoted_path(textfile)}"
            f":expansion=normal:fontsize=112:fontcolor=white:x=(w-tw)/2:y=(h-th)/2" + (":reload=1" if reload else ""))


# ----------------------------------------------------------------------------- VOD ---
class VodOverlays:
    """The overlays of one VOD job: pictures drawn once, then a graph for every clip."""

    def __init__(self, items: list, rungs: list, probe: dict, work_dir: str, duration: float,
                 full_range: bool = False):
        import os
        import overlay_art as art
        import overlay_assets
        self.items = items
        self.mat = matrix(probe)
        self.full_range = full_range
        self.dir = os.path.join(work_dir, "overlays")
        os.makedirs(self.dir, exist_ok=True)
        # One set of pictures per picture shape, at the largest rung of that shape.
        self.sets = {}
        for r in rungs:
            key = round(r["width"] / r["height"], 2)
            w, h = self.sets.get(key, (0, 0))
            if r["height"] > h:
                self.sets[key] = (r["width"], r["height"])
        self.layers = {}
        for key, (w, h) in self.sets.items():
            w, h = min(w, 3840), min(h, 2160)
            out = []
            for n, it in enumerate(items):
                a, b = overlays.window(it, "vod")
                if b is not None:
                    b = min(b, duration)
                o = overlays.options_of(it)
                picture = art.load(overlay_assets.art_for(it))
                ln = overlays.lane(it["type"])
                L = {"type": it["type"], "lane": ln, "a": a, "b": b, "o": o, "ref": (w, h)}

                def save(name, im):
                    path = os.path.join(self.dir, f"{key}_{n}_{name}.png")
                    im.save(path, "PNG", compress_level=1)
                    return path
                if ln == "layout":
                    bottom, top = art.layout_planes(it["type"], picture, w, h)
                    L["files"] = [save("bottom", bottom)] + ([save("top", top)] if top else [])
                elif ln == "image":
                    im, x, y, corner = art.image_layer(it, picture, w, h)
                    L.update(files=[save("image", im)], box=(x, y, im.width, im.height), corner=corner)
                elif ln == "ticker":
                    bar, strip = art.ticker_images(it, picture, w, h)
                    L.update(files=[save("bar", bar), save("text", strip)], bar_h=bar.height, strip_w=strip.width,
                             speed=float(o["speed"]) * h / 1080 / w)
                else:
                    L.update(files=[save("clock", art.clock_plate(picture))], box=art.clock_box(it, w, h))
                    if o["mode"] == "countdown":
                        target = o["target"] if o["target"] is not None else (b if b is not None else duration)
                        L["clock"] = float(target)
                    else:
                        hh, mm = o["clock_start"].split(":")
                        L["clock"] = int(hh) * 3600.0 + int(mm) * 60.0
                out.append(L)
            self.layers[key] = out

    def visible(self, offset: float, length: float) -> list:
        """Indexes of the overlays seen in the clip at [offset, offset+length)."""
        some = next(iter(self.layers.values()))
        return [n for n, L in enumerate(some)
                if (L["b"] is None or L["b"] > offset) and (L["a"] is None or L["a"] < offset + length)]

    def share(self) -> float:
        """How much of the picture work overlays add (for the CPU budget)."""
        return 0.5 if any(L["lane"] == "layout" for L in next(iter(self.layers.values()))) else 0.2

    def inputs(self, show: list, first_input: int):
        """(ffmpeg input args, {(shape, overlay, file): input index})."""
        args, index = [], {}
        k = first_input
        for key, layers in self.layers.items():
            for n in show:
                for j, path in enumerate(layers[n]["files"]):
                    if layers[n]["lane"] == "clock":
                        args += ["-loop", "1", "-framerate", "5"]
                    args += ["-i", path]
                    index[(key, n, j)] = k
                    k += 1
        return args, index

    def chains(self, rungs: list, show: list, index: dict, offset: float) -> List[str]:
        """Graph from [vr{i}] (the scaled rung) to [vo{i}] for every rung. `offset` is where
        this clip starts on the output timeline: an overlay crossing a join carries on."""
        out = []
        some = next(iter(self.layers.values()))
        order = sorted(show, key=lambda n: some[n]["lane"] != "layout")      # layouts first
        uses = {}
        for i, r in enumerate(rungs):
            uses.setdefault(round(r["width"] / r["height"], 2), []).append(i)
        for (key, n, j), k in index.items():
            on = uses.get(key, [])
            pre = f"[{k}:v]"
            L = self.layers[key][n]
            if L["lane"] == "clock":
                import os
                path = os.path.join(self.dir, f"clock_{key}_{n}_{offset:.3f}.txt")
                from overlay_art import clock_text
                base = L["clock"] - offset if L["o"]["mode"] == "countdown" else L["clock"] + offset
                with open(path, "w") as f:
                    f.write(clock_text(L["o"]["mode"], base))
                pre += clock_draw(path) + ","
            out.append(f"{pre}split={len(on)}" + "".join(f"[i{k}r{i}]" for i in on))
        for i, r in enumerate(rungs):
            key = round(r["width"] / r["height"], 2)
            W, H = r["width"], r["height"]
            frame_fmt, ov_fmt, art_fmt = formats(r["pix_fmt"])
            cur = f"[vf{i}]"
            out.append(f"[vr{i}]format={frame_fmt}{cur}")
            for pos, n in enumerate(order):
                L = self.layers[key][n]
                a = None if L["a"] is None else L["a"] - offset
                b = None if L["b"] is None else L["b"] - offset
                if a is not None and a <= -max(RAMP, GRAPHIC_RAMP):
                    a_move = None                       # already on screen when the clip starts
                else:
                    a_move = a
                p = f"r{i}n{n}"
                dst = f"[vo{i}]" if pos == len(order) - 1 else f"[{p}o]"
                rw, rh = L["ref"]

                def pad(j):
                    return f"[i{index[(key, n, j)]}r{i}]"

                def scaled(j, w, h, name, fmt, extra="", flags="lanczos"):
                    out.append(art_chain(pad(j), f"[{p}{name}]", w, h, fmt, self.mat, self.full_range, extra, flags))
                    return f"[{p}{name}]"
                if L["lane"] == "layout":
                    bottom = scaled(0, W, H, "a", frame_fmt)
                    top = scaled(1, W, H, "b", art_fmt) if len(L["files"]) > 1 else None
                    out += layout_stage(cur, dst, bottom, top, layout_exprs(L["type"], a_move, b), ov_fmt, p)
                elif L["lane"] == "image":
                    x, y, w, h = L["box"]
                    anim = L["o"]["animation"]
                    fade = fade_chain(a_move, b) if anim == "fade" and (a_move is not None or b is not None) else ""
                    im = scaled(0, max(2, round(w * W / rw)), max(2, round(h * H / rh)), "a", art_fmt, fade)
                    xe = corner_x(f"{round(x * W / rw)}", L["corner"], a if anim != "slide" else a_move, b,
                                  anim == "slide")
                    out.append(image_stage(cur, dst, im, xe, f"{round(y * H / rh)}", ov_fmt, endless=bool(fade)))
                elif L["lane"] == "ticker":
                    bh = max(2, round(L["bar_h"] * H / rh))
                    bar = scaled(0, W, bh, "a", art_fmt)
                    text = scaled(1, max(2, round(L["strip_w"] * W / rw)), bh, "b", art_fmt)
                    ex = ticker_exprs(a_move, b, L["speed"], L["strip_w"] / rw, since=-offset if a is None else a,
                                      on=(a, b))
                    out.append(image_stage(cur, f"[{p}k]", bar, ex["bar"], ex["y"], ov_fmt))
                    out.append(image_stage(f"[{p}k]", dst, text, ex["x"], ex["y"], ov_fmt))
                else:
                    x, y, w, h = L["box"]
                    plate = scaled(0, max(2, round(w * W / rw)), max(2, round(h * H / rh)), "a", art_fmt)
                    xe = corner_x(f"{round(x * W / rw)}", L["o"]["corner"], a_move, b, True)
                    out.append(image_stage(cur, dst, plate, xe, f"{round(y * H / rh)}", ov_fmt, endless=True))
                cur = dst
        return out
