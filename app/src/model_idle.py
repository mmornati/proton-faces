"""Release the API's search models once nobody has searched for a while.

The app container only needs its text encoder and InsightFace during a search,
yet kept them (about 1 GB) for the life of the process. The indexer has its own
release, driven by photo work (``indexer._release_idle_models``).
"""
from __future__ import annotations

import gc
import logging
import threading
import time

import clip
import faces
from config import settings

log = logging.getLogger("model-idle")

_CHECK_SEC = 30.0
_lock = threading.Lock()
_last_use_ts = 0.0


def note_use() -> None:
    global _last_use_ts
    with _lock:
        _last_use_ts = time.monotonic()


def release_if_idle(now: float | None = None) -> bool:
    """Unload the models when the last use is older than MODEL_IDLE_UNLOAD_SEC."""
    global _last_use_ts
    limit = settings.model_idle_unload_sec
    with _lock:
        now = time.monotonic() if now is None else now
        if limit <= 0 or not _last_use_ts or now - _last_use_ts < limit:
            return False
        # Cleared before unloading: a search that starts now sets it again.
        _last_use_ts = 0.0
    released = clip.unload()
    released = faces.unload() or released
    if not released:
        return False
    gc.collect()
    trim_heap()
    log.info("released idle search models after %ds without a search", int(limit))
    return True


def trim_heap() -> None:
    """Ask glibc to hand freed pages back to the OS (no-op elsewhere)."""
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


def start() -> threading.Event | None:
    """Watch for idleness in a daemon thread. Set the returned event to stop it."""
    if settings.model_idle_unload_sec <= 0:
        return None
    stop = threading.Event()

    def _loop() -> None:
        while not stop.wait(_CHECK_SEC):
            try:
                release_if_idle()
            except Exception:
                log.warning("idle model release failed", exc_info=True)

    threading.Thread(target=_loop, name="model-idle", daemon=True).start()
    return stop
