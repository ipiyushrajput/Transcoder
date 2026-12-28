"""Changing the input of a live channel while it is on air.

The input on air keeps running. Another FFmpeg is started beside it on the new input, with the
same output settings, writing to a folder of its own. Once it has delivered a first segment in
every rendition, the old FFmpeg is stopped and the publisher goes on with the new one's
segments in the same playlists (LivePublisher.hand_over). An input that gives nothing never
gets that far: the channel stays as it is, and the reason is kept for the user.

The new run's first segment covers the seconds the old one was still showing, so it is left
out: the picture changes where the old one ends. A file starts from its beginning instead.
"""
import logging
import os
import re
import shutil
import subprocess
import threading
import time

import live_inputs
import live_transcoder as lt
from live_cues import RunCues

READY_SECONDS = 45                # for the first segment, on top of twice its length
RUN_STEP = 1000                   # run numbers of a switch; loops of one input count from there


class SwitchFailed(Exception):
    pass


class Switch:
    """A switch in progress."""

    def __init__(self, item: dict, automatic: bool = False):
        self.item, self.automatic = item, automatic
        self.cancel, self.done = threading.Event(), threading.Event()
        self.started = time.time()
        self.process = None
        self.slots = None                 # overlays of the coming run: changes reach them too
        self.error = None

    def abort(self) -> None:
        with lt._launch_lock:
            self.cancel.set()
        _kill(self.process)


def _kill(process, seconds: float = 5) -> None:
    if process is None or process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    except Exception as e:
        logging.warning(f"FFmpeg stop: {e}")


def request(channel_id: str, input_id: str) -> dict:
    """Start switching a running channel. {'success', 'error', 'code'}."""
    pinfo = lt._live_channels.get(channel_id)
    if not pinfo:
        return {"success": False, "error": "The channel is not running here.", "code": 404}
    if pinfo["output_type"] != "HLS":
        return {"success": False, "error": "An RTMP re-stream cannot switch inputs.", "code": 400}
    item = live_inputs.find(pinfo["channel_config"], input_id)
    if item is None:
        return {"success": False, "error": "The channel has no such input.", "code": 404}
    if input_id == pinfo["active_input"] and not pinfo["switch"]:
        return {"success": True, "message": f"{item['name']} is already on air."}
    with lt._launch_lock:
        if pinfo["switch"]:
            return {"success": False, "code": 409, "error":
                    f"The channel is switching to {pinfo['switch'].item['name']}. Wait for it, or cancel it first."}
        sw = pinfo["switch"] = Switch(item)
        pinfo["switch_error"] = None
    threading.Thread(target=_run_request, args=(channel_id, pinfo, sw), daemon=True, name="input-switch").start()
    return {"success": True, "message": f"Switching to {item['name']}"}


def _run_request(channel_id: str, pinfo: dict, sw: Switch) -> None:
    try:
        perform(channel_id, pinfo, sw)
    finally:
        finish(pinfo, sw)


def finish(pinfo: dict, sw: Switch) -> None:
    if sw.error:
        pinfo["switch_error"] = {"input": sw.item["id"], "message": sw.error, "at": time.time()}
    pinfo["switch"] = None
    sw.done.set()


def cancel(channel_id: str) -> dict:
    pinfo = lt._live_channels.get(channel_id)
    sw = (pinfo or {}).get("switch")
    if not sw:
        return {"success": False, "error": "No switch is in progress.", "code": 409}
    sw.abort()
    return {"success": True, "message": "The switch was cancelled"}


def perform(channel_id: str, pinfo: dict, sw: Switch, dead: bool = False) -> bool:
    """Bring sw.item on air. `dead`: nothing is on air any more, so nothing is left out.
    False (with sw.error, unless it was cancelled) when the channel is as it was before."""
    name = pinfo["channel_config"].get("name", channel_id)
    say = lambda m: logging.info(f"[LIVE:{name}] {m}")  # noqa: E731
    say(f"Switching to input {sw.item['name']!r}")
    silent = False
    while True:
        try:
            ok = _attempt(channel_id, pinfo, sw, dead, silent)
            if ok:
                say(f"Input {sw.item['name']!r} is on air")
                _save(channel_id, pinfo)
            return ok
        except SwitchFailed as e:
            if "matches no streams" in str(e) and not silent and pinfo["locked"]["has_audio"]:
                silent = True              # a push input is not probed first: it has no sound
                continue
            sw.error = re.sub(r": \w+://[^\s)]+[^)]*", "", str(e))      # the address is in the list already
            logging.warning(f"[LIVE:{name}] Switch to {sw.item['name']!r} failed: {sw.error}")
            return False
        except Exception as e:
            logging.exception(f"[LIVE:{name}] Switch failed")
            sw.error = f"The switch failed ({type(e).__name__}); see the server log."
            return False


def _save(channel_id: str, pinfo: dict) -> None:
    """Remember the input on air: a service restart goes on with it."""
    try:
        from routes.live_routes import save_live_options, _update_live_status_in_db
        save_live_options(channel_id, {"active_input": pinfo["active_input"]})
        _update_live_status_in_db(channel_id, "RUNNING", pinfo["process"].pid)
    except Exception as e:
        logging.error(f"The input on air could not be saved: {e}")


