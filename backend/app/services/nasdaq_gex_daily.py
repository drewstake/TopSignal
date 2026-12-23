"""Supervise the private daily NQ export independently of price marks and trading."""
import asyncio
import logging
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from time import monotonic

from .probabilistic_shadow import cache_root

logger = logging.getLogger(__name__)
INTERVAL = 3600
RETRY = 300
STARTUP_DELAY = 120


def _environment():
    # The exporter and Chromium must never inherit application credentials.
    keep = {"SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "PROGRAMFILES", "PROGRAMFILES(X86)",
            "PROGRAMDATA", "LOCALAPPDATA", "APPDATA", "USERPROFILE", "TEMP", "TMP",
            "PATH", "COMSPEC", "PATHEXT", "HOMEDRIVE", "HOMEPATH"}
    return {**{k: v for k, v in os.environ.items() if k.upper() in keep},
            "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}


def _worker(status, stop):
    from .topbot_study_worker import recording_pressure

    if stop.is_set() or recording_pressure() is not None:
        return "deferred"
    script = Path(__file__).resolve().parents[2] / "tools/nq_daily_export.py"
    args = [sys.executable, "-I", "-B", str(script), str(cache_root()), str(status)]
    deadline = monotonic() + 90
    with subprocess.Popen(args, env=_environment(), cwd=script.parent, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          creationflags=subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW) as child:
        try:
            while child.poll() is None:
                if stop.wait(1) or recording_pressure() is not None:
                    return "deferred"
                if monotonic() >= deadline:
                    return "timeout"
            return {0: "checked", 2: "deferred"}.get(child.returncode, "failed")
        finally:
            if child.poll() is None:
                child.kill()


async def refresh_daily():
    raw = os.getenv("TOPSIGNAL_DEPTH_RECORDER_STATUS")
    if (os.name != "nt" or os.getenv("TOPSIGNAL_ENV") != "production"
            or not raw or not Path(raw).is_absolute()):
        return
    stop = Event()
    try:
        # Leave startup and the recorder observation intervals clear of browser work.
        await asyncio.sleep(STARTUP_DELAY)
        while True:
            try:
                state = await asyncio.to_thread(_worker, Path(raw), stop)
                if state in {"failed", "timeout"}:
                    logger.warning("nq_daily_export_%s", state)
            except Exception as exc:
                logger.warning("nq_daily_export_unavailable", extra={"error_type": type(exc).__name__})
                state = "failed"
            await asyncio.sleep(RETRY if state == "deferred" else INTERVAL)
    finally:
        stop.set()
