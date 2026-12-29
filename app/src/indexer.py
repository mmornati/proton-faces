"""The indexing pipeline.

Runs in the background of the FastAPI process:
  1. sync loop   — fetch timeline from the bridge, diff against SQLite,
                   discovering new and deleted photos.
  2. downloader  — for each new photo, ask the bridge to fetch its 512px
                   WebP thumbnail into DATA_DIR/work/.
  3. workers     — for each downloaded photo: run face detection + CLIP,
                   write results to SQLite, move thumbnail into the cache,
                   then delete the work file (nothing is kept on disk beyond
                   the small thumbnail).
  4. cluster loop — periodically group new faces into people.
"""
from __future__ import annotations

import gc
import json
import logging
import os
import queue
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import numpy as np
from PIL import Image

import telemetry
from bridge_client import BridgeError, BridgeTransientError, get_bridge
from clip import embed_batch, embed_pil
from cluster import _person_means_cached, cluster_once, match_person
from config import settings
from faces import detect_faces
from geocode import reverse_geocode_many
from sidecar import _sidecar_dir, open_staged_matrix, write_clip_sidecar, write_face_sidecar
from store import (
    TransactionRollback,
    backfill_fullres_images,
    claim_photo_for_full,
    claim_photo_for_processing,
    claim_photos_for_download,
    clip_exists,
    confirm_deletions,
    count_faces_for_photo,
    current_cache_generation,
    delete_empty_people,
    deleted_photos_to_purge,
    event_cursor,
    get_photos,
    get_photos_keyset,
    get_photos_without_gps,
    init_db,
    insert_clip,
    insert_face,
    mark_gps_checked,
    mark_pending_removal,
    photos_missing_clip,
    photos_missing_words,
    purge_deleted_photo_media,
    release_download_claims,
    reset_stuck_fullres,
    set_event_cursor,
    set_photo_done,
    set_photo_duration,
    set_photo_error,
    set_photo_full,
    set_photo_gps,
    set_photo_kinds,
    set_photo_words,
    set_photos_error,
    sync_albums,
    transaction,
    upsert_photos,
)

log = logging.getLogger("indexer")

_pending: queue.Queue[str] = queue.Queue()  # uids whose thumbnail is ready

# Per-uid backoff for the fullres loop: uid -> epoch time before which we
# must not retry it. Only the (single) fullres thread reads/writes this.
_fullres_backoff: dict[str, float] = {}

# Lightweight runtime state surfaced via the `/api/status` endpoint.
# Plain int/float writes are GIL-atomic, so we don't need a lock.
_runtime: dict = {
    "started_at": None,        # float epoch seconds, set in start()
    "last_sync": None,         # float epoch seconds, set in _sync_once()
    "last_sync_error": None,   # str or None
    "last_cluster": None,      # float epoch seconds, set after cluster_once()
    "last_gps": None,          # float epoch seconds, set after gps run
    "threads": {},             # name -> bool alive
    "pending_in_queue": 0,     # _pending.qsize() snapshot
}

# A `status='error'` photo is re-queued to 'new' by the sync loop until it has
# been parked too many times (see reset_stuck_fullres, which parks at >= 5).
# Using the same budget here stops the sync loop from resurrecting a
# permanently-failing row forever.
MAX_RETRY_PARK = 5

# Thumbnails of deleted rows younger than this are kept on disk, so a photo
# that was falsely deleted and reclaimed within the window doesn't need its
# thumbnail re-downloaded. 7 days.
NODES_BATCH = 500
UPDATE_CHUNK = 5000
DELETED_THUMB_GRACE_SEC = 7 * 24 * 3600

# Set by request_full_sync() (an admin trigger) to force a full scan on the
# next sync-loop iteration, even when auto-sync / auto full-scan is disabled.
_sync_wakeup = threading.Event()

# Keys persisted in DATA_DIR/sync_config.json. The file overrides env at
# runtime; missing keys fall back to `settings.*` defaults.
_SYNC_CONFIG_KEYS = (
    "enabled",
    "tip_size",
    "full_scan_interval",
    "deletion_threshold",
    "last_full_scan",
)

# --- debounced sidecar writer ----------------------------------------------
# The indexer rewrites the mmap sidecar files after face insert batches and
# cluster runs. A debounce timer prevents redundant writes when many faces
# are inserted in quick succession.

_sidcar_dirty = False
_sidcar_last_write = 0.0
_sidcar_debounce_sec = 60.0
# A CLIP backfill (new search model) changes only the CLIP matrix, a batch every
# ~30 s for hours. Rewriting both matrices each minute wrote 551 GB to disk over
# one 80k-photo backfill, so while it runs only the CLIP file is refreshed, this
# rarely; the last batches are flushed at the normal pace once it is done.
_sidcar_backfill_debounce_sec = 900.0
_sidcar_clip_dirty = False
_clip_backfill_running = False
_sidcar_lock = threading.Lock()


def _sidcar_mark_dirty() -> None:
    """Mark the sidecar as needing a rewrite."""
    global _sidcar_dirty
    with _sidcar_lock:
        _sidcar_dirty = True


def _sidcar_mark_clip_dirty() -> None:
    """Mark only the CLIP matrix as needing a rewrite (backfill batches)."""
    global _sidcar_clip_dirty
    with _sidcar_lock:
        _sidcar_clip_dirty = True


def _sidcar_flush() -> bool:
    """Rewrite sidecar files if dirty and the debounce period has elapsed.

    Returns True when a write happened. On failure the dirty flag is set
    again so the next tick retries instead of silently dropping the update.
    """
    global _sidcar_dirty, _sidcar_clip_dirty, _sidcar_last_write
    now = time.time()
    with _sidcar_lock:
        everything = _sidcar_dirty
        if not everything and not _sidcar_clip_dirty:
            return False
        slow = not everything and _clip_backfill_running
        if now - _sidcar_last_write < (_sidcar_backfill_debounce_sec if slow else _sidcar_debounce_sec):
            return False
        _sidcar_dirty = _sidcar_clip_dirty = False
    try:
        if everything:
            _sidcar_write_face()
        _sidcar_write_clip()
    except Exception:
        log.warning("sidecar write failed", exc_info=True)
        with _sidcar_lock:
            if everything:
                _sidcar_dirty = True
            _sidcar_clip_dirty = True
        return False
    with _sidcar_lock:
        _sidcar_last_write = time.time()
    return True


_SIDECAR_LOOP_TICK_SEC = 15.0


def _sidecar_loop() -> None:
    """Dedicated flush thread.

    The flush used to be the last statement of the sync loop body, which
    every other branch `continue`d past — with SYNC_ENABLED=0 the sidecar
    was never rewritten and new faces never reached face search, suggest
    or duplicates. A tiny loop of its own makes the flush unconditional.
    """
    while True:
        time.sleep(_SIDECAR_LOOP_TICK_SEC)
        try:
            _sidcar_flush()
        except Exception:  # pragma: no cover
            log.exception("sidecar loop error")


def _sidcar_fill(conn, kind: str, count_sql: str, rows_sql: str, on_row) -> np.memmap | None:
    """Stream ``rows_sql`` into a staged float32 matrix; ``on_row(i, row)`` collects the metadata."""
    n = conn.execute(count_sql).fetchone()[0]
    if not n:
        return None
    mat = None
    i = -1
    for i, r in enumerate(conn.execute(rows_sql)):
        vec = np.frombuffer(r["embedding"], dtype=np.float32)
        if mat is None:
            mat = open_staged_matrix(kind, n, vec.shape[0])
        mat[i] = vec
        on_row(i, r)
    if i + 1 != n:  # cannot happen inside one snapshot; never publish a short matrix
        raise RuntimeError(f"{kind} sidecar: expected {n} rows, read {i + 1}")
    return mat


def _sidcar_write_face() -> None:
    """Write the face embedding sidecar from the current DB state, streamed."""
    from store import read_snapshot

    ids: list[int] = []
    photo_uids: list[str] = []
    person_ids: list[int | None] = []

    def collect(_i, r):
        ids.append(r["id"])
        photo_uids.append(r["photo_uid"])
        person_ids.append(r["person_id"])

    with read_snapshot() as conn:
        mat = _sidcar_fill(
            conn, "face", "SELECT COUNT(*) FROM faces",
            "SELECT id, photo_uid, person_id, embedding FROM faces", collect,
        )
    if mat is not None:
        write_face_sidecar(ids, photo_uids, person_ids, mat)


def _sidcar_write_clip() -> None:
    """Write the search model's CLIP matrix sidecar from the current DB state, streamed."""
    from store import CLIP_TABLES, read_snapshot

    model = settings.search_model
    table = CLIP_TABLES[model]
    uids: list[str] = []
    with read_snapshot() as conn:
        mat = _sidcar_fill(
            conn, "clip" if model == "clip" else f"clip_{model}", f"SELECT COUNT(*) FROM {table}",
            f"SELECT photo_uid, embedding FROM {table}", lambda _i, r: uids.append(r["photo_uid"]),
        )
    if mat is not None:
        write_clip_sidecar(uids, mat, model)


def _sync_config_path() -> Path:
    return settings.data_dir / "sync_config.json"


