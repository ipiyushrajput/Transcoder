"""Run one FFmpeg/FFprobe command for a VOD job, the way AI-Transcoder does.

- **Stall watchdog.** FFmpeg reports its position (``time=``) continuously. A run whose
  position stops moving for FFMPEG_STALL_SECONDS (600 s) is stopped as hung and the job
  fails. Slow encodes keep advancing, so only a real hang trips it. A hard limit per
  command (FFMPEG_MAX_SECONDS) exists but is off by default.
- **Process group.** FFmpeg runs in its own session, launched through
  ``setpriv --pdeathsig KILL`` when available, so it dies with the backend and a stop or
  timeout kills the whole group (SIGTERM, then SIGKILL after 10 s).
- **Exit in words.** A signal death is explained: SIGKILL is almost always the kernel's
  out-of-memory killer.
- **Logs.** Every command and every output line go to the job's ``ffmpeg.log``; the
  failure message carries the command and the last 40 lines.
"""
import collections
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Callable, List, Optional

from config import get_settings

OUTPUT_TAIL_LINES = 5000
# FFmpeg rewrites its progress line several times a second. The job log keeps one every
# PROGRESS_LOG_EVERY_S, and stops growing at JOB_LOG_MAX_MB (the last lines of a command are
# still written when it ends), so a long encode cannot fill the disk with progress lines.
PROGRESS_LOG_EVERY_S = 30.0
_TIME_RE = re.compile(r"time=\s*(-?\d+):(\d+):(\d+(?:\.\d+)?)")


class FFmpegError(RuntimeError):
    """An FFmpeg command failed, hung or ran too long. The message is user-facing."""


class Cancelled(Exception):
    """The job was stopped while the command ran (the process group was terminated)."""


_launcher_lock = threading.Lock()
_launcher: Optional[List[str]] = None


def _launch_prefix() -> List[str]:
    """``setpriv --pdeathsig KILL --`` when available, else nothing."""
    global _launcher
    with _launcher_lock:
        if _launcher is None:
            _launcher = []
            if sys.platform.startswith("linux") and not os.getenv("TRANSCODER_NO_PDEATHSIG"):
                setpriv = shutil.which("setpriv")
                if setpriv:
                    try:
                        helptext = subprocess.run([setpriv, "--help"], capture_output=True,
                                                  text=True, timeout=10).stdout
                        if "--pdeathsig" in helptext:
                            _launcher = [setpriv, "--pdeathsig", "KILL", "--"]
                    except (OSError, subprocess.SubprocessError):
                        pass
        return list(_launcher)


def _launch(cmd: List[str]) -> List[str]:
    exe = shutil.which(str(cmd[0])) if cmd else None
    if not exe:
        return [str(a) for a in cmd]        # keep FileNotFoundError for a missing binary
    return _launch_prefix() + [str(a) for a in cmd]


def parse_progress_seconds(line: str) -> Optional[float]:
    m = _TIME_RE.search(line)
    if not m:
        return None
    h, mnt, sec = m.groups()
    return int(h) * 3600 + int(mnt) * 60 + float(sec)


def describe_exit(returncode: Optional[int]) -> str:
    """How FFmpeg ended, in words — above all when a signal killed it."""
    if returncode is None:
        return "did not exit"
    if returncode >= 0:
        return f"exit code {returncode}"
    number = -returncode
    try:
        name = signal.Signals(number).name
    except ValueError:
        name = f"signal {number}"
    if number == signal.SIGKILL:
        return (f"killed by {name}. Nothing in the transcoder stops FFmpeg that way, so this "
                f"is almost always the kernel's out-of-memory killer: check "
                f"`journalctl -k | grep -i 'out of memory'`. Run fewer jobs at once, lower "
                f"CPU_BUDGET, or add memory")
    if number in (signal.SIGSEGV, signal.SIGBUS, signal.SIGILL, signal.SIGFPE, signal.SIGABRT):
        return f"crashed ({name}); the full output is in the job's FFmpeg log"
    if number == signal.SIGTERM:
        return f"terminated by another process ({name})"
    return f"killed by {name}"