def _attempt(channel_id: str, pinfo: dict, sw: Switch, dead: bool, silent: bool) -> bool:
    number = pinfo["runs"] = pinfo.get("runs", 0) + 1
    cfg = live_inputs.config_for(pinfo["channel_config"], sw.item)
    folder = os.path.join(pinfo["tmp_dir"], f"run{number}")
    run, kept = None, False
    try:
        os.makedirs(folder)
        try:
            run = lt.prepare_run(cfg, folder, locked=pinfo["locked"], silent=silent)
        except lt.CannotStart as e:
            raise SwitchFailed(str(e))
        cues = RunCues(pinfo["cues"], number * RUN_STEP)
        lt.attach_run(run, cfg, cues)
        sw.slots = run.slots
        with lt._launch_lock:
            if sw.cancel.is_set() or pinfo["manual_stop"] or lt._shutting_down.is_set():
                return False
            mark = os.path.getsize(pinfo["log_path"]) if os.path.exists(pinfo["log_path"]) else 0
            with open(pinfo["log_path"], "a", errors="replace") as log_f:
                log_f.write(f"\n--- Input {sw.item['name']!r} ---\n")
                log_f.flush()
                sw.process = lt._spawn(run.cmd, log_f, run.cwd, run.slots, run.timeline)
        lt.watch_run(run, cues)
        if not _wait_ready(run, sw, mark, pinfo):
            return False
        live = sw.item["type"] in ("RTMP", "SRT") or run.finite is False
        with lt._live_locks[channel_id]:
            if sw.cancel.is_set() or pinfo["manual_stop"] or lt._live_channels.get(channel_id) is not pinfo:
                return False
            _take_over(pinfo, run, sw, number * RUN_STEP, skip=1 if live and not dead else 0)
            kept = True
        return True
    finally:
        sw.slots = None
        if not kept:
            _kill(sw.process)
            if run:
                lt._stop_watchers(run.watchers())
            shutil.rmtree(folder, ignore_errors=True)
            if lt._live_channels.get(channel_id) is not pinfo:       # stopped meanwhile: its folder is gone
                shutil.rmtree(pinfo["tmp_dir"], ignore_errors=True)


def _wait_ready(run, sw: Switch, mark: int, pinfo: dict) -> bool:
    """Until every rendition has its first complete segment. False when cancelled."""
    names = [f"live_{r['name']}.m3u8" for r in run.resolved["rungs"]]
    limit = time.monotonic() + READY_SECONDS + 2 * run.segment_size
    while not sw.cancel.wait(0.1):
        if run.joiner:
            run.joiner.scan()
        if all(_has_segment(os.path.join(run.output_dir, n)) for n in names):
            return True
        if sw.process.poll() is not None:
            time.sleep(0.2)                                          # its last words
            if sw.cancel.is_set():
                return False
            raise SwitchFailed(f"The input could not be read: {_last_error(pinfo['log_path'], mark)}")
        if time.monotonic() > limit:
            raise SwitchFailed(f"The input gave no picture within {READY_SECONDS + 2 * run.segment_size} s.")
    return False


def _has_segment(playlist: str) -> bool:
    try:
        with open(playlist, encoding="utf-8", errors="replace") as f:
            return "#EXTINF" in f.read()
    except OSError:
        return False


def _last_error(path: str, mark: int) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(mark)
            lines = f.read()[-20000:].decode("utf-8", errors="replace").splitlines()
    except OSError:
        return "FFmpeg ended"
    lines = [ln.strip() for ln in lines if ln.strip() and not ln.startswith("---")]
    told = next((ln for ln in lines if "matches no streams" in ln), None)
    return lt.redact(told or (lines[-1] if lines else "FFmpeg ended"))[:300]


def _take_over(pinfo: dict, run, sw: Switch, run_id: int, skip: int) -> None:
    """The moment itself, under the channel's lock."""
    old = {k: pinfo.get(k) for k in ("process", "cue_watcher", "inband", "overlays", "subtitles")}
    pub = pinfo["publisher"]
    pub.keep_open = True                       # the old run's end is not the channel's
    if old["overlays"] and run.slots:
        run.slots.update(old["overlays"].items())       # changed while the new run was starting
    pinfo.update(lt.run_fields(run, sw.process))        # first: the monitor follows the new process
    pinfo["active_input"] = sw.item["id"]
    _kill(old["process"])
    if run.subtitles and pub.subtitles is not None:
        pub.subtitles.other_input(run_id, run.subtitles, run.store)
    pub.hand_over(run_id, run.output_dir, int(pinfo["channel_config"].get("hls_list_size", 6)),
                  [f"live_{r['name']}" for r in run.resolved["rungs"]], skip=skip, joiner=run.joiner,
                  prepare=run.input_run.first_output if run.input_run and not run.joiner else None,
                  segment_hook=lt.segment_hook(run, pinfo["write_scte"]))
    pub.keep_open = run.loop_active or live_inputs.auto_switches(pinfo["channel_config"])
    lt._stop_watchers({k: v for k, v in old.items() if k != "process"})
    # The old run's captions may still be read for its last subtitle segment.
    folder, pinfo["run_dir"] = pinfo.get("run_dir"), run.dir
    if folder:
        t = threading.Timer(30, shutil.rmtree, args=(folder,), kwargs={"ignore_errors": True})
        t.daemon = True
        t.start()


def next_input(channel_id: str, pinfo: dict) -> bool:
    """The input on air has failed or ended: bring the next one on air, each tried once."""
    for item in live_inputs.candidates(pinfo["channel_config"], pinfo["active_input"]):
        with lt._launch_lock:
            if pinfo["manual_stop"] or lt._shutting_down.is_set():
                return False
            sw = pinfo["switch"] = Switch(item, automatic=True)
        try:
            if perform(channel_id, pinfo, sw, dead=True):
                return True
        finally:
            finish(pinfo, sw)
        if sw.cancel.is_set():
            return False
    return False