def get_sync_config() -> dict:
    """Return the merged sync configuration (env defaults + file overrides)."""
    cfg: dict = {
        "enabled": bool(settings.sync_enabled),
        "tip_size": int(settings.sync_tip_size),
        "full_scan_interval": int(settings.full_scan_interval),
        "deletion_threshold": float(settings.sync_deletion_threshold),
        "last_full_scan": None,
    }
    path = _sync_config_path()
    if not path.exists():
        return cfg
    try:
        data = json.loads(path.read_text())
    except Exception as exc:
        log.warning("sync_config unreadable (%s); using defaults", exc)
        return cfg
    if not isinstance(data, dict):
        log.warning("sync_config not a dict; using defaults")
        return cfg
    # Coerce to the type of the default and drop anything that will not
    # convert: the sync loop does arithmetic on these outside any try, so a
    # hand-edited null or string used to end the sync thread.
    coerce = {"enabled": bool, "tip_size": int, "full_scan_interval": int, "deletion_threshold": float}
    for key in _SYNC_CONFIG_KEYS:
        if key not in data:
            continue
        value = data[key]
        try:
            if key == "last_full_scan":
                cfg[key] = None if value is None else float(value)
            else:
                cfg[key] = coerce[key](value)
        except (TypeError, ValueError):
            log.warning("sync_config %s=%r is not usable; keeping %r", key, value, cfg[key])
    return cfg


def set_sync_config(partial: dict) -> dict:
    """Validate and merge partial config over the current one, persist, return merged.

    Unknown keys raise ValueError. tip_size >= 1, full_scan_interval >= 0,
    0 < deletion_threshold < 1. `last_full_scan` is a nullable epoch float.
    """
    if not isinstance(partial, dict):
        raise ValueError("sync config must be a dict")
    unknown = set(partial) - set(_SYNC_CONFIG_KEYS)
    if unknown:
        raise ValueError(f"unknown sync config keys: {sorted(unknown)}")
    cfg = get_sync_config()
    for key in _SYNC_CONFIG_KEYS:
        if key not in partial:
            continue
        val = partial[key]
        if key == "enabled":
            cfg["enabled"] = bool(val)
        elif key == "tip_size":
            tip = int(val)
            if tip < 1:
                raise ValueError("tip_size must be >= 1")
            cfg["tip_size"] = tip
        elif key == "full_scan_interval":
            interval = int(val)
            if interval < 0:
                raise ValueError("full_scan_interval must be >= 0")
            cfg["full_scan_interval"] = interval
        elif key == "deletion_threshold":
            threshold = float(val)
            if not 0 < threshold < 1:
                raise ValueError("deletion_threshold must be in (0, 1)")
            cfg["deletion_threshold"] = threshold
        elif key == "last_full_scan":
            cfg["last_full_scan"] = float(val) if val is not None else None
    try:
        _write_json_atomic(_sync_config_path(), cfg)
    except Exception as exc:
        log.warning("failed to persist sync_config: %s", exc)
    return cfg