def terminate_group(proc: subprocess.Popen) -> None:
    """SIGTERM the process group, SIGKILL after 10 s."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            return
    try:
        proc.wait(timeout=10)
    except Exception:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _tail(lines, n: int) -> str:
    rows = [r.rstrip() for r in lines if r.strip()]
    return "\n".join(rows[-n:]) or "(no output captured)"


def run(cmd: List[str], *, label: str, ffmpeg_log: Optional[str] = None,
        should_cancel: Callable[[], bool] = lambda: False,
        on_progress: Optional[Callable[[float], None]] = None,
        expected_seconds: float = 0.0, cwd: Optional[str] = None,
        on_start: Optional[Callable[[subprocess.Popen], None]] = None,
        check: bool = True, watchdog: bool = True) -> str:
    """Run `cmd` to completion and return its (tail of) combined output.

    Raises Cancelled when `should_cancel()` turns true, FFmpegError on failure, stall or
    timeout (when `check`)."""
    s = get_settings()
    stall_limit = float(s.ffmpeg_stall_seconds or 0) if watchdog else 0.0
    max_limit = float(s.ffmpeg_max_seconds or 0) if watchdog else 0.0
    cmd_str = " ".join(shlex.quote(str(a)) for a in cmd)
    log_f = None
    if ffmpeg_log:
        try:
            log_f = open(ffmpeg_log, "a", errors="replace")
            log_f.write(f"\n### {label}\n$ {cmd_str}\n" + (f"(cwd={cwd})\n" if cwd else ""))
            log_f.flush()
        except OSError:
            log_f = None
    try:
        proc = subprocess.Popen(_launch(cmd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, cwd=cwd, text=True,
                                encoding="utf-8", errors="replace", start_new_session=True)
    except FileNotFoundError as e:
        if log_f:
            log_f.close()
        try:
            from routes.health_routes import mark_degraded
            mark_degraded("ffmpeg" if "probe" not in str(cmd[0]) else "ffprobe",
                          f"{cmd[0]} was not found when a job ran.")
        except Exception:
            pass
        raise FFmpegError(f"{label}: executable not found ({cmd[0]})") from e
    if on_start:
        on_start(proc)

    buffer = collections.deque(maxlen=OUTPUT_TAIL_LINES)
    state = {"position": -1.0, "advanced_at": time.monotonic()}
    lock = threading.Lock()

    log_cap = max(1, int(get_settings().job_log_max_mb)) * 1024 * 1024
    log_state = {"last_progress": 0.0, "truncated": False}

    def write_log(line: str, progress: bool) -> None:
        if not log_f or log_state["truncated"]:
            return
        now = time.monotonic()
        if progress:
            if now - log_state["last_progress"] < PROGRESS_LOG_EVERY_S:
                return
            log_state["last_progress"] = now
        try:
            if log_f.tell() + len(line) > log_cap:
                log_state["truncated"] = True
                log_f.write(f"### log limit of {log_cap // 1048576} MB reached; output omitted "
                            f"until this command ends (JOB_LOG_MAX_MB)\n")
                return
            log_f.write(line)
        except Exception:
            pass

    def reader():
        for line in proc.stdout:
            buffer.append(line)
            pos = parse_progress_seconds(line)
            write_log(line, progress=pos is not None)
            if pos is not None:
                with lock:
                    if pos > state["position"]:
                        state["position"] = pos
                        state["advanced_at"] = time.monotonic()
                if on_progress and expected_seconds and expected_seconds > 0:
                    on_progress(max(0.0, min(1.0, pos / expected_seconds)))

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    started = time.monotonic()
    cancelled = False
    stopped_reason = None
    try:
        while proc.poll() is None:
            if should_cancel():
                cancelled = True
                terminate_group(proc)
                break
            now = time.monotonic()
            with lock:
                idle = now - state["advanced_at"]
                position = state["position"]
            if stall_limit and idle > stall_limit:
                where = (f"at {position:.1f}s of output" if position >= 0
                         else "before producing any output")
                stopped_reason = (f"{label} made no progress for {idle:.0f}s ({where}) and was "
                                  f"stopped as hung (FFMPEG_STALL_SECONDS={stall_limit:.0f}).")
            elif max_limit and now - started > max_limit:
                stopped_reason = (f"{label} ran longer than FFMPEG_MAX_SECONDS="
                                  f"{max_limit:.0f} and was stopped.")
            if stopped_reason:
                logging.error(stopped_reason)
                terminate_group(proc)
                break
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        t.join(timeout=10)
        proc.wait()
    except BaseException:
        terminate_group(proc)
        raise
    finally:
        if log_f:
            try:
                if log_state["truncated"]:
                    log_f.write("### last lines:\n" + "".join(list(buffer)[-40:]))
                log_f.write(f"### {label}: {describe_exit(proc.returncode)}\n")
                log_f.close()
            except Exception:
                pass

    output = "".join(buffer)
    if cancelled:
        raise Cancelled(f"{label} cancelled")
    if stopped_reason:
        raise FFmpegError(f"{stopped_reason}\nCommand: {cmd_str}\nLast FFmpeg output:\n"
                          f"{_tail(buffer, 20)}")
    if proc.returncode != 0 and check:
        raise FFmpegError(f"{label} failed: {describe_exit(proc.returncode)}.\n"
                          f"Command: {cmd_str}\nLast FFmpeg output:\n{_tail(buffer, 40)}")
    return output


def probe_json(args: List[str], timeout: Optional[float] = None) -> dict:
    """Run ffprobe with `args` (+ ``-of json``) and return the parsed JSON ({} on failure)."""
    import json
    s = get_settings()
    cmd = [s.ffprobe_path, "-v", "error"] + list(args)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout or s.ffprobe_timeout_seconds)
        return json.loads(r.stdout or "{}")
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        logging.warning(f"ffprobe failed ({' '.join(args[-1:])}): {e}")
        return {}