def _write_json_atomic(path: Path, payload: dict) -> None:
    """tmp + os.replace so a crash mid-write never leaves truncated JSON
    (which get_sync_config would read as defaults and trigger an unscheduled
    full scan)."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload))
    os.replace(tmp, path)


def request_full_sync() -> None:
    """Wake the sync loop to run a full scan on its next iteration."""
    _sync_wakeup.set()


def _record_threads(threads: list[threading.Thread]) -> None:
    _runtime["threads"] = {t.name: True for t in threads}


def get_indexer_state() -> dict:
    """Snapshot of the indexer's runtime state for `/api/status`.

    Cheap: no DB queries, no I/O. Safe to call frequently.
    """
    try:
        pending = _pending.qsize()
    except Exception:  # pragma: no cover
        pending = 0
    threads = {t.name: bool(t.is_alive()) for t in threading.enumerate()}
    # Prefer the authoritative set recorded at start(); fall back to whatever
    # happens to be alive now if start() hasn't recorded anything yet.
    recorded = _runtime.get("threads") or {}
    live = {n: threads.get(n, False) for n in recorded}
    _runtime["pending_in_queue"] = pending
    # If this process never started the indexer (the post-split default:
    # the API container, with RUN_INDEXER unset), surface an honest
    # "remote" state so the UI doesn't show a wall of dead threads. The
    # indexer container owns the live runtime.
    if not recorded:
        return {
            "started_at": None,
            "last_sync": None,
            "last_sync_error": None,
            "last_cluster": None,
            "last_gps": None,
            "pending_in_queue": 0,
            "threads": {},
            "remote": True,
        }
    return {
        "started_at": _runtime.get("started_at"),
        "last_sync": _runtime.get("last_sync"),
        "last_sync_error": _runtime.get("last_sync_error"),
        "last_cluster": _runtime.get("last_cluster"),
        "last_gps": _runtime.get("last_gps"),
        "pending_in_queue": pending,
        "threads": live,
    }


def _metrics_snapshot() -> dict:
    state = get_indexer_state()
    return {
        "queues": {"pending": state["pending_in_queue"], "fullres_backoff": len(_fullres_backoff)},
        "threads": state["threads"],
    }


def _rebuild_pending(batch: int = 2000) -> None:
    """Re-queue photos that were mid-pipeline when the process last stopped.

    `_pending` is in-memory only, so after a restart every photo whose
    thumbnail/work file was already generated but never processed is stuck in
    'downloading' status. Workers only process one such leftover per 10s
    timeout, which would take days for a large backlog. Re-queue any
    'downloading' photo that already has its work file on disk so the workers
    resume immediately.

    A 'downloading' row without a work file was claimed by a downloader batch
    that never came back (restart mid-batch). Nothing else moves it, so it is
    handed back to 'new'. Only safe at startup, before the downloader runs:
    later, such a row may be a batch still in flight.
    """
    reenqueued = 0
    orphans: list[str] = []
    last_rowid = 0
    while True:
        rows = get_photos_keyset("downloading", limit=batch, after_rowid=last_rowid)
        if not rows:
            break
        for row in rows:
            uid = row["uid"]
            if _work_path(uid).exists():
                _pending.put(uid)
                reenqueued += 1
            else:
                orphans.append(uid)
        last_rowid = rows[-1]["rowid"]
    released = release_download_claims(orphans)
    if released:
        log.info("rebuild_pending: handed %d interrupted downloads back to 'new'", released)
    if reenqueued:
        log.info("rebuild_pending: re-queued %d downloaded photos", reenqueued)


def _thumb_path(uid: str) -> Path:
    return settings.thumb_dir / f"{uid}.webp"


def _work_path(uid: str) -> Path:
    return settings.work_dir / f"{uid}.webp"


def _norm_bbox(bbox: list, w: int, h: int) -> list:
    x1, y1, x2, y2 = bbox
    return [x1 / w, y1 / h, (x2 - x1) / w, (y2 - y1) / h]


# --- sync loop -------------------------------------------------------------

def _deletion_grace_seconds() -> int:
    """How long a uid must stay missing before pending_removal becomes deleted.

    Deletions are only staged/confirmed by FULL scans, so the grace is
    measured in full-scan intervals — not tip-check intervals — otherwise two
    manual "sync now" presses a few minutes apart during a partial Proton
    outage would confirm-delete real photos.
    """
    try:
        full_interval = int(get_sync_config().get("full_scan_interval") or 0)
    except Exception:  # pragma: no cover
        full_interval = 0
    cadence = max(1, settings.sync_interval, full_interval)
    return max(1, settings.grace_cycles) * cadence


def _sync_once() -> None:
    """Full scan: reconcile the local index against the full remote timeline.

    This is the ONLY path that stages/confirms deletions and the only path
    that processes brand-new uids. It is called on the full-scan schedule or
    when the tip check (or an admin trigger) detects new uploads. Guarded so
    a truncated/empty remote listing can never cascade into mass false
    deletion (see the deletion threshold below).
    """
    _runtime["last_sync"] = time.time()
    _runtime["last_sync_error"] = None
    bridge = get_bridge()
    cfg = get_sync_config()

    if settings.sync_limit:
        # Limited sync (testing): fetch full metadata for the N most recent.
        items = bridge.timeline(settings.sync_limit)
        rows = _rows_from_items(items)
        new = upsert_photos(rows)
        # Skip 'gone' detection on a limited sync (would flag everything older
        # as deleted).
        log.info("sync: %d items, %d new (limited)", len(rows), new)
        return

    # Full sync: diff a cheap uid listing against the local index, then fetch
    # full metadata only for photos we haven't seen before.
    ids = bridge.timeline_ids()
    remote = {i["uid"] for i in ids}

    # Refuse to diff an empty listing: it means the bridge returned no data at
    # all (Proton hiccup), not that the user deleted every photo.
    if not remote:
        raise BridgeError("timeline listing empty; refusing to diff")

    with _db_conn() as conn:
        # Exclude pending_removal/deleted rows so a recovered uid re-enters
        # `new_uids` and hits the ON CONFLICT reclaim path in upsert_photos.
        stored = {r["uid"] for r in conn.execute(
            "SELECT uid FROM photos WHERE status NOT IN ('pending_removal','deleted')"
        )}
        local_active = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE status NOT IN ('pending_removal','deleted')"
        ).fetchone()[0]

    # Deletion safety: if the remote listing is a fraction of what we have
    # locally, it's almost certainly truncated (Proton incident) — skip the
    # whole diff rather than stage tens of thousands of false deletions.
    if len(remote) < (1 - cfg["deletion_threshold"]) * local_active:
        log.warning(
            "sync skipped: remote=%d < (1-%.3f)*local_active=%d "
            "(possible truncated listing); skipping sync without staging "
            "deletions or processing new uids",
            len(remote), cfg["deletion_threshold"], local_active,
        )
        return

    new_uids = sorted(remote - stored)
    gone = sorted(stored - remote)

    # Two-phase deletion with grace period (issue from Sep 1 Proton outage):
    # stale timeline listings can briefly drop uids, which would otherwise
    # cascade into a mass false-deletion. Stage them as pending_removal first;
    # confirm_deletions() promotes them to 'deleted' only after
    # grace_cycles * SYNC_INTERVAL seconds have elapsed without the uid
    # coming back. If the uid reappears in `remote` before then, the
    # upsert_photos reclaim path resets it to 'new' (and clears was_deleted_at).
    grace_seconds = _deletion_grace_seconds()
    if gone:
        staged = mark_pending_removal(gone)
        confirmed = confirm_deletions(grace_seconds=grace_seconds)
        log.info(
            "sync: %d missing → %d newly pending_removal, %d confirmed deleted "
            "(grace=%ds, %d still in grace)",
            len(gone), staged, confirmed, grace_seconds,
            len(gone) - staged - confirmed,
        )
    else:
        # No new deletions this scan, but previously-staged rows may have
        # passed their grace window. Sweep unconditionally so a full scan
        # that finds zero new `gone` still confirms old pending_removal rows
        # (otherwise they'd stay stuck until a scan with new deletions).
        confirmed = confirm_deletions(grace_seconds=grace_seconds)
        if confirmed:
            log.info("sync: %d confirmed deleted (grace=%ds)", confirmed, grace_seconds)

    if new_uids:
        # Fetch metadata in bounded batches (reclaim_deleted.py does the same):
        # a first sync used to POST every uid at once and hold the whole
        # timeline twice in memory before a single multi-minute commit.
        new = 0
        for start in range(0, len(new_uids), NODES_BATCH):
            batch = new_uids[start : start + NODES_BATCH]
            rows = _rows_from_items(bridge.nodes(batch))
            new += upsert_photos(rows)
        log.info("sync: %d remote, %d new, %d gone", len(remote), new, len(gone))
    else:
        log.info("sync: %d remote, no new, %d gone", len(remote), len(gone))

    kinds = {i["uid"]: i["tags"] for i in ids if "tags" in i}  # an older bridge sends none
    if kinds:
        changed = set_photo_kinds(kinds)
        if changed:
            log.info("sync: Proton categories updated for %d photos", changed)

    # Retry photos that failed previously, but respect the retry budget so a
    # permanently-failing row isn't resurrected forever (reset_stuck_fullres
    # parks rows at retry_count >= MAX_RETRY_PARK).
    with _db_conn() as conn:
        conn.execute(
            "UPDATE photos SET status='new' WHERE status='error' "
            "AND (retry_count IS NULL OR retry_count < ?)",
            (MAX_RETRY_PARK,),
        )

    # DEMO_MODE only: inject GPS/place from the fixture so the Places view
    # works out of the box. No-op outside demo mode.
    if os.environ.get("DEMO_MODE", "").strip().lower() in ("1", "true", "yes", "on"):
        try:
            from demo import apply_demo_gps
            apply_demo_gps()
        except Exception as exc:  # pragma: no cover
            log.warning("demo gps inject failed: %s", exc)


def _rows_from_items(items: list[dict]) -> list[dict]:
    rows = []
    for item in items:
        if item.get("missing"):
            continue
        rows.append(
            {
                "uid": item["uid"],
                "name": item.get("name"),
                "media_type": item.get("mediaType"),
                "capture_time": _epoch(item.get("captureTime")),
                "sha1": item.get("sha1"),
                "albums": item.get("albums") or [],
            }
        )
    return rows


def _epoch(ts) -> int | None:
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return int(ts)
    try:
        import datetime as _dt

        return int(_dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp())
    except Exception:
        return None


@contextmanager
def _db_conn():
    import sqlite3

    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# --- downloader ------------------------------------------------------------

_DOWNLOAD_ERROR_PAUSE_SEC = 5.0


def _downloader_tick(bridge) -> float:
    """One downloader iteration. Returns how long the loop should sleep.

    Bridge failures used to flag the whole claimed batch as `error` and
    retry immediately: during a Proton incident that flipped a 200k backlog
    to `error` in minutes (one commit per photo) while hammering the bridge.
    Transient statuses (429/5xx) now hand the claims back to `new` and pause
    for the upstream Retry-After; other failures are batched into one commit
    and paced.
    """
    photos = get_photos("new", limit=settings.thumbnails_batch)
    if not photos:
        return 5.0
    uids = [r["uid"] for r in photos]
    # One UPDATE ... RETURNING claims the whole batch instead of N
    # separate per-uid connections/commits; only the uids that were
    # actually 'new' come back.
    claimed = claim_photos_for_download(uids)
    if not claimed:
        return 5.0
    try:
        resp = bridge.thumbnails(claimed)
    except BridgeTransientError as exc:
        telemetry.count_error("download_transient")
        released = release_download_claims(claimed)
        pause = min(600.0, max(exc.retry_after_sec, 30.0))
        log.warning(
            "thumbnail batch transient %s; released %d claims, pausing %.0fs",
            exc.status_code, released, pause,
        )
        return pause
    except Exception as exc:
        telemetry.count_error("download")
        log.warning("thumbnail batch failed: %s", exc)
        set_photos_error(claimed, str(exc)[:300])
        return _DOWNLOAD_ERROR_PAUSE_SEC
    unanswered = set(claimed)
    for r in resp.get("results", []):
        uid = r.get("uid")
        if not uid:
            continue
        unanswered.discard(uid)
        if r.get("ok"):
            _pending.put(uid)
        else:
            err = r.get("error", "thumbnail unavailable")
            if "no image preview" in str(err).lower():
                # No server-side preview. Both HEIC/HEIF images AND
                # videos get routed to the fullres loop: the loop
                # dispatches on media_type to either decode-with-Pillow
                # or extract-a-frame-with-ffmpeg.
                if _is_image(uid) or _is_video(uid):
                    set_photo_full(uid)
                else:
                    set_photo_done(uid, "", None, None)
            else:
                telemetry.count_error("thumbnail")
                set_photo_error(uid, str(err)[:300])
    if unanswered:
        # A claimed uid the bridge never reported on would stay 'downloading'
        # for good; as an error it is retried by the next full scans.
        telemetry.count_error("thumbnail")
        set_photos_error(sorted(unanswered), "no thumbnail result from bridge")
    return 0.0


def _downloader_loop() -> None:
    bridge = get_bridge()
    while True:
        try:
            pause = _downloader_tick(bridge)
            if pause > 0:
                time.sleep(pause)
        except Exception as exc:  # pragma: no cover
            log.exception("downloader loop error: %s", exc)
            time.sleep(10)


# --- recognition worker ---------------------------------------------------

def _mark_error(uid: str, exc: BaseException) -> None:
    """Flag a photo as errored without letting the flagging itself raise.

    Called from ``except`` handlers. When the failure was a locked database,
    this write hits the same lock; an exception escaping here used to end the
    worker thread for good. The row keeps its current status and is retried.
    """
    try:
        set_photo_error(uid, str(exc)[:300])
    except Exception as mark_exc:
        log.warning("could not flag %s as error (%s); it will be retried", uid, mark_exc)


_IDLE_FALLBACK_SCAN = 50

# Idle model release. The sessions load on the first photo and used to stay
# for the life of the process: a library that receives a few photos a week
# held ~1 GB of model memory around the clock.
_last_work_ts = 0.0
_models_idle_lock = threading.Lock()


def _note_work() -> None:
    global _last_work_ts
    _last_work_ts = time.time()


def _release_idle_models(now: float | None = None) -> bool:
    """Unload CLIP and InsightFace once no photo has been processed for a while."""
    global _last_work_ts
    limit = settings.model_idle_unload_sec
    if limit <= 0 or not _last_work_ts:
        return False
    now = time.time() if now is None else now
    if now - _last_work_ts < limit or _pending.qsize():
        return False
    if not _models_idle_lock.acquire(blocking=False):
        return False
    try:
        import clip
        import faces

        released = clip.unload()
        released = faces.unload() or released
        _last_work_ts = 0.0
        if not released:
            return False
        gc.collect()
        _trim_heap()
        log.info("released idle ML models after %ds without work", int(limit))
        return True
    finally:
        _models_idle_lock.release()


def _trim_heap() -> None:
    """Ask glibc to hand freed pages back to the OS (no-op elsewhere)."""
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


def _worker_loop() -> None:
    while True:
        try:
            uids = _next_work_batch()
        except Exception as exc:  # pragma: no cover
            log.exception("worker queue error: %s", exc)
            time.sleep(5)
            continue
        if not uids:
            try:
                _release_idle_models()
            except Exception:  # pragma: no cover - never let housekeeping stop a worker
                log.warning("idle model release failed", exc_info=True)
            time.sleep(5)
            continue
        _note_work()
        try:
            _process_batch(uids)
        except Exception as exc:
            telemetry.count_error("worker")
            for uid in uids:
                telemetry.record_photo(None, False)
                log.exception("failed processing %s: %s", uid, exc)
                _mark_error(uid, exc)


def _next_work_batch() -> list[str]:
    """Pull the next slice of photos for one worker iteration.

    Deep pending queue → micro-batch: take up to ``clip_batch_size`` uids so
    their CLIP vectors are computed in a single session.run, which reuses
    per-core work on CPU (issue #98). Shallow queues stay at batch=1 — an
    interactive reclaim is likely in flight, and keeping that latency low
    beats stacking the ONNX call.
    """
    if (
        settings.clip_batch_size > 1
        and _pending.qsize() >= settings.clip_batch_queue_depth
    ):
        uids: list[str] = []
        while len(uids) < settings.clip_batch_size:
            try:
                uids.append(_pending.get_nowait())
            except queue.Empty:
                break
        return uids
    try:
        return [_pending.get(timeout=10)]
    except queue.Empty:
        # No queued thumbnails; pick any 'downloading' photo left over
        # from a previous run and reprocess it.
        # Only rows whose thumbnail is already on disk: the downloader marks
        # a photo 'downloading' BEFORE the bridge call, so the newest such
        # rows are still in flight. Claiming one flagged it "work file
        # missing" and it waited for the next full scan.
        for row in get_photos("downloading", limit=_IDLE_FALLBACK_SCAN):
            if _work_path(row["uid"]).exists():
                return [row["uid"]]
        return []


def _process_batch(uids: list[str]) -> None:
    """Process a slice of photos, sharing one CLIP session.run for the batch.

    Faces stay per-photo inside ``_process_one`` — InsightFace already
    batches detections in a single app.get() call, so there is nothing to
    gain from hoisting it up. Only the CLIP step is merged.
    """
    batch_start = time.perf_counter()
    decoded: dict[str, Image.Image] = {}
    for uid in uids:
        work = _work_path(uid)
        if not work.exists():
            continue
        try:
            with Image.open(work) as img:
                decoded[uid] = _oriented(img).convert("RGB")
        except Exception as exc:  # pragma: no cover
            telemetry.count_error("decode")
            log.warning("could not decode %s: %s", uid, exc)

    # Reclaim fast-path: photos that already have a CLIP vector (re-processed
    # after a false deletion) must not re-run the embedding — same skip the
    # per-photo path uses, but applied once up front so the batch only pays
    # for uids that actually need one.
    embed_map: dict[str, np.ndarray] = {}
    need = [(uid, img) for uid, img in decoded.items() if not clip_exists(uid)]
    if need:
        vecs = embed_batch([img for _, img in need])
        if vecs is not None:
            embed_map = dict(zip((uid for uid, _ in need), vecs))

    batch_share = (time.perf_counter() - batch_start) / max(1, len(uids))
    for uid in uids:
        start = time.perf_counter()
        try:
            processed = _process_one(uid, work_img=decoded.get(uid), clip_vec=embed_map.get(uid))
            # None: another worker won the claim, so this one processed nothing.
            if processed is not None:
                telemetry.record_photo(batch_share + time.perf_counter() - start, processed)
        except Exception as exc:  # pragma: no cover
            telemetry.record_photo(batch_share + time.perf_counter() - start, False)
            telemetry.count_error("process")
            log.exception("failed processing %s: %s", uid, exc)
            _mark_error(uid, exc)


def _process_one(
    uid: str,
    work_img: Image.Image | None = None,
    clip_vec: np.ndarray | None = None,
) -> bool | None:
    """Returns True when processed, False when flagged as an error, None on a lost claim."""
    work = _work_path(uid)
    # Warm the person-means cache before opening the transaction: a cold
    # first load issues its own store calls, and those must not run inside
    # the per-photo transaction below.
    try:
        _person_means_cached()
    except Exception:  # pragma: no cover - match_person degrades to None
        log.warning("person-means warm-up failed", exc_info=True)

    # Inference runs OUTSIDE any transaction. Holding BEGIN IMMEDIATE across
    # face detection and CLIP kept the single SQLite writer lock for seconds
    # per photo: the workers were serialized on it and every other writer
    # (downloader claims, API logins, favourites) queued behind inference,
    # up to the 30 s busy_timeout. The photo stays 'downloading' while we
    # compute, so a crash here needs no recovery; the claim below is still
    # the only thing that decides which worker's result is kept.
    if not work.exists():
        with transaction() as conn:
            if not claim_photo_for_processing(uid, conn):
                raise TransactionRollback
            set_photo_error(uid, "work file missing", conn=conn)
            return False
        return None

    if work_img is not None:
        rgb = work_img
    else:
        with Image.open(work) as img:
            rgb = _oriented(img).convert("RGB")
    w, h = rgb.size

    # Re-processing a photo (e.g. a reclaimed photo that was falsely marked
    # deleted and is being restored) must not re-run the expensive face
    # detector nor leave duplicate face rows behind. If this photo already
    # has faces from a previous run, keep them — they are still valid, and
    # skipping detection is exactly what makes reclaiming ~79k photos fast.
    faces: list[dict] = []
    had_faces = bool(count_faces_for_photo(uid))
    if not had_faces:
        arr = np.asarray(rgb)
        bgr = arr[:, :, ::-1].copy()  # PIL -> OpenCV BGR
        faces = detect_faces(bgr)
        for f in faces:
            # Assign straight to an existing person when their mean
            # embedding matches, so a known face never sits unassigned and
            # can't spawn a duplicate-person cluster. Unmatched faces stay
            # NULL for the cluster loop / manual review.
            f["person_id"] = match_person(f["embedding"].tobytes(), settings.face_sim_threshold)

    # Clip embedding: recompute only when the photo has none yet (same
    # reclaim fast-path as faces above). In batch mode ``_process_batch``
    # hands a precomputed vector in; a uid it skipped (already-held clip,
    # failed decode) falls back to this single-image check instead.
    if clip_vec is None and not clip_exists(uid):
        clip_vec = embed_pil(rgb)

    # One short transaction per photo: the claim, every per-face insert, the
    # clip insert and the final 'done' mark commit together. A lost claim
    # raises TransactionRollback (the computed result is discarded and the
    # other worker's stands); any other exception rolls everything back and
    # the photo keeps its prior status.
    with transaction() as conn:
        if not claim_photo_for_processing(uid, conn):
            raise TransactionRollback

        # GPS/place is enriched by the gps loop (subprocess) — never geocode
        # from a worker thread: reverse_geocoder forks a multiprocessing pool
        # which deadlocks inside the app's threaded process.
        photo = _photo_row(uid, conn)
        gps = (
            (photo["gps_lat"], photo["gps_lng"])
            if photo and photo["gps_lat"] is not None
            else None
        )
        place = photo["place"] if photo else None

        # Re-check under the write lock: faces may have appeared since the
        # unlocked read above.
        existing_faces = count_faces_for_photo(uid, conn)
        matched = 0
        if existing_faces:
            face_count = existing_faces
        else:
            face_count = len(faces)
            # The person-means cache can name a person an API merge/delete
            # removed since it was built; inserting that id would fail the
            # foreign key and roll the whole photo back.
            live = _live_person_ids({f["person_id"] for f in faces if f.get("person_id") is not None}, conn)
            for f in faces:
                person_id = f.get("person_id") if f.get("person_id") in live else None
                if person_id is not None:
                    matched += 1
                insert_face(
                    photo_uid=uid,
                    person_id=person_id,
                    confidence=f["confidence"],
                    bbox=_norm_bbox(f["bbox"], w, h),
                    embedding=f["embedding"].tobytes(),
                    conn=conn,
                )

        if clip_vec is not None:
            insert_clip(uid, clip_vec.tobytes(), conn=conn)

        final = _thumb_path(uid)
        set_photo_done(uid, final.name, gps, place, conn=conn)
        # Last step before the commit, so a failed write above leaves the
        # work file in place for the retry.
        work.replace(final)

        # Mark sidecar dirty when new faces or clips were added
        if not existing_faces or clip_vec is not None:
            _sidcar_mark_dirty()

        log.debug(
            "processed %s: %d faces (kept=%d, matched=%d), clip=%s",
            uid, face_count, bool(existing_faces), matched,
            clip_vec is not None,
        )
        return True
    return None


def _live_person_ids(ids: set[int], conn) -> set[int]:
    if not ids:
        return set()
    marks = ",".join("?" * len(ids))
    rows = conn.execute(f"SELECT id FROM people WHERE id IN ({marks})", tuple(ids)).fetchall()
    return {r[0] for r in rows}


def _photo_row(uid: str, conn=None):
    if conn is not None:
        return conn.execute("SELECT * FROM photos WHERE uid=?", (uid,)).fetchone()
    with _db_conn() as conn:
        return conn.execute("SELECT * FROM photos WHERE uid=?", (uid,)).fetchone()


def _is_image(uid: str) -> bool:
    row = _photo_row(uid)
    return bool(row and row["media_type"] and str(row["media_type"]).startswith("image/"))


def _is_video(uid: str) -> bool:
    row = _photo_row(uid)
    return bool(row and row["media_type"] and str(row["media_type"]).startswith("video/"))


# --- fullres loop (local thumbnails for images without server preview) ----

def _fullres_loop() -> None:
    """Download full-res photos that lack a server preview and generate a thumbnail.

    Two strategies, dispatched on media_type:

    - **Image** (HEIC/HEIF and anything Pillow+heif can decode): download full-res
      bytes once, decode with Pillow, downscale to 512px WebP. Full-res is
      discarded. The thumbnail then flows through the normal worker pipeline
      (CLIP + face detection).

    - **Video**: download the full-res video once, extract a mid-roll poster
      frame via ffmpeg, downscale to 512px WebP, and read the duration via
      ffprobe. Videos skip CLIP/faces and are marked done immediately.

    In both cases the full-res bytes are deleted after processing; only the
    small thumbnail (or for videos, the poster) is kept on disk.
    """
    while True:
        try:
            # Prune expired backoff entries and pick the next photo, skipping
            # any uid we failed recently. Without this the loop retries the
            # same stuck videos every few minutes, holding a bridge download
            # queue slot each time and starving interactive full-res requests.
            now = time.time()
            for uid_ in [u for u, t in _fullres_backoff.items() if t <= now]:
                del _fullres_backoff[uid_]
            uid = _fullres_pick_next(now)
            if uid is None:
                # Crash recovery: any photo stuck in 'fullres' gets retried.
                stuck = get_photos("fullres", limit=1)
                if not stuck:
                    time.sleep(5)
                    continue
                uid = stuck[0]["uid"]
            if not claim_photo_for_full(uid):
                time.sleep(5)
                continue

            bridge = get_bridge()
            tmp = settings.work_dir / f"{uid}.download"
            job = telemetry.JobRun("fullres")
            try:
                resp = bridge.full_photo(uid)
                try:
                    resp.raise_for_status()
                    with open(tmp, "wb") as fh:
                        for chunk in resp.iter_bytes(1 << 16):
                            fh.write(chunk)
                finally:
                    resp.close()

                if _is_video(uid):
                    _video_poster(tmp, uid)
                    tmp.unlink(missing_ok=True)
                    log.info("fullres: generated video poster for %s", uid)
                    with _db_conn() as conn:
                        conn.execute(
                            "UPDATE photos SET status='done', thumb_path=?, processed_at=?, error=NULL WHERE uid=?",
                            (_thumb_path(uid).name, int(time.time()), uid),
                        )
                else:
                    gps = _extract_exif_gps(tmp)
                    if gps:
                        set_photo_gps(uid, gps[0], gps[1])
                        log.info("fullres: extracted EXIF GPS %s for %s", gps, uid)
                    _resize_to_thumb(tmp, _work_path(uid))
                    log.info("fullres: generated thumbnail for %s", uid)
                    tmp.unlink(missing_ok=True)
                    # Hand off to the normal worker pipeline.
                    with _db_conn() as conn:
                        conn.execute(
                            "UPDATE photos SET status='downloading' WHERE uid=?", (uid,)
                        )
                    _pending.put(uid)

                job.finish()
                # Pace the backlog drain. Full-res downloads (especially videos)
                # are large and the SDK's internal block requests bypass the
                # bridge's rate limiter, so back-to-back items saturate a home
                # connection (NAT-table exhaustion shows up as cloudflared QUIC
                # timeouts). Sleep between successful items to bound throughput.
                time.sleep(settings.fullres_drain_interval_sec)
            except BridgeTransientError as exc:
                job.finish("transient")
                # Bridge returned 429/502/503 — back off rather than failing
                # the row. Release the claim (set status back to 'full' so
                # other rows can be tried in the meantime; the startup reset
                # hook + periodic resets will retry). Sleep at least the
                # upstream's Retry-After hint, otherwise a sensible default.
                log.warning(
                    "fullres transient %s for %s; sleeping %.0fs before retry",
                    exc.status_code, uid, exc.retry_after_sec,
                )
                tmp.unlink(missing_ok=True)
                _fullres_backoff[uid] = time.time() + settings.fullres_backoff_sec
                with _db_conn() as conn:
                    conn.execute(
                        "UPDATE photos SET status='full', processed_at=?, error=NULL WHERE uid=?",
                        (int(time.time()), uid),
                    )
                # Default to 30s when no Retry-After is supplied; clamp to the
                # same 600s ceiling we use in the bridge parser.
                time.sleep(min(600.0, max(exc.retry_after_sec, 30.0)))
            except Exception as exc:
                job.finish("error")
                log.warning("fullres failed for %s: %s", uid, exc)
                tmp.unlink(missing_ok=True)
                _fullres_backoff[uid] = time.time() + settings.fullres_backoff_sec
                set_photo_error(uid, str(exc)[:300])
                # Pace the failure path too: a bridge answering 500 for
                # every item must not burn through the whole backlog (one
                # commit each) at full request rate.
                time.sleep(min(60.0, max(1.0, float(settings.fullres_drain_interval_sec))))
        except Exception as exc:  # pragma: no cover
            telemetry.count_error("fullres")
            log.exception("fullres loop error: %s", exc)
            time.sleep(10)


_FULLRES_PICK_PAGE = 50
_FULLRES_PICK_MAX_PAGES = 40


def _fullres_pick_next(now: float) -> str | None:
    """Next `full` uid not currently backed off, paging past a backed-off head.

    `get_photos` orders oldest-first, so once the 50 oldest rows are all in
    backoff the loop used to re-read the same page every 5 s and make zero
    progress for the whole backoff window — even with thousands of healthy
    rows queued behind them. Page through (bounded) until a candidate shows.
    """
    for page in range(_FULLRES_PICK_MAX_PAGES):
        rows = get_photos("full", limit=_FULLRES_PICK_PAGE, offset=page * _FULLRES_PICK_PAGE)
        if not rows:
            return None
        for row in rows:
            if _fullres_backoff.get(row["uid"], 0) <= now:
                return row["uid"]
        if len(rows) < _FULLRES_PICK_PAGE:
            return None
    return None


def _video_poster(src: Path, uid: str) -> None:
    """Extract a poster frame from a video and write it as 512px WebP.

    Picks the seek point at ~10% of the duration (skips black leader frames
    common in phone-captured video). Reads the duration via ffprobe so the UI
    can show the clip length. Requires ``ffmpeg`` and ``ffprobe`` on PATH
    (the app Dockerfile installs both).
    """
    import subprocess

    # Probe duration first — ffmpeg can do it too but ffprobe is more robust
    # against truncated files and reports the container-format duration.
    duration_sec: float | None = None
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(src),
            ],
            capture_output=True, text=True, timeout=60,
        )
        if out.returncode == 0 and out.stdout.strip():
            duration_sec = float(out.stdout.strip())
    except Exception as exc:  # pragma: no cover
        log.warning("ffprobe failed for %s: %s", uid, exc)

    # Seek to ~10% in — avoids 0-second black first frames typical of phone video.
    seek: list[str] = []
    if duration_sec and duration_sec > 1:
        seek = ["-ss", f"{duration_sec * 0.1:.2f}"]

    dest = _thumb_path(uid)
    # Build the poster beside its final name and move it into place: the
    # thumbnail cache never holds a half-written file, and a run that wrote
    # nothing fails here instead of leaving a 'done' row with no thumbnail.
    frame = dest.with_name(dest.stem + ".poster-tmp" + dest.suffix)
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        *seek, "-i", str(src),
        "-frames:v", "1",
        "-vf", "scale='min(512,iw)':'min(512,ih)':force_original_aspect_ratio=decrease",
        "-update", "1",  # write a single image file, not a mov/mjpeg
        "-q:v", "5",      # mjpeg quality (we re-encode to WebP next, this is just a fast frame)
        str(frame),
    ]
    try:
        subprocess.run(cmd, check=True, timeout=120)
        if not frame.exists() or frame.stat().st_size == 0:
            raise RuntimeError("ffmpeg exited 0 but wrote no poster frame")
        # Re-encode the extracted frame as actual WebP (ffmpeg's webp muxer is
        # slow; using Pillow matches the image-thumb pipeline for cache uniformity).
        from PIL import Image
        with Image.open(frame) as img:
            img = img.convert("RGB")
            img.save(frame, format="WEBP", quality=82, method=settings.webp_method)
        frame.replace(dest)
    finally:
        frame.unlink(missing_ok=True)

    if duration_sec is not None:
        set_photo_duration(uid, duration_sec)


def _resize_to_thumb(src: Path, dest: Path, max_side: int = 512) -> None:
    """Decode src (any Pillow format incl. HEIC) and write a max-512px WebP.

    WebP gives us ~30% smaller thumbs than JPEG at comparable visual quality,
    and the API endpoint serves ``image/webp`` natively — so the bytes and the
    extension finally match.
    """
    from PIL import Image

    try:
        from pillow_heif import register_heif_opener

        register_heif_opener()
    except Exception:  # pragma: no cover
        pass
    with Image.open(src) as img:
        # Apply the EXIF Orientation tag BEFORE downscaling: the WebP output
        # carries no EXIF, so a rotation that is not baked into the pixels
        # here is lost forever (sideways thumbnails, and RetinaFace then runs
        # on a rotated frame and misses most faces).
        img = _oriented(img)
        img.thumbnail((max_side, max_side))
        img = img.convert("RGB")
        img.save(dest, format="WEBP", quality=82, method=settings.webp_method)


def _oriented(img):
    """Return `img` with its EXIF Orientation applied (no-op without the tag)."""
    from PIL import ImageOps

    try:
        out = ImageOps.exif_transpose(img)
    except Exception:  # pragma: no cover - corrupt EXIF must never fail a decode
        return img
    return out if out is not None else img


def _extract_exif_gps(path: Path) -> tuple[float, float] | None:
    """Read GPS coordinates from a photo's EXIF (HEIC/JPG), or None.

    The fullres loop downloads original bytes that still carry EXIF; the
    WebP thumbnail conversion strips it. Extract the coordinates here so
    GPS survives even though the original is deleted afterwards.
    """
    from PIL import ExifTags, Image

    try:
        from pillow_heif import register_heif_opener

        register_heif_opener()
    except Exception:  # pragma: no cover
        pass
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            if not exif:
                return None
            gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
            if not gps_ifd:
                return None
            gps = {ExifTags.GPSTAGS.get(k, k): v for k, v in gps_ifd.items()}
            lat = _exif_gps_to_deg(gps.get("GPSLatitude"), gps.get("GPSLatitudeRef"))
            lng = _exif_gps_to_deg(gps.get("GPSLongitude"), gps.get("GPSLongitudeRef"))
            if lat is None or lng is None:
                return None
            return (lat, lng)
    except Exception:  # pragma: no cover
        return None


def _exif_gps_to_deg(value, ref: str | None) -> float | None:
    """Convert an EXIF (deg, min, sec) rational tuple to decimal degrees."""
    if not value or len(value) != 3:
        return None
    try:
        deg, minutes, sec = (float(v) for v in value)
    except (TypeError, ValueError):
        return None
    result = deg + minutes / 60.0 + sec / 3600.0
    if ref in ("S", "W"):
        result = -result
    return result


# --- cluster loop ----------------------------------------------------------

_sidcar_seen_generation: int | None = None


def _cluster_tick() -> None:
    """One clustering pass; marks the sidecar dirty only if people changed.

    The sidecar carries each face's person_id, so it must follow clustering
    here and merges/assignments made through the API (which bump the shared
    people generation). It used to be marked dirty on every tick, which on an
    idle library re-read every face and clip row and rewrote ~500 MB of
    sidecar files every CLUSTER_INTERVAL for nothing.
    """
    global _sidcar_seen_generation
    with telemetry.job_run("cluster"):
        created = cluster_once(settings.cluster_max_faces)
        # Sweep placeholder rows left empty by face deletions/reassignments.
        gc = delete_empty_people()
    if gc:
        log.info("swept %d empty people rows", gc)
    _runtime["last_cluster"] = time.time()
    generation = current_cache_generation()
    if created or gc or generation != _sidcar_seen_generation:
        _sidcar_seen_generation = generation
        _sidcar_mark_dirty()


def _cluster_loop() -> None:
    while True:
        time.sleep(settings.cluster_interval)
        try:
            _cluster_tick()
        except Exception as exc:  # pragma: no cover
            log.exception("cluster loop error: %s", exc)


# --- albums sync ----------------------------------------------------------

def _albums_loop() -> None:
    while True:
        try:
            _sync_albums_once()
        except BridgeTransientError as exc:
            log.warning("albums sync skipped: Proton unavailable (%s)", exc.status_code)
        except Exception as exc:  # pragma: no cover
            log.exception("albums sync error: %s", exc)
        time.sleep(settings.sync_interval)


def _sync_albums_once() -> int:
    """Fetch album names from the bridge and reconcile local covers/counts."""
    with telemetry.job_run("albums") as run:
        try:
            data = get_bridge().albums()
            albums = data.get("albums", []) if isinstance(data, dict) else data
        except Exception as exc:
            run.fail()
            log.warning("albums fetch failed: %s", exc)
            return 0
        if not albums:
            return 0
        t0 = time.monotonic()
        n = sync_albums(albums)
        log.info("albums: synced %d albums in %.2fs", n, time.monotonic() - t0)
        return n


_STALE_TEMP_AGE_SEC = 3600
_STALE_TEMP_GLOBS = (
    ("work", "*.download"),   # full-size downloads (whole videos) cut off by a kill
    ("work", "*.gps"),        # EXIF probe downloads
    ("thumbs", "*.poster-tmp.*"),
    ("index", "*.tmp.*"),     # sidecar staging files
    ("backups", "*.partial"),
)


def sweep_stale_temp_files(now: float | None = None) -> int:
    """Delete temp files a killed run left behind. Returns how many were removed.

    Every one of these is written and then renamed or deleted by the code
    that created it; one that is still there an hour later has no owner. A
    full-size video download cut off by a restart otherwise stays on the
    data volume forever.
    """
    now = time.time() if now is None else now
    roots = {
        "work": settings.work_dir,
        "thumbs": settings.thumb_dir,
        "index": _sidecar_dir(),
        "backups": settings.backup_dir,
    }
    removed = 0
    for key, pattern in _STALE_TEMP_GLOBS:
        root = roots[key]
        if not root.exists():
            continue
        for path in root.glob(pattern):
            try:
                if path.is_file() and now - path.stat().st_mtime > _STALE_TEMP_AGE_SEC:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
    return removed


# --- public entry point ----------------------------------------------------

_SUPERVISOR_RESTART_SEC = 5.0


def _supervised(loop):
    """Wrap a thread's loop so an escaped exception restarts it instead of ending the thread.

    Every loop already catches its own errors; this is the backstop for the
    ones that slip through (an ``except`` handler that itself raises, a bad
    config value read outside a ``try``). Nothing else restarts a dead
    daemon thread, and the container keeps reporting "Up" without it.
    """
    def run() -> None:
        while True:
            try:
                loop()
                return
            except Exception:
                telemetry.count_error("thread_restart")
                log.exception(
                    "%s thread crashed; restarting in %.0fs",
                    threading.current_thread().name, _SUPERVISOR_RESTART_SEC,
                )
                time.sleep(_SUPERVISOR_RESTART_SEC)
    return run


def start() -> list[threading.Thread]:
    """Start all background threads. Returns the started threads."""
    init_db()
    _runtime["started_at"] = time.time()
    # Recover photos stuck in 'processing' from a previous crash/hang.
    with _db_conn() as conn:
        conn.execute("UPDATE photos SET status='downloading' WHERE status='processing'")
        # Any photo parked mid-download in 'fullres' from a previous crash must
        # go back to 'full' so claim_photo_for_full() (which requires
        # status='full') can pick it up again.
        conn.execute("UPDATE photos SET status='full' WHERE status='fullres'")
    try:
        n = backfill_fullres_images()
        if n:
            log.info("backfilled %d image photos for local thumbnail generation", n)
    except Exception as exc:  # pragma: no cover
        log.warning("fullres backfill failed: %s", exc)
    # Unstick videos (and any other media) that have been parked in
    # status='full' for too long. Triggered on every startup so a bridge
    # outage (e.g. the Sep 1 partial outage that left 2,286 videos stuck)
    # drains automatically when the bridge recovers.
    try:
        requeued, parked = reset_stuck_fullres(retry_after_sec=settings.fullres_retry_after_sec)
        if requeued or parked:
            log.info(
                "stuck full-res recovery: %d re-queued, %d parked as error",
                requeued, parked,
            )
    except Exception as exc:  # pragma: no cover
        log.warning("stuck fullres recovery failed: %s", exc)
    try:
        swept = sweep_stale_temp_files()
        if swept:
            log.info("removed %d leftover temp files from an earlier run", swept)
    except Exception as exc:  # pragma: no cover
        log.warning("temp file sweep failed: %s", exc)
    _rebuild_pending()
    try:
        _sync_albums_once()
    except Exception as exc:  # pragma: no cover
        log.warning("initial albums sync failed: %s", exc)
    threads = [
        threading.Thread(target=_supervised(_sync_loop), name="sync", daemon=True),
        threading.Thread(target=_supervised(_downloader_loop), name="downloader", daemon=True),
        threading.Thread(target=_supervised(_fullres_loop), name="fullres", daemon=True),
        threading.Thread(target=_supervised(_cluster_loop), name="cluster", daemon=True),
        threading.Thread(target=_supervised(_gps_loop), name="gps", daemon=True),
        threading.Thread(target=_supervised(_albums_loop), name="albums", daemon=True),
        threading.Thread(target=_supervised(_sidecar_loop), name="sidecar", daemon=True),
        threading.Thread(target=_supervised(_clip_backfill_loop), name="clip-backfill", daemon=True),
    ]
    if settings.ocr_enabled:
        import ocr

        if ocr.available():
            threads.append(threading.Thread(target=_supervised(_ocr_loop), name="ocr", daemon=True))
        else:
            log.warning("OCR_ENABLED=1 but %s is incomplete; text in photos is not read", settings.models_dir / "ocr")
    for i in range(settings.workers):
        threads.append(threading.Thread(target=_supervised(_worker_loop), name=f"worker-{i}", daemon=True))
    for t in threads:
        t.start()
    _record_threads(threads)
    telemetry.watch_indexer(_metrics_snapshot)
    log.info("indexer started with %d workers", settings.workers)
    return threads


def _run_full_scan_and_cleanup() -> None:
    """Run a full scan then purge thumbnails for confirmed-deleted rows."""
    with telemetry.job_run("sync"):
        # Taken before the scan, so a change made during it is seen afterwards.
        cursor = None if event_cursor() else _latest_event_cursor()
        _sync_once()
        if cursor:
            set_event_cursor(cursor)
        try:
            cleanup_deleted()
        except Exception as exc:  # pragma: no cover
            log.warning("cleanup_deleted failed: %s", exc)


_SYNC_FIRST_WAIT_SEC = 5.0
_SYNC_MIN_WAIT_SEC = 30.0


def _sync_wait_seconds(cfg: dict | None, last_full: float | None, first_pass: bool) -> float:
    """How long the sync loop sleeps before its next pass.

    - A library that has never been scanned starts almost immediately on the
      first pass; it used to wait a whole SYNC_INTERVAL with an empty UI.
    - An overdue full scan is never retried faster than _SYNC_MIN_WAIT_SEC.
      The old ``max(0, remaining)`` returned 0 when overdue, so with auto-sync
      off (or a scan failing fast) the loop spun at 100% CPU.
    """
    interval = float(settings.sync_interval)
    if first_pass and last_full is None:
        return min(interval, _SYNC_FIRST_WAIT_SEC)
    if cfg and cfg.get("full_scan_interval", 0) > 0 and last_full is not None:
        remaining = cfg["full_scan_interval"] - (time.time() - last_full)
        return min(interval, max(_SYNC_MIN_WAIT_SEC, remaining))
    return interval


def _sync_loop() -> None:
    first_pass = True
    while True:
        # Decide how long to sleep before the next wakeup. When a full scan is
        # scheduled, wake at the earlier of (next full-scan deadline, tip
        # interval) so we don't oversleep the scan; otherwise just the tip
        # interval.
        try:
            cfg = get_sync_config()
            last_full = cfg.get("last_full_scan")
        except Exception:
            cfg = None
            last_full = None
        timeout = _sync_wait_seconds(cfg, last_full, first_pass)
        first_pass = False

        triggered = _sync_wakeup.wait(timeout=timeout)
        _sync_wakeup.clear()

        try:
            cfg = get_sync_config()
        except Exception as exc:  # pragma: no cover
            log.exception("sync config load failed: %s", exc)
            _runtime["last_sync_error"] = f"{type(exc).__name__}: {exc}"
            continue

        now = time.time()
        last_full = cfg.get("last_full_scan")
        requested = bool(triggered)
        due = bool(
            cfg["full_scan_interval"] > 0
            and (last_full is None or now - last_full >= cfg["full_scan_interval"])
        )
        first_run = last_full is None

        # If auto-sync is disabled, keep waiting — but a manual trigger still
        # forces a full scan.
        if not cfg["enabled"] and not requested:
            continue

        if due or first_run or requested:
            try:
                _run_full_scan_and_cleanup()
            except BridgeTransientError as exc:
                log.warning("full scan skipped: Proton unavailable (%s), retrying next cycle", exc.status_code)
                _runtime["last_sync_error"] = f"{type(exc).__name__}: {exc}"
            except Exception as exc:  # pragma: no cover
                log.exception("full scan error: %s", exc)
                _runtime["last_sync_error"] = f"{type(exc).__name__}: {exc}"
            else:
                set_sync_config({"last_full_scan": time.time()})
            continue

        # Tip check: cheaply look for new uploads among the most recent items.
        # This NEVER touches deletion logic — only a full scan reconciles
        # removals, so a truncated tip listing can't cause false deletions.
        try:
            with telemetry.job_run("sync_tip"):
                new_uploads = _event_check()
                if new_uploads is None:
                    new_uploads = _tip_check(cfg)
        except BridgeTransientError as exc:
            log.warning("tip check skipped: Proton unavailable (%s), retrying next cycle", exc.status_code)
            _runtime["last_sync_error"] = f"{type(exc).__name__}: {exc}"
            continue
        except Exception as exc:  # pragma: no cover
            log.exception("tip check failed: %s", exc)
            _runtime["last_sync_error"] = f"{type(exc).__name__}: {exc}"
            continue
        if new_uploads:
            log.info("remote changes need a full scan; running it now")
            try:
                _run_full_scan_and_cleanup()
            except Exception as exc:  # pragma: no cover
                log.exception("tip-triggered full scan error: %s", exc)
                _runtime["last_sync_error"] = f"{type(exc).__name__}: {exc}"
            else:
                set_sync_config({"last_full_scan": time.time()})
        # else: nothing new — loop around and sleep until the next wakeup.
        # (The sidecar flush runs on its own thread — see _sidecar_loop.)


def _latest_event_cursor() -> str | None:
    try:
        return get_bridge().events().get("eventId")
    except Exception as exc:
        log.info("event sync unavailable (%s); staying on tip checks", exc)
        return None


def _event_check() -> bool | None:
    """Apply what changed on Proton since the last check, without listing the library.

    Returns False when up to date, True when a full scan is needed, and None when
    events are unavailable (no cursor yet, older bridge, demo): use the tip check.
    New and edited photos are upserted, album membership included; removed ones are
    only staged, and the full scan confirms them after the usual grace period.
    """
    cursor = None if settings.sync_limit else event_cursor()
    if not cursor:
        return None
    bridge = get_bridge()
    try:
        events = bridge.events(cursor)
    except httpx.HTTPStatusError as exc:
        log.warning("event check failed (%s); next full scan starts from a new cursor", exc)
        set_event_cursor(None)
        return None
    if events.get("refresh"):
        set_event_cursor(None)
        return True
    changed = events.get("changed") or []
    new = 0
    for start in range(0, len(changed), NODES_BATCH):
        # Albums and the video half of a live photo have events too; the timeline lists neither.
        items = [i for i in bridge.nodes(changed[start : start + NODES_BATCH])
                 if not i.get("missing") and str(i.get("mediaType") or "").startswith(("image/", "video/"))
                 and i.get("mainPhotoNodeUid") in (None, i["uid"])]
        new += upsert_photos(_rows_from_items(items))
        set_photo_kinds({i["uid"]: i.get("tags") or [] for i in items})
    removed = mark_pending_removal(events.get("removed") or [])
    if events.get("eventId"):
        set_event_cursor(events["eventId"])
    if changed or removed:
        log.info("events: %d changed, %d new, %d removed", len(changed), new, removed)
    return False


def _tip_check(cfg: dict) -> bool:
    """Return True when the remote tip contains uids unknown to the local index.

    Only the ``tip_size`` most recent remote uids are fetched, and they are
    checked against a single bounded ``IN`` query — never a full local uid
    scan — so the common no-change tick is O(tip_size) instead of O(n).
    """
    ids = get_bridge().timeline_ids(limit=cfg["tip_size"])
    if not ids:
        log.warning("tip listing empty; suspicious, skipping")
        return False
    tip_uids = {i["uid"] for i in ids}
    with _db_conn() as conn:
        placeholders = ",".join("?" * len(tip_uids))
        known = {
            r["uid"]
            for r in conn.execute(
                "SELECT uid FROM photos WHERE uid IN (" + placeholders + ") "
                "AND status NOT IN ('pending_removal','deleted')",
                tuple(tip_uids),
            )
        }
    return len(known) < len(tip_uids)


# --- GPS enrichment (local Takeout sidecars) ------------------------------

def backfill_gps(rebuild_cache: bool = False) -> int:
    """Attach GPS from a local Takeout export by sha1 match.

    Google Takeout stores one `<photo>.<ext>.supplemental-metadata.json` sidecar
    next to each photo. We sha1 the local photo file (which equals Proton's
    contentHash) and join it against the indexed timeline.

    The sha1 -> (lat, lng) map is expensive to build (~136k hashes on the
    server), so it is persisted to data/gps_sha1_cache.json and reloaded on
    later runs unless rebuild_cache=True.
    """
    if not settings.photos_dir:
        return 0
    root = Path(settings.photos_dir)
    if not root.exists():
        return 0

    import hashlib
    import json as _json

    cache_path = settings.data_dir / "gps_sha1_cache.json"

    def _sha1(path: Path) -> str:
        h = hashlib.sha1()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    sha1_to_gps: dict[str, tuple[float, float]] = {}
    if not rebuild_cache and cache_path.exists():
        try:
            raw = _json.loads(cache_path.read_text())
            sha1_to_gps = {
                k: (float(v[0]), float(v[1])) for k, v in raw.items()
            }
            log.info("gps backfill: loaded %d entries from cache", len(sha1_to_gps))
            return _apply_gps(sha1_to_gps)
        except Exception as exc:  # pragma: no cover
            log.warning("gps cache unreadable (%s); rebuilding", exc)

    # Map local file sha1 -> (lat, lng) by deriving the photo path from each sidecar.
    for sidecar in root.rglob("*.supplemental-metadata.json"):
        try:
            data = _json.loads(sidecar.read_text())
        except Exception:
            continue
        geo = data.get("geoData") or {}
        lat, lng = geo.get("latitude"), geo.get("longitude")
        if not (lat and lng):
            continue
        # sidecar name is "<photo>.<ext>.supplemental-metadata.json"
        photo_path = sidecar.parent / sidecar.name.removesuffix(".supplemental-metadata.json")
        if not photo_path.exists():
            continue
        sha1_to_gps[_sha1(photo_path)] = (lat, lng)
    log.info("gps backfill: %d local photos with GPS", len(sha1_to_gps))

    try:
        cache_path.write_text(
            _json.dumps({k: list(v) for k, v in sha1_to_gps.items()})
        )
        log.info("gps backfill: wrote %d entries to cache", len(sha1_to_gps))
    except Exception as exc:  # pragma: no cover
        log.warning("gps cache write failed: %s", exc)

    return _apply_gps(sha1_to_gps)


def _apply_gps(sha1_to_gps: dict[str, tuple[float, float]]) -> int:
    matched = 0
    with _db_conn() as conn:
        photos = conn.execute(
            "SELECT uid, sha1 FROM photos WHERE sha1 IS NOT NULL"
        ).fetchall()
    updates = [
        (gps[0], gps[1], row["uid"])
        for row in photos
        if (gps := sha1_to_gps.get(row["sha1"]))
    ]
    for start in range(0, len(updates), UPDATE_CHUNK):
        with _db_conn() as conn:
            conn.executemany(
                "UPDATE photos SET gps_lat=?, gps_lng=? WHERE uid=?",
                updates[start : start + UPDATE_CHUNK],
            )
    matched = len(updates)
    log.info("gps backfill matched %d photos", matched)
    return matched


def backfill_gps_exif(media_type: str | None = None, limit: int = 0) -> int:
    """Attach GPS by re-downloading originals and reading their EXIF.

    Photos indexed before the fullres loop extracted EXIF GPS have no
    coordinates even though the Proton originals carry them (e.g. HEIC
    uploads that post-date the Google Takeout export). Re-download each
    photo's full-res bytes via the bridge, read the EXIF GPS, and persist
    it. ``media_type`` restricts the sweep (e.g. ``image/heic``); ``limit``
    caps the number of photos processed (0 = unlimited).
    """
    if not settings.bridge_url:
        return 0
    bridge = get_bridge()
    matched = 0
    offset = 0
    while True:
        rows = get_photos_without_gps(limit=500, offset=offset, media_type=media_type)
        if not rows:
            break
        # Rows that matched keep their place in the result set (they now have
        # GPS and drop out), and rows marked as checked drop out too — so
        # only rows that failed for another reason stay. Advance past those.
        before = set(r["uid"] for r in rows)
        for row in rows:
            if limit and matched >= limit:
                return matched
            uid = row["uid"]
            tmp = settings.work_dir / f"{uid}.gps"
            try:
                resp = bridge.full_photo(uid)
                try:
                    resp.raise_for_status()
                    with open(tmp, "wb") as fh:
                        for chunk in resp.iter_bytes(1 << 16):
                            fh.write(chunk)
                finally:
                    resp.close()
                gps = _extract_exif_gps(tmp)
                if gps:
                    set_photo_gps(uid, gps[0], gps[1])
                    matched += 1
                    log.info("gps exif backfill: %s -> %s", uid, gps)
                else:
                    # Remember the miss: otherwise this photo is re-downloaded
                    # from Proton on every sweep, forever.
                    mark_gps_checked([uid])
            except BridgeTransientError as exc:
                log.warning(
                    "gps exif backfill transient %s for %s; sleeping %.0fs",
                    exc.status_code, uid, exc.retry_after_sec,
                )
                time.sleep(min(600.0, max(exc.retry_after_sec, 30.0)))
            except Exception as exc:  # pragma: no cover
                log.warning("gps exif backfill failed for %s: %s", uid, exc)
            finally:
                tmp.unlink(missing_ok=True)
        remaining = {r["uid"] for r in get_photos_without_gps(limit=len(before), offset=offset, media_type=media_type)}
        offset += len(before & remaining)
    log.info("gps exif backfill matched %d photos", matched)
    return matched


def enrich_places() -> int:
    """Reverse-geocode every photo that has GPS but no place yet (idempotent)."""
    with _db_conn() as conn:
        rows = conn.execute(
            "SELECT uid, gps_lat, gps_lng FROM photos "
            "WHERE gps_lat IS NOT NULL AND gps_lng IS NOT NULL AND place IS NULL"
        ).fetchall()
    if not rows:
        return 0

    points = [(r["gps_lat"], r["gps_lng"]) for r in rows]
    by_point = reverse_geocode_many(points)
    matched = 0
    # Chunked commits: one giant transaction over every geocoded photo held
    # the writer lock for minutes and kept the WAL from checkpointing.
    for start in range(0, len(rows), UPDATE_CHUNK):
        with _db_conn() as conn:
            for row in rows[start : start + UPDATE_CHUNK]:
                place = by_point.get((row["gps_lat"], row["gps_lng"]))
                if not place:
                    continue
                conn.execute("UPDATE photos SET place=? WHERE uid=?", (place, row["uid"]))
                matched += 1
    log.info("gps place enrichment: %d photos", matched)
    return matched


_CLIP_BACKFILL_BATCH = 32
_CLIP_BACKFILL_IDLE_SEC = 600
_clip_backfill_failed: set[str] = set()


def _clip_backfill_once(batch: int = _CLIP_BACKFILL_BATCH) -> int:
    """Embed the thumbnails of done photos that have no CLIP vector; return how many."""
    rows = photos_missing_clip(limit=batch, exclude=_clip_backfill_failed)
    done = 0
    for r in rows:
        uid = r["uid"]
        path = settings.thumb_dir / r["thumb_path"]
        try:
            with Image.open(path) as img:
                vec = embed_pil(img.convert("RGB"))
            if vec is None:
                raise RuntimeError("CLIP model unavailable")
            insert_clip(uid, vec.tobytes())
            done += 1
        except Exception as exc:
            _clip_backfill_failed.add(uid)
            log.warning("clip backfill: skipping %s: %s", uid, exc)
    if done:
        _sidcar_mark_clip_dirty()
    return done


def _clip_backfill_loop() -> None:
    """Give video posters (and any other done photo missing one) a CLIP vector."""
    global _clip_backfill_running
    while True:
        try:
            n = _clip_backfill_once()
        except Exception as exc:  # pragma: no cover
            log.exception("clip backfill error: %s", exc)
            n = 0
        _clip_backfill_running = n > 0
        if n:
            log.info("clip backfill: embedded %d photos", n)
            time.sleep(1)
        else:
            time.sleep(_CLIP_BACKFILL_IDLE_SEC)


_OCR_BATCH = 32
_OCR_IDLE_SEC = 600
_ocr_failed: set[str] = set()


def _ocr_once(batch: int = _OCR_BATCH) -> int:
    """Read the text in the thumbnails of done photos not read yet; return how many were read."""
    import ocr

    found = []
    for r in photos_missing_words(limit=batch, exclude=_ocr_failed):
        try:
            with Image.open(settings.thumb_dir / r["thumb_path"]) as img:
                found.append((r["uid"], ocr.read_words(img)))
        except Exception as exc:
            _ocr_failed.add(r["uid"])
            log.warning("ocr: skipping %s: %s", r["uid"], exc)
    if found:
        set_photo_words(found)
    return len(found)


def _ocr_loop() -> None:
    while True:
        try:
            n = _ocr_once()
        except Exception as exc:  # pragma: no cover
            log.exception("ocr error: %s", exc)
            n = 0
        if n:
            log.info("ocr: read %d photos", n)
            time.sleep(1)
        else:
            time.sleep(_OCR_IDLE_SEC)


def _gps_loop() -> None:
    """Run GPS backfill + place enrichment in a *subprocess*.

    reverse_geocoder forks a multiprocessing pool on first use, which
    deadlocks when called from a thread inside the app process. Running the
    same work as a child process (python main.py --backfill-gps-exif) keeps
    the fork in a single-threaded process, where it works reliably.
    """
    while True:
        time.sleep(settings.gps_interval)
        try:
            with telemetry.job_run("gps") as run:
                if not _run_gps_subprocess():
                    run.fail()
            _runtime["last_gps"] = time.time()
        except Exception as exc:  # pragma: no cover
            log.exception("gps loop error: %s", exc)


def _run_gps_subprocess() -> bool:
    import subprocess
    import sys

    # Sweep a bounded batch of HEIC photos without GPS each cycle (the
    # fullres loop already extracts EXIF GPS for new uploads; this drains
    # the pre-EXIF backlog without saturating the home connection).
    log.info("gps loop: starting EXIF backfill+enrich subprocess")
    try:
        proc = subprocess.run(
            [
                sys.executable, "-m", "main",
                "--backfill-gps-exif",
                "--gps-media-type", "image/heic",
                "--gps-limit", "50",
            ],
            cwd=str(Path(__file__).parent),
            capture_output=True,
            text=True,
            timeout=60 * 60,
        )
        log.info(
            "gps loop: subprocess exit=%d stdout=%s stderr=%s",
            proc.returncode,
            proc.stdout[-300:],
            proc.stderr[-300:],
        )
        return proc.returncode == 0
    except subprocess.TimeoutExpired:  # pragma: no cover
        log.warning("gps loop: subprocess timed out after 1h")
        return False


def cleanup_deleted() -> None:
    """Remove local thumbnails for photos that were deleted from Proton.

    Rows whose `was_deleted_at` is within DELETED_THUMB_GRACE_SEC are skipped
    so a recently-reclaimed (falsely deleted) photo doesn't have its thumbnail
    purged before the reclaim path can reuse it.
    """
    rows = deleted_photos_to_purge(DELETED_THUMB_GRACE_SEC)
    if not rows:
        return
    for r in rows:
        if r["thumb_path"]:
            p = settings.thumb_dir / r["thumb_path"]
            if p.exists():
                p.unlink(missing_ok=True)
    import full_cache
    full_cache.remove([r["uid"] for r in rows])
    # One batched pass instead of a no-op UPDATE + commit per historical
    # deletion on every full scan. Faces and CLIP vectors go with the
    # thumbnail so deleted photos leave the search matrices and people
    # counts; the touched people are recounted inside the same commit.
    touched = purge_deleted_photo_media([r["uid"] for r in rows])
    if touched:
        log.info("cleanup_deleted: purged media of %d photos; recounted %d people", len(rows), len(touched))
    from store import invalidate_embedding_cache
    invalidate_embedding_cache()
    _sidcar_mark_dirty()
