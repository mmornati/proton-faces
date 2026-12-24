"""SQLite persistence layer for proton-faces."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager

import numpy as np

from config import settings
from sidecar import invalidate_face_cache, read_face_sidecar

# Bumped whenever `migrate()` adds one-time data backfills or creates new
# schema objects that old DBs must also gain. init_db() records this in
# `PRAGMA user_version` once migrations have run, so each backfill runs at
# most once per database. migrate() gates its data backfills (the correlated
# UPDATEs over all people) behind this version: once a DB is at
# _SCHEMA_VERSION, only the cheap idempotent DDL still runs on startup.
_SCHEMA_VERSION = 3

_SCHEMA = """
CREATE TABLE IF NOT EXISTS photos (
    uid          TEXT PRIMARY KEY,
    name         TEXT,
    media_type   TEXT,
    capture_time INTEGER,
    sha1         TEXT,
    albums       TEXT,           -- JSON array of album node uids
    size_bytes   INTEGER,        -- Proton claimedSize (UI display, video poster gate)
    duration_sec REAL,           -- video duration (ffprobe); NULL for images
    favorited    INTEGER NOT NULL DEFAULT 0,    -- legacy: starred by anyone (kept for backward compat / migration)
    archived     INTEGER NOT NULL DEFAULT 0,    -- hidden from default grids
    hidden       INTEGER NOT NULL DEFAULT 0,    -- user hid it (e.g. resolved duplicate)
    tags         TEXT,           -- JSON array of freeform user tags
    -- new|downloading|processing|done|error|deleted|pending_removal|full|fullres
    status       TEXT NOT NULL DEFAULT 'new',
    thumb_path   TEXT,           -- relative path under DATA_DIR/thumbs
    gps_lat      REAL,
    gps_lng      REAL,
    place        TEXT,           -- reverse-geocoded human place name
    processed_at INTEGER,
    error        TEXT,
    -- unix epoch when this row was confirmed deleted (NULL if never). Survives
    -- reclaim so we have a historical record.
    was_deleted_at INTEGER,
    -- times a `status='full'` row has been re-queued; capped to avoid infinite loops
    retry_count  INTEGER NOT NULL DEFAULT 0,
    gps_checked_at INTEGER              -- EXIF GPS backfill inspected this row (no coords found)
);
-- idx_photos_status (a prefix of idx_photos_status_time) and the single-
-- column boolean indexes on favorited/archived/hidden were pure write-time
-- cost: the planner never chose them over the composite/partial ones.
DROP INDEX IF EXISTS idx_photos_status;
DROP INDEX IF EXISTS idx_photos_favorited;
DROP INDEX IF EXISTS idx_photos_archived;
DROP INDEX IF EXISTS idx_photos_hidden;
-- Composite for the indexer poll query WHERE status=? ORDER BY capture_time
-- (downloader/worker/fullres loops run it every few seconds). Turns a scan +
-- temp sort into a single ordered range walk.
CREATE INDEX IF NOT EXISTS idx_photos_status_time ON photos(status, capture_time);
CREATE INDEX IF NOT EXISTS idx_photos_place  ON photos(place);
CREATE INDEX IF NOT EXISTS idx_photos_time   ON photos(capture_time);
CREATE INDEX IF NOT EXISTS idx_photos_sha1     ON photos(sha1);
-- Place aggregations (places list, map markers, place search) all filter on
-- status='done' too; the plain (place) index forced a table probe per row.
CREATE INDEX IF NOT EXISTS idx_photos_place_done
  ON photos(place, capture_time DESC)
  WHERE status='done' AND thumb_path IS NOT NULL AND thumb_path != '';
-- Partial index covering exactly the rows done_photos() returns: status='done'
-- AND a non-empty thumb_path. SQLite walks it in DESC order with no table scan
-- and no temp sort, dropping /api/photos cold latency from ~150 ms to a few
-- ms on 79 k-row DBs (see issue #5). Tiny, write-time-only-maintained index.
CREATE INDEX IF NOT EXISTS idx_photos_done_time
  ON photos(capture_time DESC)
  WHERE status='done' AND thumb_path IS NOT NULL AND thumb_path != '';

-- Normalized tag/album membership (issue #85). photos.tags / photos.albums
-- remain the JSON source of truth; these join tables are maintained by
-- set_tags() and upsert_photos()/sync_albums() so tag and album lookups can
-- be sargable indexed JOINs instead of LIKE scans on the whole photo set.
CREATE TABLE IF NOT EXISTS photo_tags (
    photo_uid TEXT NOT NULL REFERENCES photos(uid) ON DELETE CASCADE,
    tag       TEXT NOT NULL COLLATE NOCASE,
    PRIMARY KEY (photo_uid, tag)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_photo_tags_tag ON photo_tags(tag, photo_uid);

-- Categories Proton computes on upload (selfies, screenshots, panoramas...).
CREATE TABLE IF NOT EXISTS photo_kinds (
    photo_uid TEXT NOT NULL REFERENCES photos(uid) ON DELETE CASCADE,
    kind      TEXT NOT NULL,
    PRIMARY KEY (photo_uid, kind)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_photo_kinds_kind ON photo_kinds(kind, photo_uid);

-- Words read in photos when OCR_ENABLED=1, as " word word "; '' = read, nothing found.
CREATE TABLE IF NOT EXISTS photo_words (
    photo_uid TEXT PRIMARY KEY REFERENCES photos(uid) ON DELETE CASCADE,
    words     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS photo_albums (
    photo_uid TEXT NOT NULL REFERENCES photos(uid) ON DELETE CASCADE,
    album_uid TEXT NOT NULL,
    PRIMARY KEY (photo_uid, album_uid)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_photo_albums_album ON photo_albums(album_uid, photo_uid);

-- Expression indexes (issue #85). These match the exact expressions used by
-- memories_for_today() (strftime '%m-%d' equality is sargable) and
-- photo_anchors() (GROUP BY ym + MAX(capture_time) is an index-only scan).
-- Partial to the done+thumb rows those hot paths query.
CREATE INDEX IF NOT EXISTS idx_photos_month_day
  ON photos(strftime('%m-%d', capture_time, 'unixepoch'))
  WHERE status='done' AND thumb_path IS NOT NULL AND thumb_path != '';
CREATE INDEX IF NOT EXISTS idx_photos_ym
  ON photos(substr(date(capture_time, 'unixepoch'), 1, 7), capture_time)
  WHERE status='done' AND thumb_path IS NOT NULL AND thumb_path != '';

CREATE TABLE IF NOT EXISTS people (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT,
    cover_uid     TEXT,          -- representative photo uid
    cover_face_id INTEGER,       -- representative face id (for face-crop covers)
    created       INTEGER,
    face_count    INTEGER NOT NULL DEFAULT 0,   -- denormalized: COUNT(faces.person_id)
    photo_count   INTEGER NOT NULL DEFAULT 0    -- denormalized: COUNT(DISTINCT photo_uid)
);
CREATE INDEX IF NOT EXISTS idx_people_photo_count ON people(photo_count DESC);
-- Case-insensitive prefix lookups for the people typeahead (issue #91):
-- SQLite turns `name COLLATE NOCASE LIKE 'prefix%'` into a range scan over
-- this index instead of a full-table LIKE scan. The people grid search uses
-- substring matching (`%q%`) which cannot use this index, but the people
-- table is small enough that a full scan is fine there.
CREATE INDEX IF NOT EXISTS idx_people_name ON people(name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS faces (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    photo_uid TEXT NOT NULL REFERENCES photos(uid) ON DELETE CASCADE,
    person_id INTEGER REFERENCES people(id) ON DELETE SET NULL,
    confidence REAL,
    bbox      TEXT,              -- JSON [x, y, w, h] normalized
    embedding BLOB               -- raw float32 (512,)
);
CREATE INDEX IF NOT EXISTS idx_faces_person ON faces(person_id);
CREATE INDEX IF NOT EXISTS idx_faces_photo  ON faces(photo_uid);
CREATE INDEX IF NOT EXISTS idx_faces_person_photo ON faces(person_id, photo_uid);

CREATE TABLE IF NOT EXISTS clips (
    photo_uid TEXT PRIMARY KEY REFERENCES photos(uid) ON DELETE CASCADE,
    embedding BLOB               -- raw float32 (512,) CLIP embedding
);

CREATE TABLE IF NOT EXISTS clips_siglip2 (
    photo_uid TEXT PRIMARY KEY REFERENCES photos(uid) ON DELETE CASCADE,
    embedding BLOB               -- raw float32 (768,) SigLIP 2 embedding
);

CREATE TABLE IF NOT EXISTS albums (
    uid          TEXT PRIMARY KEY,
    name         TEXT,
    cover_uid    TEXT,            -- representative (newest) photo uid
    photo_count  INTEGER,
    start_ts     INTEGER,         -- earliest capture_time in the album (sort key)
    end_ts       INTEGER,         -- latest capture_time in the album
    synced_at    INTEGER,
    -- Set by the membership write hooks (upsert_photos / set_photo_done /
    -- deletion paths); cleared by sync_albums() once the aggregates for this
    -- album have been refreshed. Lets the albums sync skip untouched albums
    -- instead of rescaming every done photo on every cycle (issue #95).
    dirty        INTEGER NOT NULL DEFAULT 0
);

-- Sparse key/value state for the albums sync (issue #95): the dirty-flag scheme
-- refreshes only changed albums, plus a periodic full rescan boundary that
-- repairs drift from edits the hooks missed. Tracked in the DB (not module
-- state) so it survives restarts and is covered by the normal transaction.
CREATE TABLE IF NOT EXISTS albums_sync_state (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Where the event-based sync got to (Proton's event cursor).
CREATE TABLE IF NOT EXISTS sync_state (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- --- multi-user auth + per-user favorites ----------------------------------
-- Added in PR-9: local family accounts (no public Proton OAuth exists).
-- Each user has a bcrypt password hash and a role. Active bearer tokens are
-- tracked here too so the FastAPI app can validate them without consulting
-- the bridge. ON DELETE CASCADE drops tokens + favorites when a user is
-- removed so a family member leaving the household leaves no trace.

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name  TEXT,
    password_hash TEXT NOT NULL,                   -- bcrypt cost 12, never plaintext
    role          TEXT NOT NULL DEFAULT 'read'
                  CHECK (role IN ('read','write','admin')),
    created_at    INTEGER NOT NULL,
    last_login_at INTEGER,
    disabled      INTEGER NOT NULL DEFAULT 0,
    -- Optional TOTP 2FA. The secret is AES-GCM-encrypted at rest with a key
    -- derived from SIGNING_SECRET (see auth._2fa_secret_key); NULL means the
    -- user has no 2FA enrolled. totp_enabled is the authoritative flag — a
    -- secret can exist while disabled during the setup "confirm the code"
    -- step, so a half-finished enrollment never locks anyone out.
    totp_secret_enc TEXT,
    totp_enabled   INTEGER NOT NULL DEFAULT 0,
    -- Counter of the last accepted TOTP code (RFC 6238 §5.2 replay guard).
    totp_last_counter INTEGER
);

CREATE TABLE IF NOT EXISTS auth_tokens (
    token       TEXT PRIMARY KEY,                  -- sha256(32 random bytes hex)
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL CHECK (kind IN ('access','refresh')),
    expires_at  INTEGER NOT NULL,
    created_at  INTEGER NOT NULL,
    user_agent  TEXT,
    ip          TEXT,
    -- One login = one family. A refresh token is not deleted when it is
    -- rotated: rotated_at is set and the row stays until it expires, so a
    -- later replay of it is recognised and the whole family is revoked.
    family      TEXT,
    rotated_at  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_auth_tokens_family ON auth_tokens(family);
CREATE INDEX IF NOT EXISTS idx_auth_tokens_user ON auth_tokens(user_id);
CREATE INDEX IF NOT EXISTS idx_auth_tokens_exp  ON auth_tokens(expires_at);

-- Short-lived, single-use tokens for the second step of a 2FA login. A user
-- with 2FA enabled gets one of these after a correct username+password; the
-- 6-digit TOTP code is then exchanged for the real access/refresh pair.
-- Only the SHA-256 hash is stored (same scheme as auth_tokens).
CREATE TABLE IF NOT EXISTS pending_2fa (
    token      TEXT PRIMARY KEY,                  -- sha256(32 random bytes hex)
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pending_2fa_user ON pending_2fa(user_id);
CREATE INDEX IF NOT EXISTS idx_pending_2fa_exp  ON pending_2fa(expires_at);

-- Undo journal for people merges: what each merge moved, so it can be
-- reverted from the UI. Rows older than MERGE_LOG_KEEP_SEC are dropped.
CREATE TABLE IF NOT EXISTS merge_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  INTEGER NOT NULL,
    target_id   INTEGER NOT NULL,
    data        TEXT NOT NULL      -- JSON: target_before, sources[], propagated[]
);
CREATE INDEX IF NOT EXISTS idx_merge_log_created ON merge_log(created_at);

CREATE TABLE IF NOT EXISTS saved_searches (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name       TEXT    NOT NULL,
    query      TEXT    NOT NULL,     -- JSON: {q, people, place, tag, kind, from, to, fav}
    created_at INTEGER NOT NULL,
    UNIQUE (user_id, name)
);

-- Other names a person answers to ("Mamie"), read by search and face tagging.
CREATE TABLE IF NOT EXISTS person_aliases (
    person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    alias     TEXT    NOT NULL COLLATE NOCASE,
    PRIMARY KEY (person_id, alias)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_person_aliases_alias ON person_aliases(alias);

-- "No, this is not them" answers in the name-suggestion queue.
CREATE TABLE IF NOT EXISTS name_rejections (
    person_id  INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    cluster_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    PRIMARY KEY (person_id, cluster_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_name_rejections_cluster ON name_rejections(cluster_id);

-- Login rate-limiter state shared by every app worker and kept across
-- restarts (auth.check_login_rate_limit). kind 'pair' keys on ip + username,
-- kind 'ip' on the source address alone.
CREATE TABLE IF NOT EXISTS login_limits (
    kind          TEXT    NOT NULL,
    key           TEXT    NOT NULL,
    failures      INTEGER NOT NULL DEFAULT 0,
    lockout_count INTEGER NOT NULL DEFAULT 0,
    locked_until  REAL    NOT NULL DEFAULT 0,
    first_at      REAL    NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, key)
);

CREATE TABLE IF NOT EXISTS user_favorites (
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    photo_uid  TEXT    NOT NULL REFERENCES photos(uid) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, photo_uid)
);
CREATE INDEX IF NOT EXISTS idx_user_favorites_photo ON user_favorites(photo_uid);
CREATE INDEX IF NOT EXISTS idx_photos_gps_missing
  ON photos(capture_time)
  WHERE gps_lat IS NULL AND gps_lng IS NULL AND gps_checked_at IS NULL;
-- Cross-process cache coherence: every uvicorn worker (and the indexer)
-- has its own in-memory embedding / person-means caches. A merge served by
-- worker A bumps `people_generation`; worker B compares it on its next read
-- and drops its copy instead of serving stale person ids for the TTL.
CREATE TABLE IF NOT EXISTS cache_state (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
"""

log = logging.getLogger(__name__)

_lock = threading.Lock()


def _cache_kb() -> int:
    try:
        return max(1000, int(os.environ.get("SQLITE_CACHE_KB", "8000")))
    except ValueError:
        return 8000


def _mmap_bytes() -> int:
    """SQLITE_MMAP_MB as bytes. Unlike cache_size, mmap'd pages live in the
    OS page cache and are shared by every connection and process, so sizing
    it to the whole index is the cheap way to keep hot pages in RAM."""
    try:
        return max(0, int(os.environ.get("SQLITE_MMAP_MB", "256"))) * 1024 * 1024
    except ValueError:
        return 256 * 1024 * 1024


# Thread-local persistent connections: each thread gets one connection per db
# path and keeps it for the lifetime of the thread.  This avoids the
# connect/PRAGMA/close cycle on every call — the ~2 MB page cache survives
# across queries, which matters a lot on HDD-backed indexes.
_local = threading.local()


def _close_local_conns() -> None:
    """Close all connections held in the current thread's local storage."""
    conns = getattr(_local, "_conns", None)
    if conns is None:
        return
    for conn in conns.values():
        try:
            conn.close()
        except Exception:
            pass
    _local._conns = {}


def _get_persistent_conn(db_path: str, timeout: int = 30) -> sqlite3.Connection:
    """Return a persistent thread-local connection for *db_path*.

    PRAGMAs are run once at connect time.  The connection is never closed by
    the caller — it stays open for the lifetime of the thread.
    """
    conns: dict[str, sqlite3.Connection] = getattr(_local, "_conns", None)
    if conns is None:
        conns = {}
        _local._conns = conns
    conn = conns.get(db_path)
    if conn is None:
        conn = sqlite3.connect(db_path, timeout=timeout)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        # The index lives on a spinning HDD: synchronous=FULL makes every
        # commit fsync the disk and the small default WAL checkpoint (4 MB)
        # stalls readers while the indexer is draining. NORMAL keeps WAL
        # durability for app crashes (only an OS power-loss can lose the last
        # commits, which is acceptable for a rebuildable index) and a 64 MB
        # checkpoint amortizes the checkpoint across many more writes.
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA wal_autocheckpoint=16000")
        # Truncate the WAL back to this size after a checkpoint instead of
        # letting it sit at its high-water mark (104 MB observed in prod).
        conn.execute("PRAGMA journal_size_limit=67108864")
        # Cache / performance pragmas — run once per connection lifetime.
        # The page cache is PER CONNECTION and connections are thread-local:
        # the API's threadpool can hold dozens, so it gets a small cache
        # (SQLITE_CACHE_KB, default 8 MB) while the indexer, with a handful of
        # long-lived threads, sets a large one via compose. mmap is shared
        # (SQLITE_MMAP_MB).
        conn.execute(f"PRAGMA cache_size=-{_cache_kb()}")
        conn.execute(f"PRAGMA mmap_size={_mmap_bytes()}")
        conn.execute("PRAGMA temp_store=MEMORY")
        conns[db_path] = conn
    return conn


@contextmanager
def get_conn() -> sqlite3.Connection:
    """Commit-on-exit connection — unless a ``transaction()`` is open.

    Store helpers call ``get_conn()`` freely; when one of them runs *inside*
    a ``transaction()`` block on the same thread (e.g. ``match_person`` warming
    the person-means cache during ``_process_one``), it must not commit the
    caller's half-finished per-photo transaction. In that case the open
    connection is handed through untouched and the outer block owns the
    commit/rollback.
    """
    conn = _get_persistent_conn(str(settings.db_path))
    if getattr(_local, "in_transaction", False):
        yield conn
        return
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


class TransactionRollback(Exception):
    """Raise inside a `with transaction():` block to roll it back without error.

    Used to abort a batch of writes (e.g. a lost photo claim) without turning
    a normal no-op into a failure: the block is rolled back and the exception
    is swallowed.
    """


@contextmanager
def transaction() -> sqlite3.Connection:
    """Run several writes on the caller's persistent connection as one commit.

    The indexer uses this to collapse ~6 separate commits per photo (claim,
    face inserts, clip insert, done) into a single fsync-heavy commit — the
    dominant per-photo cost on HDD-backed indexes. Any exception rolls the
    whole batch back, leaving the prior committed state (an uncommitted photo
    simply keeps its old status and is retried — same crash semantics as the
    per-step commits it replaces).

    Store helpers called inside **must** receive ``conn=`` so they execute on
    this transaction instead of committing on their own connection.
    """
    conn = _get_persistent_conn(str(settings.db_path))
    if getattr(_local, "in_transaction", False):
        raise RuntimeError("nested store.transaction() on the same thread")
    # IMMEDIATE takes the write lock up front so a reader-turned-writer can
    # never hit SQLITE_BUSY_SNAPSHOT (which bypasses busy_timeout entirely).
    conn.execute("BEGIN IMMEDIATE")
    _local.in_transaction = True
    try:
        yield conn
    except TransactionRollback:
        conn.rollback()
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()
    finally:
        _local.in_transaction = False


@contextmanager
def _with_conn(conn: sqlite3.Connection | None) -> sqlite3.Connection:
    """Yield *conn* when given (the caller owns the transaction), else open a
    commit-on-exit connection. Lets store helpers accept an optional
    connection while keeping their single-call behaviour unchanged."""
    if conn is not None:
        yield conn
    else:
        with get_conn() as c:
            yield c


def init_db() -> None:
    with get_conn() as conn:
        # Migrations first: existing DBs need ALTER TABLE ADD COLUMN before the
        # _SCHEMA block runs CREATE INDEX against those new columns.
        migrate(conn)
        conn.executescript(_SCHEMA)
        # After _SCHEMA ran, finish any version-gated backfills that need the
        # new tables to exist (CREATE TABLE IF NOT EXISTS is idempotent).
        _backfill_issue85(conn)
        conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")


def _backfill_issue85(conn: sqlite3.Connection) -> None:
    """One-time backfill of photo_tags / photo_albums from the JSON columns.

    Runs only when the database predates issue #85's join tables (detected via
    the join table + a source photo still carrying JSON that isn't yet
    mirrored). The write paths keep the tables in sync from here on.
    """
    if conn.execute("PRAGMA user_version").fetchone()[0] >= _SCHEMA_VERSION:
        return
    if "photo_tags" not in {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}:
        return  # fresh DB: _SCHEMA just created the (empty) tables
    rows = conn.execute("SELECT uid, tags, albums FROM photos").fetchall()
    for uid, tags, albums in rows:
        try:
            tag_list = json.loads(tags) if tags else []
        except (ValueError, TypeError):
            tag_list = []
        try:
            album_list = json.loads(albums) if albums else []
        except (ValueError, TypeError):
            album_list = []
        if tag_list:
            conn.executemany(
                "INSERT OR IGNORE INTO photo_tags (photo_uid, tag) VALUES (?, ?)",
                [(uid, t) for t in tag_list],
            )
        if album_list:
            conn.executemany(
                "INSERT OR IGNORE INTO photo_albums (photo_uid, album_uid) VALUES (?, ?)",
                [(uid, a) for a in album_list],
            )


def migrate(conn: sqlite3.Connection) -> None:
    """Idempotent column migrations for older databases.

    Safe to run before `_SCHEMA` is applied (init_db does both): if the
    `photos` table doesn't exist yet, there's nothing to migrate.
    """
    tables = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}
    if "photos" not in tables:
        return
    # Data backfills below are gated on this: once a DB has reached
    # _SCHEMA_VERSION they have already run, so re-running the correlated
    # UPDATEs over all people on every startup is pure waste (issue #104).
    user_version = conn.execute("PRAGMA user_version").fetchone()[0]
    if "auth_tokens" in tables:
        tcols = {r["name"] for r in conn.execute("PRAGMA table_info(auth_tokens)")}
        # The app and the indexer both run this at start. Whichever is
        # second may find the column already added between its check and
        # its ALTER; that is fine.
        for col, ddl in (("family", "TEXT"), ("rotated_at", "INTEGER")):
            if col in tcols:
                continue
            try:
                conn.execute(f"ALTER TABLE auth_tokens ADD COLUMN {col} {ddl}")
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
    pcols = {r["name"] for r in conn.execute("PRAGMA table_info(photos)")}
    if "size_bytes" not in pcols:
        conn.execute("ALTER TABLE photos ADD COLUMN size_bytes INTEGER")
    if "duration_sec" not in pcols:
        conn.execute("ALTER TABLE photos ADD COLUMN duration_sec REAL")
    if "favorited" not in pcols:
        conn.execute("ALTER TABLE photos ADD COLUMN favorited INTEGER NOT NULL DEFAULT 0")
    if "archived" not in pcols:
        conn.execute("ALTER TABLE photos ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
    if "hidden" not in pcols:
        conn.execute("ALTER TABLE photos ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0")
    if "tags" not in pcols:
        conn.execute("ALTER TABLE photos ADD COLUMN tags TEXT")
    if "was_deleted_at" not in pcols:
        conn.execute("ALTER TABLE photos ADD COLUMN was_deleted_at INTEGER")
    if "retry_count" not in pcols:
        conn.execute("ALTER TABLE photos ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
    # Indexes for the new columns.
    idx = {r["name"] for r in conn.execute("PRAGMA index_list(photos)")}
    if "idx_photos_sha1" not in idx:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_photos_sha1 ON photos(sha1)")
    if "idx_photos_status_pending" not in idx:
        # Helps the grace-period sweep: list rows stuck in pending_removal
        # long enough to be confirmed-deleted.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_photos_status_pending "
            "ON photos(status, processed_at) "
            "WHERE status='pending_removal'"
        )
    if "idx_photos_status_time" not in idx:
        # Composite for the indexer poll query (WHERE status=? ORDER BY
        # capture_time). One-time CREATE INDEX, safe on existing DBs.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_photos_status_time "
            "ON photos(status, capture_time)"
        )
    # Partial index for done_photos() — added in issue #5. Idempotent: if the
    # index already exists (current _SCHEMA branch), the IF NOT EXISTS is a
    # no-op. Keeps the migration path stable for older DBs that pre-date the
    # schema change.
    if "idx_photos_done_time" not in idx:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_photos_done_time "
            "ON photos(capture_time DESC) "
            "WHERE status='done' AND thumb_path IS NOT NULL AND thumb_path != ''"
        )
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(people)")}
    if "cover_face_id" not in cols:
        conn.execute("ALTER TABLE people ADD COLUMN cover_face_id INTEGER")
    # Backfill a cover face for people clustered before cover_face_id existed.
    # One-time data backfill: gated on user_version so it doesn't re-scan every
    # person on every startup (issue #104).
    if user_version < _SCHEMA_VERSION:
        conn.execute(
            """UPDATE people
               SET cover_face_id = (
                   SELECT f.id FROM faces f
                   WHERE f.person_id = people.id
                   ORDER BY f.id LIMIT 1
               )
               WHERE cover_face_id IS NULL
                 AND EXISTS (SELECT 1 FROM faces f WHERE f.person_id = people.id)"""
        )
    # Denormalized face/photo counts (issue #81). One-time backfill; idempotent
    # because we only recount people whose cached counts are 0 while they still
    # own faces, plus people who own faces but have a 0 count. The columns
    # default to 0 on new rows, so this only fixes pre-existing data.
    if "face_count" not in cols:
        conn.execute("ALTER TABLE people ADD COLUMN face_count INTEGER NOT NULL DEFAULT 0")
    if "photo_count" not in cols:
        conn.execute("ALTER TABLE people ADD COLUMN photo_count INTEGER NOT NULL DEFAULT 0")
    if "idx_people_photo_count" not in {r["name"] for r in conn.execute("PRAGMA index_list(people)")}:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_people_photo_count ON people(photo_count DESC)")
    # Issue #91: prefix name lookups for the typeahead. The schema also declares
    # it, but existing DBs pre-date that change.
    if "idx_people_name" not in {r["name"] for r in conn.execute("PRAGMA index_list(people)")}:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_people_name ON people(name COLLATE NOCASE)")
    # One-time data backfill: gated on user_version so the correlated subqueries
    # over all people don't re-run on every startup (issue #104).
    if user_version < _SCHEMA_VERSION:
        conn.execute(
            """UPDATE people
               SET face_count = (SELECT COUNT(*) FROM faces f WHERE f.person_id = people.id),
                   photo_count = (SELECT COUNT(DISTINCT f.photo_uid) FROM faces f
                                  WHERE f.person_id = people.id AND f.photo_uid IS NOT NULL)
               WHERE face_count = 0
                  OR photo_count = 0"""
        )
    acols = {r["name"] for r in conn.execute("PRAGMA table_info(albums)")}
    if "start_ts" not in acols:
        conn.execute("ALTER TABLE albums ADD COLUMN start_ts INTEGER")
    if "end_ts" not in acols:
        conn.execute("ALTER TABLE albums ADD COLUMN end_ts INTEGER")
    # Issue #95: incremental albums sync relies on per-album dirty flags that
    # the membership write hooks set. Older DBs get the column here; the flag
    # itself is backfilled implicitly by the first full rescan (triggered when
    # albums_sync_state has no marking for `last_full_album_rescan`).
    if "dirty" not in acols:
        conn.execute("ALTER TABLE albums ADD COLUMN dirty INTEGER NOT NULL DEFAULT 0")
    # Migration for issue #34: clear all plaintext auth_tokens so they are
    # re-issued as SHA-256 hashes on next login. One-time data migration: gated
    # on user_version so it doesn't log everyone out on every startup.
    if user_version < _SCHEMA_VERSION and "auth_tokens" in tables:
        conn.execute("DELETE FROM auth_tokens")
    # Optional TOTP 2FA columns (additive). Existing users get totp_enabled=0
    # and a NULL secret — no 2FA until they enroll.
    ucols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
    if "totp_secret_enc" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN totp_secret_enc TEXT")
    if "totp_enabled" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN totp_enabled INTEGER NOT NULL DEFAULT 0")
    if "totp_last_counter" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN totp_last_counter INTEGER")
    # When the EXIF GPS backfill last inspected a photo that turned out to
    # carry no coordinates. Without it the sweep re-downloaded the same
    # GPS-less originals from Proton every cycle, forever.
    if "gps_checked_at" not in pcols:
        conn.execute("ALTER TABLE photos ADD COLUMN gps_checked_at INTEGER")


# --- photos ---------------------------------------------------------------

def upsert_photos(rows: list[dict]) -> int:
    """Insert or update photo rows from the bridge timeline.

    Returns number of brand-new photos discovered.
    """
    if not rows:
        return 0
    new = 0
    # One commit per UPSERT_CHUNK rows, not one for the whole timeline: a
    # first full scan of an 80k library used to hold the writer lock for
    # minutes, starving the downloader/worker threads ("database is locked").
    for start in range(0, len(rows), UPSERT_CHUNK):
        new += _upsert_photos_chunk(rows[start : start + UPSERT_CHUNK])
    return new


UPSERT_CHUNK = 1000


def _upsert_photos_chunk(rows: list[dict]) -> int:
    new = 0
    dirty: set[str] = set()
    with get_conn() as conn:
        for r in rows:
            existing = conn.execute("SELECT status, albums FROM photos WHERE uid=?", (r["uid"],)).fetchone()
            if existing is None:
                new += 1
            conn.execute(
                """INSERT INTO photos (uid, name, media_type, capture_time, sha1, albums, size_bytes, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'new')
                   ON CONFLICT(uid) DO UPDATE SET
                       name=excluded.name,
                       media_type=excluded.media_type,
                       capture_time=excluded.capture_time,
                       sha1=excluded.sha1,
                       albums=excluded.albums,
                       size_bytes=COALESCE(excluded.size_bytes, photos.size_bytes),
                       -- Reclaim: if the row was marked deleted or pending_removal
                       -- (i.e. missing from the timeline for >= grace cycles),
                       -- bring it back to 'new' so the indexer reprocesses it.
                       -- Clear was_deleted_at so the historical record reflects
                       -- the *current* state (i.e. no longer deleted).
                       status=CASE WHEN photos.status IN ('deleted','pending_removal')
                                   THEN 'new' ELSE photos.status END,
                       was_deleted_at=CASE WHEN photos.status IN ('deleted','pending_removal')
                                           THEN NULL ELSE photos.was_deleted_at END,
                       retry_count=CASE WHEN photos.status IN ('deleted','pending_removal')
                                        THEN 0 ELSE photos.retry_count END
                """,
                (
                    r["uid"],
                    r.get("name"),
                    r.get("media_type"),
                    r.get("capture_time"),
                    r.get("sha1"),
                    json.dumps(r.get("albums", [])) if r.get("albums") else None,
                    r.get("size"),
                ),
            )
            # Mirror album membership into the normalized join table so
            # album_photos() can use a sargable indexed JOIN (issue #85).
            membership = r.get("albums") or []
            conn.execute("DELETE FROM photo_albums WHERE photo_uid=?", (r["uid"],))
            if membership:
                conn.executemany(
                    "INSERT OR IGNORE INTO photo_albums (photo_uid, album_uid) VALUES (?, ?)",
                    [(r["uid"], a) for a in membership],
                )
            # Issue #95: whenever a photo's album membership actually changed,
            # flag the affected albums so the next incremental albums sync
            # recounts only them instead of rescanning every done photo.
            if existing and existing["albums"]:
                try:
                    prev = set(json.loads(existing["albums"]))
                except ValueError:
                    prev = set()
            else:
                prev = set()
            if prev != set(membership):
                dirty |= prev | set(membership)
        _mark_albums_dirty(conn, dirty)
    return new


def mark_pending_removal(uids: list[str]) -> int:
    """Stage uids for deletion. The row becomes status='pending_removal' until
    `confirm_deletions(grace_cycles=...)` is called; that helper promotes any
    pending_removal rows whose processed_at is older than the grace window to
    status='deleted' with was_deleted_at populated.

    Idempotent: rows already in 'pending_removal' are left untouched
    (preserving their original processed_at as the start of the grace timer),
    rows already in 'deleted' are left untouched (preserve historical record),
    rows in any other status get moved to 'pending_removal'.

    Returns number of rows newly transitioned to pending_removal.
    """
    if not uids:
        return 0
    now = int(time.time())
    staged = 0
    with get_conn() as conn:
        # Issue #95: photos leaving the counted set must drop their albums'
        # aggregates before the incremental sync allows the next cycle.
        _mark_dirty_for_photos(conn, uids)
        # Chunked so a mass deletion (thousands of uids) never trips SQLite's
        # host-parameter limit; all chunks share one transaction.
        for start in range(0, len(uids), _SQL_CHUNK):
            chunk = uids[start : start + _SQL_CHUNK]
            qmarks = ",".join("?" * len(chunk))
            cur = conn.execute(
                f"""UPDATE photos
                       SET status='pending_removal',
                           processed_at=CASE WHEN status='pending_removal' THEN processed_at ELSE ? END
                     WHERE uid IN ({qmarks})
                       AND status NOT IN ('deleted','pending_removal')""",
                (now, *chunk),
            )
            staged += cur.rowcount
        return staged


def confirm_deletions(grace_seconds: int, now: int | None = None) -> int:
    """Promote pending_removal rows to deleted once the grace window has passed.

    A row that has been in pending_removal for >= grace_seconds is considered
    truly gone from Proton and is moved to 'deleted' with was_deleted_at set.

    Returns number of rows confirmed.
    """
    now = int(time.time()) if now is None else now
    with get_conn() as conn:
        # Issue #95: photos leaving the counted set must drop their albums'
        # aggregates before the incremental sync allows the next cycle.
        target = [
            r[0]
            for r in conn.execute(
                "SELECT uid FROM photos WHERE status='pending_removal' "
                "AND processed_at IS NOT NULL AND processed_at <= ?",
                (now - grace_seconds,),
            )
        ]
        _mark_dirty_for_photos(conn, target)
        cur = conn.execute(
            """UPDATE photos
                  SET status='deleted',
                      was_deleted_at=COALESCE(was_deleted_at, ?)
                WHERE status='pending_removal'
                  AND processed_at IS NOT NULL
                  AND processed_at <= ?""",
            (now, now - grace_seconds),
        )
        return cur.rowcount


def reset_stuck_fullres(retry_after_sec: int, max_retry_count: int = 5, now: int | None = None) -> int:
    """Re-queue `status='full'` rows whose processed_at is older than
    retry_after_sec. Bumps retry_count so we never spin forever on a poison
    row — once retry_count >= max_retry_count the row is parked in
    `status='error'` with a descriptive error string.

    Returns (requeued, parked) tuple.
    """
    now = int(time.time()) if now is None else now
    requeued = 0
    parked = 0
    with get_conn() as conn:
        cur = conn.execute(
            """UPDATE photos
                  SET status='new',
                      retry_count=retry_count+1
                WHERE status='full'
                  AND processed_at IS NOT NULL
                  AND processed_at <= ?
                  AND retry_count < ?""",
            (now - retry_after_sec, max_retry_count),
        )
        requeued = cur.rowcount
        cur = conn.execute(
            """UPDATE photos
                  SET status='error',
                      error='stuck in full for > max_retry_count cycles; not retrying',
                      retry_count=retry_count+1
                WHERE status='full'
                  AND processed_at IS NOT NULL
                  AND processed_at <= ?
                  AND retry_count >= ?""",
            (now - retry_after_sec, max_retry_count),
        )
        parked = cur.rowcount
    return requeued, parked


def mark_deleted(uids: list[str]) -> None:
    """Hard-delete (kept for tests and explicit use). Production code should
    use mark_pending_removal + confirm_deletions for the grace-period path."""
    if not uids:
        return
    now = int(time.time())
    with get_conn() as conn:
        _mark_dirty_for_photos(conn, uids)
        for start in range(0, len(uids), _SQL_CHUNK):
            chunk = uids[start : start + _SQL_CHUNK]
            qmarks = ",".join("?" * len(chunk))
            conn.execute(
                f"""UPDATE photos
                       SET status='deleted',
                           was_deleted_at=COALESCE(was_deleted_at, ?)
                     WHERE uid IN ({qmarks})
                       AND status!='deleted'""",
                (now, *chunk),
            )


def get_photos(status: str, limit: int = 500, offset: int = 0) -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM photos WHERE status=? ORDER BY capture_time ASC LIMIT ? OFFSET ?",
            (status, limit, offset),
        ).fetchall()


def get_photos_keyset(
    status: str, limit: int = 500, after_rowid: int = 0
) -> list[sqlite3.Row]:
    """Keyset-paginated photos for a status, ordered by rowid.

    Unlike get_photos (OFFSET), each page only scans rows after the previous
    page's last rowid, so paging a large backlog is O(n) instead of O(n²).
    Rows include the implicit ``rowid`` so the caller can advance the cursor.
    """
    with get_conn() as conn:
        return conn.execute(
            "SELECT rowid, * FROM photos "
            "WHERE status=? AND rowid > ? ORDER BY rowid LIMIT ?",
            (status, after_rowid, limit),
        ).fetchall()


def get_photos_without_gps(
    limit: int = 500, offset: int = 0, media_type: str | None = None
) -> list[sqlite3.Row]:
    """Photos with no GPS yet, optionally filtered by media-type prefix.

    Used by the EXIF GPS backfill to sweep photos indexed before the
    fullres loop started extracting coordinates from originals.
    """
    # Only rows the backfill has never inspected (gps_checked_at IS NULL) and
    # that are actually indexed: the sweep re-downloads originals, so it must
    # not spend Proton egress on deleted/errored rows.
    base = (
        "SELECT uid, media_type FROM photos "
        "WHERE gps_lat IS NULL AND gps_lng IS NULL AND gps_checked_at IS NULL "
        "AND status='done' "
    )
    if media_type:
        with get_conn() as conn:
            return conn.execute(
                base + "AND media_type LIKE ? ORDER BY capture_time ASC LIMIT ? OFFSET ?",
                (f"{media_type}%", limit, offset),
            ).fetchall()
    with get_conn() as conn:
        return conn.execute(
            base + "ORDER BY capture_time ASC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()


def mark_gps_checked(uids: list[str]) -> None:
    """Stamp photos the EXIF backfill inspected and found no coordinates in."""
    if not uids:
        return
    now = int(time.time())
    with get_conn() as conn:
        for start in range(0, len(uids), _SQL_CHUNK):
            chunk = uids[start : start + _SQL_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            conn.execute(
                f"UPDATE photos SET gps_checked_at=? WHERE uid IN ({placeholders})",
                [now, *chunk],
            )


def claim_photo_for_download(uid: str) -> bool:
    """Atomically move a photo from 'new' to 'downloading'."""
    with _lock, get_conn() as conn:
        cur = conn.execute(
            "UPDATE photos SET status='downloading' WHERE uid=? AND status='new'", (uid,)
        )
        return cur.rowcount == 1


def claim_photos_for_download(uids: list[str]) -> list[str]:
    """Atomically claim a batch of 'new' photos for download.

    Uses a single UPDATE ... RETURNING so one connection/commit replaces N
    per-uid claims. Only the uids that were actually in status 'new' are
    returned (the rest are left for the next cycle).
    """
    if not uids:
        return []
    with _lock, get_conn() as conn:
        cur = conn.execute(
            f"""UPDATE photos
                   SET status='downloading'
                 WHERE uid IN ({",".join("?" * len(uids))})
                   AND status='new'
                 RETURNING uid""",
            uids,
        )
        return [row[0] for row in cur.fetchall()]


def claim_photo_for_processing(uid: str, conn: sqlite3.Connection | None = None) -> bool:
    """Atomically move a photo from 'downloading' to 'processing'.

    When *conn* is given the claim runs inside that caller-owned transaction
    (the whole per-photo sequence then commits as one). Otherwise it makes its
    own quick commit, serialized against other claims by `_lock`.
    """
    if conn is not None:
        cur = conn.execute(
            "UPDATE photos SET status='processing' WHERE uid=? AND status='downloading'", (uid,)
        )
        return cur.rowcount == 1
    with _lock, get_conn() as conn:
        cur = conn.execute(
            "UPDATE photos SET status='processing' WHERE uid=? AND status='downloading'", (uid,)
        )
        return cur.rowcount == 1


def set_photo_done(
    uid: str,
    thumb_path: str,
    gps: tuple[float, float] | None,
    place: str | None,
    conn: sqlite3.Connection | None = None,
) -> None:
    with _with_conn(conn) as c:
        c.execute(
            """UPDATE photos SET status='done', thumb_path=?, gps_lat=?, gps_lng=?, place=?,
               processed_at=?, error=NULL WHERE uid=?""",
            (
                thumb_path,
                gps[0] if gps else None,
                gps[1] if gps else None,
                place,
                int(time.time()),
                uid,
            ),
        )
        # A photo just joined the counted set (done + thumbnail). Keep the
        # photo_albums mirror complete and flag its albums so the next
        # incremental albums sync counts it (issue #95).
        row = c.execute("SELECT albums FROM photos WHERE uid=?", (uid,)).fetchone()
        uids = set()
        if row and row["albums"]:
            try:
                uids = set(json.loads(row["albums"]))
            except ValueError:
                pass
        c.execute("DELETE FROM photo_albums WHERE photo_uid=?", (uid,))
        if uids:
            c.executemany(
                "INSERT OR IGNORE INTO photo_albums (photo_uid, album_uid) VALUES (?, ?)",
                [(uid, u) for u in uids],
            )
        _mark_albums_dirty(c, uids)


def set_photo_gps(uid: str, lat: float, lng: float) -> None:
    """Persist GPS coordinates read from the photo's own EXIF."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE photos SET gps_lat=?, gps_lng=? WHERE uid=?", (lat, lng, uid)
        )


def set_photo_full(uid: str) -> None:
    """Mark a photo as needing a locally-generated thumbnail (no server preview)."""
    with get_conn() as conn:
        conn.execute("UPDATE photos SET status='full', error=NULL WHERE uid=?", (uid,))


def set_photo_duration(uid: str, duration_sec: float | None) -> None:
    """Persist the ffprobe-measured video duration (no-op for None)."""
    if duration_sec is None:
        return
    with get_conn() as conn:
        conn.execute("UPDATE photos SET duration_sec=? WHERE uid=?", (duration_sec, uid))


def claim_photo_for_full(uid: str) -> bool:
    """Atomically move a photo from 'full' to 'fullres' (full-res being downloaded)."""
    with _lock, get_conn() as conn:
        cur = conn.execute(
            "UPDATE photos SET status='fullres' WHERE uid=? AND status='full'", (uid,)
        )
        return cur.rowcount == 1


def backfill_fullres_images() -> int:
    """Requeue photos that finished without a thumbnail.

    Used at startup to pick up images (e.g. HEIC) that finished before we
    generated local thumbnails, AND videos that pre-date the ffmpeg poster
    pipeline. Videos get a separate requeue so the fullres loop picks the
    right strategy per media type.
    """
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE photos SET status='full', error=NULL "
            "WHERE status='done' AND (thumb_path IS NULL OR thumb_path='') "
            "AND media_type LIKE 'image/%'"
        )
        n = cur.rowcount
        # Videos go to the same 'full' bucket; the fullres loop dispatches on
        # media_type, not status.
        cur = conn.execute(
            "UPDATE photos SET status='full', error=NULL "
            "WHERE status='done' AND (thumb_path IS NULL OR thumb_path='') "
            "AND media_type LIKE 'video/%'"
        )
        n += cur.rowcount
    return n


def set_photo_error(uid: str, error: str, conn: sqlite3.Connection | None = None) -> None:
    with _with_conn(conn) as c:
        # Count the failure: the sync loop re-queues 'error' rows only while
        # retry_count is under the park limit, and nothing else ever moved it
        # for worker/download errors — a permanently failing photo (or a
        # full-size video download) was retried on every scan forever.
        c.execute(
            "UPDATE photos SET status='error', error=?, retry_count=COALESCE(retry_count, 0) + 1 WHERE uid=?",
            (error, uid),
        )


def set_photos_error(uids: list[str], error: str) -> int:
    """Flag a batch of photos as `error` in one commit (not one per uid)."""
    if not uids:
        return 0
    n = 0
    with get_conn() as conn:
        for start in range(0, len(uids), _SQL_CHUNK):
            chunk = uids[start : start + _SQL_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            n += conn.execute(
                "UPDATE photos SET status='error', error=?, retry_count=COALESCE(retry_count, 0) + 1 "
                f"WHERE uid IN ({placeholders})",
                [error, *chunk],
            ).rowcount
    return n


def release_download_claims(uids: list[str]) -> int:
    """Hand claimed-but-undownloaded photos back to `new` (transient bridge failure)."""
    if not uids:
        return 0
    n = 0
    with get_conn() as conn:
        for start in range(0, len(uids), _SQL_CHUNK):
            chunk = uids[start : start + _SQL_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            n += conn.execute(
                f"UPDATE photos SET status='new' WHERE status='downloading' AND uid IN ({placeholders})",
                chunk,
            ).rowcount
    return n


def deleted_photos_to_purge(grace_sec: int) -> list[sqlite3.Row]:
    """Confirmed-deleted rows past the reclaim grace that still hold local media.

    A row is "purged" once thumb_path is NULL and its faces/clips are gone,
    so each full scan only touches rows that still need work instead of
    re-marking every historical deletion.
    """
    cutoff = int(time.time()) - grace_sec
    with get_conn() as conn:
        return conn.execute(
            "SELECT uid, thumb_path FROM photos WHERE status='deleted' "
            "AND (was_deleted_at IS NULL OR was_deleted_at <= ?) "
            "AND (thumb_path IS NOT NULL "
            "     OR EXISTS (SELECT 1 FROM faces f WHERE f.photo_uid = photos.uid) "
            "     OR EXISTS (SELECT 1 FROM clips c WHERE c.photo_uid = photos.uid) "
            "     OR EXISTS (SELECT 1 FROM clips_siglip2 c WHERE c.photo_uid = photos.uid))",
            (cutoff,),
        ).fetchall()


def purge_deleted_photo_media(uids: list[str]) -> set[int]:
    """Drop faces + clips of deleted photos and clear thumb_path; return touched person ids.

    Deleted photos otherwise stay in the face/CLIP matrices forever: search
    results point at thumbnails cleanup_deleted unlinked, and merge
    propagation can pull their faces into people. Callers recount the
    returned people and mark the sidecar dirty.
    """
    if not uids:
        return set()
    touched: set[int] = set()
    with get_conn() as conn:
        for start in range(0, len(uids), _SQL_CHUNK):
            chunk = uids[start : start + _SQL_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT DISTINCT person_id FROM faces WHERE person_id IS NOT NULL "
                f"AND photo_uid IN ({placeholders})", chunk,
            ):
                touched.add(int(r["person_id"]))
            conn.execute(f"DELETE FROM faces WHERE photo_uid IN ({placeholders})", chunk)
            for table in CLIP_TABLES.values():
                conn.execute(f"DELETE FROM {table} WHERE photo_uid IN ({placeholders})", chunk)
            conn.execute(f"DELETE FROM photo_words WHERE photo_uid IN ({placeholders})", chunk)
            _mark_dirty_for_photos(conn, list(chunk))
            conn.execute(f"UPDATE photos SET thumb_path=NULL WHERE uid IN ({placeholders})", chunk)
        for pid in touched:
            _recount_person(pid, conn)
    return touched


def set_photo_deleted(uid: str) -> None:
    with get_conn() as conn:
        _mark_dirty_for_photos(conn, [uid])
        conn.execute("UPDATE photos SET status='deleted' WHERE uid=?", (uid,))


def get_photo(uid: str) -> sqlite3.Row | None:
    with get_conn() as conn:
        return conn.execute("SELECT * FROM photos WHERE uid=?", (uid,)).fetchone()


def get_photos_batch(uids: list[str]) -> dict[str, sqlite3.Row]:
    """Fetch multiple photos by uid in a single query.

    Returns a dict keyed by uid (only uids that exist in the DB).
    """
    if not uids:
        return {}
    out: dict[str, sqlite3.Row] = {}
    with get_conn() as conn:
        for start in range(0, len(uids), _SQL_CHUNK):
            chunk = uids[start : start + _SQL_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT * FROM photos WHERE uid IN ({placeholders})", chunk
            ):
                out[r["uid"]] = r
    return out


def stats() -> dict:
    with get_conn() as conn:
        total = conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
        done = conn.execute("SELECT COUNT(*) FROM photos WHERE status='done'").fetchone()[0]
        done_with_thumb = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE status='done' AND thumb_path IS NOT NULL AND thumb_path != ''"
        ).fetchone()[0]
        done_without_thumb = done - done_with_thumb
        done_without_thumb_videos = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE status='done' "
            "AND (thumb_path IS NULL OR thumb_path='') "
            "AND media_type LIKE 'video/%'"
        ).fetchone()[0]
        done_without_thumb_other = done_without_thumb - done_without_thumb_videos
        # Real denominator: photos actually in the library (excludes 'deleted',
        # which are kept only as historical record). `orphan` surfaces them
        # separately so the UI can show "X indexed, Y orphan" honestly.
        active_total = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE status != 'deleted'"
        ).fetchone()[0]
        # Pending covers all in-flight statuses including the new
        # pending_removal grace-period state so the footer reflects current
        # work, not the misleading '0' from the old counter.
        pending = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE status IN "
            "('new','downloading','processing','pending_removal')"
        ).fetchone()[0]
        # Videos (and other media) currently stuck waiting for full-res /
        # poster extraction. Separate from `pending` because they take much
        # longer and deserve their own visibility.
        stuck_fullres = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE status='full' "
            "AND media_type LIKE 'video/%'"
        ).fetchone()[0]
        orphan = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE status='deleted'"
        ).fetchone()[0]
        faces = conn.execute("SELECT COUNT(*) FROM faces").fetchone()[0]
        clips = clip_count()
        people = conn.execute("SELECT COUNT(*) FROM people").fetchone()[0]
        by_status = {
            r["status"]: r["n"]
            for r in conn.execute("SELECT status, COUNT(*) AS n FROM photos GROUP BY status")
        }
    return {
        "photos": {
            "total": total,
            "active_total": active_total,
            "done": done,
            "done_with_thumb": done_with_thumb,
            "done_without_thumb": done_without_thumb,
            "done_without_thumb_videos": done_without_thumb_videos,
            "done_without_thumb_other": done_without_thumb_other,
            "pending": pending,
            "stuck_fullres": stuck_fullres,
            "orphan": orphan,
            "by_status": by_status,
        },
        "faces": faces,
        "clips": clips,
        "people": people,
    }


# --- faces & people -------------------------------------------------------

def _recount_person(person_id: int, conn: sqlite3.Connection | None = None) -> None:
    """Refresh the denormalized face_count / photo_count for one person.

    Cheap per-person correlated recount, used at every face<->person write
    site so `all_people()` and `get_person()` can read cached counts instead
    of running an expensive join + COUNT(DISTINCT) on every request.

    Passing *conn* keeps the recount inside an enclosing transaction.
    """
    with _with_conn(conn) as c:
        c.execute(
            """UPDATE people
               SET face_count = (SELECT COUNT(*) FROM faces f WHERE f.person_id = people.id),
                   photo_count = (SELECT COUNT(DISTINCT f.photo_uid) FROM faces f
                                  WHERE f.person_id = people.id AND f.photo_uid IS NOT NULL)
               WHERE id = ?""",
            (person_id,),
        )


def _gc_unnamed_person(person_id: int) -> bool:
    """Delete an anonymous, face-less placeholder person row if one exists.

    When a face is unassigned or moved to another person and the source ends up
    with no remaining faces, the now-empty unnamed row would otherwise linger
    forever (named people and any person still owning a face row are untouched).
    Returns True when the row was deleted.
    """
    with get_conn() as conn:
        cur = conn.execute(
            """DELETE FROM people
               WHERE id = ?
                 AND (name IS NULL OR name = '')
                 AND face_count = 0
                 AND NOT EXISTS (SELECT 1 FROM faces WHERE person_id = ?)""",
            (person_id, person_id),
        )
        return cur.rowcount > 0


def small_unnamed_people_ids(min_photos: int) -> list[int]:
    """Anonymous clusters with fewer than `min_photos` photos.

    MIN_CLUSTER_SIZE only shapes NEW clusters; rows created under an older,
    lower setting stay forever (production: 16k of 27k people had < 3
    photos, none of them named). Named people are never included.
    """
    with get_conn() as conn:
        return [
            int(r[0]) for r in conn.execute(
                "SELECT id FROM people WHERE (name IS NULL OR name = '') AND photo_count < ? ORDER BY id",
                (int(min_photos),),
            )
        ]


def delete_people_bulk(person_ids: list[int]) -> int:
    """Delete people rows, releasing their faces back to the unassigned pool.

    The faces keep their embeddings, so the next cluster run can regroup
    them under the current MIN_CLUSTER_SIZE / MIN_SAMPLES; faces that don't
    reach the threshold simply stay unassigned (reviewable in the queue).
    """
    if not person_ids:
        return 0
    deleted = 0
    with get_conn() as conn:
        for start in range(0, len(person_ids), _SQL_CHUNK):
            chunk = person_ids[start : start + _SQL_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            conn.execute(f"UPDATE faces SET person_id=NULL WHERE person_id IN ({placeholders})", chunk)
            deleted += conn.execute(f"DELETE FROM people WHERE id IN ({placeholders})", chunk).rowcount
    invalidate_embedding_cache()
    return deleted


def delete_empty_people() -> int:
    """Sweep every anonymous, face-less placeholder person row.

    The targeted `_gc_unnamed_person` keeps write paths clean, but rows orphaned
    before that guard existed (e.g. faces bulk-deleted outside the current code
    paths) accumulate in bulk here. The single DELETE re-checks the full
    predicate atomically so a face assigned concurrently is never swept; the
    age guard keeps an in-flight clusterer create/assign from being caught in
    between. Idempotent; returns how many rows were deleted.
    """
    with get_conn() as conn:
        cur = conn.execute(
            """DELETE FROM people
               WHERE (name IS NULL OR name = '')
                 AND face_count = 0
                 AND created < ?
                 AND NOT EXISTS (SELECT 1 FROM faces WHERE person_id = people.id)""",
            (int(time.time()) - 3600,),
        )
        return cur.rowcount


def insert_face(
    photo_uid: str,
    person_id: int | None,
    confidence: float,
    bbox: list,
    embedding: bytes,
    conn: sqlite3.Connection | None = None,
) -> int:
    with _with_conn(conn) as c:
        cur = c.execute(
            "INSERT INTO faces (photo_uid, person_id, confidence, bbox, embedding) VALUES (?,?,?,?,?)",
            (photo_uid, person_id, confidence, json.dumps(bbox), sqlite3.Binary(embedding)),
        )
        fid = cur.lastrowid
    if person_id is not None:
        _recount_person(person_id, conn)
    return fid


def count_faces_for_photo(photo_uid: str, conn: sqlite3.Connection | None = None) -> int:
    """How many face rows a photo already has.

    Used by the worker to skip re-running face detection when a photo is
    reprocessed (e.g. a reclaimed photo restored after a false deletion).
    """
    with _with_conn(conn) as c:
        row = c.execute(
            "SELECT COUNT(*) AS n FROM faces WHERE photo_uid=?", (photo_uid,)
        ).fetchone()
        return int(row["n"])


def face_counts_for_photos(uids: list[str]) -> dict[str, int]:
    """Face count per photo for a batch of uids (single GROUP BY query).

    Lets list endpoints stamp `face_count` onto grid payloads without an
    N+1 loop. Uids missing from the faces table are simply absent.
    """
    if not uids:
        return {}
    out: dict[str, int] = {}
    with get_conn() as conn:
        for start in range(0, len(uids), _SQL_CHUNK):
            chunk = uids[start : start + _SQL_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT photo_uid, COUNT(*) AS n FROM faces "
                f"WHERE photo_uid IN ({placeholders}) GROUP BY photo_uid",
                chunk,
            ):
                out[r["photo_uid"]] = int(r["n"])
    return out


def photos_missing_clip(limit: int = 64, exclude: set[str] | None = None,
                        model: str | None = None) -> list[sqlite3.Row]:
    """Done photos with a thumbnail but no embedding for the search model.

    Video posters (the full-res path marks them done without running the
    CLIP worker), and every photo right after switching SEARCH_MODEL.
    """
    exclude = exclude or set()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT uid, thumb_path FROM photos p WHERE status='done' "
            "AND thumb_path IS NOT NULL AND thumb_path != '' "
            f"AND NOT EXISTS (SELECT 1 FROM {_clip_table(model)} c WHERE c.photo_uid = p.uid) "
            "ORDER BY capture_time DESC LIMIT ?",
            (limit + len(exclude),),
        ).fetchall()
    return [r for r in rows if r["uid"] not in exclude][:limit]


def clip_exists(photo_uid: str, conn: sqlite3.Connection | None = None, model: str | None = None) -> bool:
    """Whether a photo already has an embedding for the search model (to skip recomputing it)."""
    with _with_conn(conn) as c:
        row = c.execute(
            f"SELECT 1 FROM {_clip_table(model)} WHERE photo_uid=? LIMIT 1", (photo_uid,)
        ).fetchone()
        return row is not None


@contextmanager
def read_snapshot() -> sqlite3.Connection:
    """A dedicated read-only connection holding one consistent snapshot.

    For long table scans that must see a stable row set (a COUNT followed by
    a cursor walk) without loading the table into memory or touching the
    calling thread's persistent connection.
    """
    conn = sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN")
        yield conn
    finally:
        conn.close()


def all_face_rows() -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            "SELECT id, photo_uid, person_id, embedding FROM faces"
        ).fetchall()


def faces_without_person(limit: int | None = 5000, after_id: int = 0) -> list[sqlite3.Row]:
    """Unassigned faces in id order, optionally starting after ``after_id``."""
    with get_conn() as conn:
        sql = "SELECT * FROM faces WHERE person_id IS NULL AND id > ? ORDER BY id"
        args: tuple = (after_id,)
        if limit is not None:
            sql += " LIMIT ?"
            args = (after_id, limit)
        return conn.execute(sql, args).fetchall()


def assign_face_person(face_id: int, person_id: int) -> None:
    with get_conn() as conn:
        row = conn.execute("SELECT person_id FROM faces WHERE id=?", (face_id,)).fetchone()
        old = row["person_id"] if row else None
        conn.execute("UPDATE faces SET person_id=? WHERE id=?", (person_id, face_id))
    if old is not None and old != person_id:
        _recount_person(old)
        _gc_unnamed_person(old)
    _recount_person(person_id)
    invalidate_embedding_cache()


def assign_faces_person_bulk(face_ids: list[int], person_id: int, only_unassigned: bool = False) -> int:
    """Assign many faces to `person_id` in a single transaction; returns rows changed.

    Chunked so each generated `UPDATE ... IN (...)` stays under SQLite's 999
    placeholder limit. Runs on one connection/commit instead of one per face.

    ``only_unassigned`` makes the write skip faces that already belong to
    someone. Callers that picked their faces from a cache (similarity
    propagation, clustering) must pass it: the cache can be minutes stale,
    and without the guard a face the user just assigned to one person was
    silently moved to another.
    """
    guard = " AND person_id IS NULL" if only_unassigned else ""
    changed = 0
    for start in range(0, len(face_ids), _SQL_CHUNK):
        chunk = face_ids[start : start + _SQL_CHUNK]
        qmarks = ",".join("?" * len(chunk))
        with get_conn() as conn:
            changed += conn.execute(
                "UPDATE faces SET person_id=? WHERE id IN (" + qmarks + ")" + guard,
                (person_id, *chunk),
            ).rowcount
    if face_ids:
        _recount_person(person_id)
    invalidate_embedding_cache()
    return changed


def unassign_face(face_id: int) -> None:
    with get_conn() as conn:
        row = conn.execute("SELECT person_id FROM faces WHERE id=?", (face_id,)).fetchone()
        old = row["person_id"] if row else None
        conn.execute("UPDATE faces SET person_id=NULL WHERE id=?", (face_id,))
    if old is not None:
        _recount_person(old)
        _gc_unnamed_person(old)
    invalidate_embedding_cache()


def create_person(name: str | None, cover_uid: str | None, cover_face_id: int | None = None) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO people (name, cover_uid, cover_face_id, created) VALUES (?,?,?,?)",
            (name, cover_uid, cover_face_id, int(time.time())),
        )
        return cur.lastrowid


def update_person_cover(person_id: int, cover_uid: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE people SET cover_uid=? WHERE id=? AND cover_uid IS NULL",
            (cover_uid, person_id),
        )


def set_person_cover_face(person_id: int, cover_face_id: int) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE people SET cover_face_id=? WHERE id=?", (cover_face_id, person_id))


def set_person_cover_face_if_unset(person_id: int, cover_face_id: int) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE people SET cover_face_id=? WHERE id=? AND cover_face_id IS NULL",
            (cover_face_id, person_id),
        )


def get_person(person_id: int) -> sqlite3.Row | None:
    with get_conn() as conn:
        return conn.execute("SELECT p.* FROM people p WHERE p.id=?", (person_id,)).fetchone()


def people_by_ids(person_ids: list[int]) -> list[sqlite3.Row]:
    """Batch variant of `get_person`: people + face/photo counts for many ids.



    Order is unspecified; callers should map by id. Returns [] when empty.


    """
    if not person_ids:
        return []
    qmarks = ",".join("?" * len(person_ids))
    with get_conn() as conn:
        return conn.execute(
            f"SELECT p.* FROM people p WHERE p.id IN ({qmarks})",
            person_ids,
        ).fetchall()


def live_person_ids(person_ids: list[int]) -> list[int]:
    """Return only the ids in `person_ids` that still have a `people` row.

    The cached person-mean matrix may reference people deleted by a merge
    (the sidecar rewrite lags on the indexer's debounced schedule). Filtering
    candidates through this before rendering or merging guarantees stale ids
    never surface as `person <id> · 0 photos` ghosts or get re-fed into a
    merge. Chunked to stay under SQLite's 999-placeholder limit.
    """
    if not person_ids:
        return []
    live: list[int] = []
    for start in range(0, len(person_ids), _SQL_CHUNK):
        chunk = person_ids[start : start + _SQL_CHUNK]
        qmarks = ",".join("?" * len(chunk))
        with get_conn() as conn:
            rows = conn.execute(
                f"SELECT id FROM people WHERE id IN ({qmarks})", chunk
            ).fetchall()
        live.extend(r["id"] for r in rows)
    return live


def face_embedding(face_id: int) -> bytes | None:
    with get_conn() as conn:
        row = conn.execute("SELECT embedding FROM faces WHERE id=?", (face_id,)).fetchone()
        return row["embedding"] if row else None


def faces_for_photo(photo_uid: str) -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            """SELECT f.id, f.person_id, f.confidence, f.bbox, p.name AS person_name
               FROM faces f LEFT JOIN people p ON p.id = f.person_id
               WHERE f.photo_uid=? ORDER BY f.id""",
            (photo_uid,),
        ).fetchall()


def unassigned_faces(limit: int = 500) -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            """SELECT f.id, f.photo_uid, f.confidence,
                      json_extract(f.bbox, '$[0]') AS bbox_x,
                      json_extract(f.bbox, '$[1]') AS bbox_y,
                      json_extract(f.bbox, '$[2]') AS bbox_w,
                      json_extract(f.bbox, '$[3]') AS bbox_h,
                      ph.thumb_path
               FROM faces f JOIN photos ph ON ph.uid = f.photo_uid
               WHERE f.person_id IS NULL AND ph.status='done'
               ORDER BY f.id ASC LIMIT ?""",
            (limit,),
        ).fetchall()


# Module-level cache of every face embedding as one (N,512) float32 matrix.
# The indexer adds faces continuously, so the cache is short-lived. TTL is
# sized so the ~460 MB matrix / ~13 s load is amortized across requests (the
# interactive face-suggest and face-search endpoints reuse it), while still
# refreshing often enough for the background auto-tag path to see new faces
# within a couple of minutes.
_EMBEDDING_CACHE_TTL = 120.0
_embedding_cache: dict | None = None
_embedding_cache_ts = 0.0
_embedding_cache_lock = threading.Lock()
_embedding_cache_refreshing = False


def _build_embedding_cache() -> dict:
    """Build the face-embedding matrix from the mmap sidecar or the DB.

    Prefers the mmap sidecar written by the indexer; falls back to the
    DB-based cache when sidecar files are absent (first run before indexer
    upgrade). Runs without holding `_embedding_cache_lock` so concurrent
    callers keep serving the stale cache while a refresh builds.
    """
    sidecar = read_face_sidecar()
    if sidecar is not None:
        return sidecar
    ids: list[int] = []
    photo_uids: list[str] = []
    person_ids: list[int | None] = []
    vecs: list[np.ndarray] = []
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, photo_uid, person_id, embedding FROM faces ORDER BY id"
        ).fetchall()
    for r in rows:
        ids.append(r["id"])
        photo_uids.append(r["photo_uid"])
        person_ids.append(r["person_id"])
        vecs.append(np.frombuffer(r["embedding"], dtype=np.float32))
    mat = np.stack(vecs) if vecs else np.zeros((0, 512), dtype=np.float32)
    return {
        "ids": np.asarray(ids, dtype=np.int64),
        "photo_uids": photo_uids,
        "person_ids": person_ids,
        "mat": mat,
    }


def _embedding_cache_data() -> dict:
    """Face-embedding matrix with stale-while-revalidate semantics.

    Returns the cached matrix immediately when fresh. On expiry it serves the
    stale matrix and, guarded against duplication, starts a background thread
    that rebuilds and swaps it — so a ~13 s reload never blocks callers. The
    very first load (empty cache) is synchronous because there is no stale
    copy to serve. The lock is held only for the pointer/flag swap, not for
    the build.
    """
    global _embedding_cache, _embedding_cache_ts, _embedding_cache_refreshing
    _drop_caches_if_generation_changed()
    now = time.time()
    if _embedding_cache is not None and now - _embedding_cache_ts < _EMBEDDING_CACHE_TTL:
        return _embedding_cache
    if _embedding_cache is None:
        # First-ever load: no stale copy to serve yet, build synchronously.
        with _embedding_cache_lock:
            now = time.time()
            if _embedding_cache is not None and now - _embedding_cache_ts < _EMBEDDING_CACHE_TTL:
                return _embedding_cache
            if _embedding_cache is None:
                _embedding_cache = _build_embedding_cache()
                _embedding_cache_ts = time.time()
        return _embedding_cache
    # Expired but a stale copy exists: return it and kick off one background
    # refresh. The refreshing flag (set/cleared under the short lock) prevents
    # a thundering herd of concurrent reloads.
    with _embedding_cache_lock:
        now = time.time()
        if _embedding_cache is not None and now - _embedding_cache_ts < _EMBEDDING_CACHE_TTL:
            return _embedding_cache
        if _embedding_cache_refreshing:
            return _embedding_cache
        _embedding_cache_refreshing = True
    threading.Thread(target=_background_refresh_embedding, daemon=True).start()
    return _embedding_cache


def _background_refresh_embedding() -> None:
    """Rebuild the embedding cache off the caller's thread and swap it in."""
    global _embedding_cache, _embedding_cache_ts, _embedding_cache_refreshing
    try:
        built = _build_embedding_cache()
        with _embedding_cache_lock:
            _embedding_cache = built
            _embedding_cache_ts = time.time()
    finally:
        _embedding_cache_refreshing = False


def similar_faces(embedding: bytes, threshold: float, limit: int = 200) -> list[sqlite3.Row]:
    """Faces (id, photo_uid, person_id, sim) whose cosine similarity to `embedding` is >= threshold."""
    emb = np.frombuffer(embedding, dtype=np.float32)
    data = _embedding_cache_data()
    mat = data["mat"]
    if mat.shape[0] == 0:
        return []
    scores = mat @ emb
    idx = np.flatnonzero(scores >= threshold)
    if idx.size == 0:
        return []
    top = idx[np.argsort(scores[idx])[::-1][:limit]]
    ids = data["ids"]
    uids = data["photo_uids"]
    pids = data["person_ids"]
    return [(int(ids[i]), uids[i], pids[i], float(scores[i])) for i in top]


def rename_person(person_id: int, name: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE people SET name=? WHERE id=?", (name, person_id))


def find_person_by_name(name: str, exclude_id: int | None = None) -> sqlite3.Row | None:
    """Return the first person with this exact name (case-insensitive), else the only one with this alias."""
    skip = -1 if exclude_id is None else exclude_id
    with get_conn() as conn:
        # `= ? COLLATE NOCASE` uses idx_people_name; LOWER(name)= could not.
        row = conn.execute(
            "SELECT * FROM people WHERE name = ? COLLATE NOCASE AND id<>? LIMIT 1", (name, skip)
        ).fetchone()
        if row is not None:
            return row
        rows = conn.execute(
            "SELECT p.* FROM person_aliases a JOIN people p ON p.id = a.person_id WHERE a.alias = ? LIMIT 2",
            (name,),
        ).fetchall()
        return rows[0] if len(rows) == 1 and rows[0]["id"] != skip else None


def people_aliases() -> dict[int, list[str]]:
    """Every person's aliases, by person id."""
    out: dict[int, list[str]] = {}
    with get_conn() as conn:
        for r in conn.execute("SELECT person_id, alias FROM person_aliases ORDER BY person_id, alias"):
            out.setdefault(r["person_id"], []).append(r["alias"])
    return out


def set_person_aliases(person_id: int, aliases: list[str]) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM person_aliases WHERE person_id = ?", (person_id,))
        conn.executemany("INSERT OR IGNORE INTO person_aliases (person_id, alias) VALUES (?, ?)",
                         [(person_id, a) for a in aliases])


def _carry_aliases(conn: sqlite3.Connection, source_ids: list[int], target_id: int) -> None:
    """Give a merge target its sources' aliases; the sources' rows go with them."""
    qmarks = ",".join("?" * len(source_ids))
    conn.execute("INSERT OR IGNORE INTO person_aliases (person_id, alias) "
                 f"SELECT ?, alias FROM person_aliases WHERE person_id IN ({qmarks})", (target_id, *source_ids))
    conn.execute(f"DELETE FROM person_aliases WHERE person_id IN ({qmarks})", source_ids)


def merge_person(source_id: int, target_id: int) -> None:
    """Merge source person into target: move all faces, keep target's cover if
    unset, then delete the source row. The target must exist and differ."""
    if source_id == target_id:
        return
    with get_conn() as conn:
        # backfill cover fields on the target from the source when unset
        src = conn.execute(
            "SELECT name, cover_uid, cover_face_id FROM people WHERE id=?", (source_id,)
        ).fetchone()
        tgt = conn.execute(
            "SELECT name, cover_uid, cover_face_id FROM people WHERE id=?", (target_id,)
        ).fetchone()
        if src and tgt:
            # Keep the target's name; only inherit the source's when the target
            # has none (so merging a named person into an unknown one doesn't
            # lose the name).
            if not tgt["name"] and src["name"]:
                conn.execute(
                    "UPDATE people SET name=? WHERE id=?", (src["name"], target_id)
                )
            if not tgt["cover_uid"] and src["cover_uid"]:
                conn.execute(
                    "UPDATE people SET cover_uid=? WHERE id=?", (src["cover_uid"], target_id)
                )
            if not tgt["cover_face_id"] and src["cover_face_id"]:
                conn.execute(
                    "UPDATE people SET cover_face_id=? WHERE id=?",
                    (src["cover_face_id"], target_id),
                )
        conn.execute(
            "UPDATE faces SET person_id=? WHERE person_id=?", (target_id, source_id)
        )
        _carry_aliases(conn, [source_id], target_id)
        conn.execute("DELETE FROM people WHERE id=?", (source_id,))
    _recount_person(target_id)
    invalidate_embedding_cache()


# SQLite caps parameter placeholders at 999; keep the chunk small enough that
# every generated query (UPDATE has 1 extra placeholder) stays well below it.
_SQL_CHUNK = 500


def merge_people_bulk(source_ids: list[int], target_id: int) -> int:
    """Merge many people into `target_id`, committing once per chunk.

    Mirrors `merge_person` per source: backfill the target's name/cover from
    the sources when unset, re-parent every face onto the target, then delete
    the source rows. Unlike calling `merge_person` N times (one connection +
    commit each), each ~500-id chunk of sources runs its whole merge on a
    single connection and commits once, so a 49k-people dedupe campaign is a
    few dozen commits, not one per source.

    Each source-id merge is independently valid, so committing per chunk means
    the WAL writer lock is held only for the duration of one chunk instead of
    the whole campaign — indexer claims and API writes stay unblocked during
    large merges, and a failure (or a concurrent deletion of the target)
    leaves the already-merged chunks persisted.

    Missing / repeated ids and the target itself are skipped. Returns how many
    source people were actually merged (existing rows deleted).
    """
    seen: set[int] = set()
    ids: list[int] = []
    for sid in source_ids:
        if sid == target_id or sid in seen:
            continue
        seen.add(sid)
        ids.append(sid)
    if not ids:
        return 0
    merged = 0
    for start in range(0, len(ids), _SQL_CHUNK):
        chunk = ids[start : start + _SQL_CHUNK]
        qmarks = ",".join("?" * len(chunk))
        with get_conn() as conn:
            # Re-read the target per chunk so the backfill sees the state
            # committed by the previous chunk (and any concurrent writer).
            tgt = conn.execute(
                "SELECT name, cover_uid, cover_face_id FROM people WHERE id=?", (target_id,)
            ).fetchone()
            if tgt is None:
                return merged
            t_name, t_cover_uid, t_cover_face_id = tgt["name"], tgt["cover_uid"], tgt["cover_face_id"]
            for src in conn.execute(
                "SELECT name, cover_uid, cover_face_id FROM people "
                f"WHERE id IN ({qmarks})",
                chunk,
            ).fetchall():
                if not t_name and src["name"]:
                    t_name = src["name"]
                    conn.execute("UPDATE people SET name=? WHERE id=?", (t_name, target_id))
                if not t_cover_uid and src["cover_uid"]:
                    t_cover_uid = src["cover_uid"]
                    conn.execute("UPDATE people SET cover_uid=? WHERE id=?", (t_cover_uid, target_id))
                if not t_cover_face_id and src["cover_face_id"]:
                    t_cover_face_id = src["cover_face_id"]
                    conn.execute(
                        "UPDATE people SET cover_face_id=? WHERE id=?",
                        (t_cover_face_id, target_id),
                    )
                merged += 1
            conn.execute(
                "UPDATE faces SET person_id=? WHERE person_id IN (" + qmarks + ")",
                (target_id, *chunk),
            )
            _carry_aliases(conn, chunk, target_id)
            conn.execute("DELETE FROM people WHERE id IN (" + qmarks + ")", chunk)
    _recount_person(target_id)
    invalidate_embedding_cache()
    return merged


def split_person(person_id: int, face_ids: list[int], name: str | None = None) -> tuple[int | None, int]:
    """Move `face_ids` (those that belong to `person_id`) to a new person.

    Returns (new_person_id, moved). Nothing is created when none of the
    faces belongs to the person. The source person's cover is cleared when
    its cover face moved, so it falls back to its best remaining face.
    """
    ids = sorted({int(f) for f in face_ids})
    if not ids:
        return None, 0
    with get_conn() as conn:
        owned: list[int] = []
        for start in range(0, len(ids), _SQL_CHUNK):
            chunk = ids[start : start + _SQL_CHUNK]
            qmarks = ",".join("?" * len(chunk))
            owned += [r[0] for r in conn.execute(
                f"SELECT id FROM faces WHERE person_id=? AND id IN ({qmarks})", (person_id, *chunk))]
        if not owned:
            return None, 0
        first = conn.execute(
            "SELECT id, photo_uid FROM faces WHERE id IN (%s) ORDER BY confidence DESC LIMIT 1"
            % ",".join("?" * min(len(owned), _SQL_CHUNK)), owned[:_SQL_CHUNK],
        ).fetchone()
        cur = conn.execute(
            "INSERT INTO people (name, cover_uid, cover_face_id, created) VALUES (?,?,?,?)",
            (name or None, first["photo_uid"], first["id"], int(time.time())),
        )
        new_id = int(cur.lastrowid)
        for start in range(0, len(owned), _SQL_CHUNK):
            chunk = owned[start : start + _SQL_CHUNK]
            qmarks = ",".join("?" * len(chunk))
            conn.execute(f"UPDATE faces SET person_id=? WHERE id IN ({qmarks})", (new_id, *chunk))
        src = conn.execute("SELECT cover_face_id FROM people WHERE id=?", (person_id,)).fetchone()
        if src and src["cover_face_id"] in set(owned):
            conn.execute("UPDATE people SET cover_face_id=NULL, cover_uid=NULL WHERE id=?", (person_id,))
    _recount_person(person_id)
    _recount_person(new_id)
    invalidate_embedding_cache()
    return new_id, len(owned)


MERGE_LOG_KEEP_SEC = 30 * 86400


def snapshot_merge(target_id: int, source_ids: list[int]) -> dict:
    """Capture what a merge of `source_ids` into `target_id` is about to change."""
    aliases = people_aliases()
    with get_conn() as conn:
        tgt = conn.execute(
            "SELECT name, cover_uid, cover_face_id FROM people WHERE id=?", (target_id,)
        ).fetchone()
        target_faces = [r[0] for r in conn.execute("SELECT id FROM faces WHERE person_id=?", (target_id,))]
        sources = []
        for start in range(0, len(source_ids), _SQL_CHUNK):
            chunk = [int(x) for x in source_ids[start : start + _SQL_CHUNK]]
            qmarks = ",".join("?" * len(chunk))
            rows = conn.execute(
                f"SELECT id, name, cover_uid, cover_face_id, created FROM people WHERE id IN ({qmarks})", chunk
            ).fetchall()
            faces: dict[int, list[int]] = {}
            for f in conn.execute(f"SELECT id, person_id FROM faces WHERE person_id IN ({qmarks})", chunk):
                faces.setdefault(f["person_id"], []).append(f["id"])
            for r in rows:
                sources.append({
                    "id": r["id"], "name": r["name"], "cover_uid": r["cover_uid"],
                    "cover_face_id": r["cover_face_id"], "created": r["created"],
                    "face_ids": faces.get(r["id"], []), "aliases": aliases.get(r["id"], []),
                })
    return {
        "target_id": target_id,
        "target_before": {**dict(tgt), "aliases": aliases.get(target_id, [])} if tgt else None,
        "target_faces": target_faces,
        "sources": sources,
    }


def record_merge(snapshot: dict) -> int | None:
    """Journal a completed merge; returns the undo id (None when nothing merged)."""
    sids = [src["id"] for src in snapshot["sources"]]
    if not sids:
        return None
    before = set(snapshot["target_faces"])
    moved = {f for src in snapshot["sources"] for f in src["face_ids"]}
    now = int(time.time())
    still = set(live_person_ids(sids))
    merged = [src for src in snapshot["sources"] if src["id"] not in still]
    if not merged:
        return None
    with get_conn() as conn:
        after = {r[0] for r in conn.execute("SELECT id FROM faces WHERE person_id=?", (snapshot["target_id"],))}
        data = {
            "target_before": snapshot["target_before"],
            "sources": merged,
            # Unassigned faces the post-merge propagation pulled onto the target.
            "propagated": sorted(after - before - moved),
        }
        conn.execute("DELETE FROM merge_log WHERE created_at < ?", (now - MERGE_LOG_KEEP_SEC,))
        cur = conn.execute(
            "INSERT INTO merge_log (created_at, target_id, data) VALUES (?, ?, ?)",
            (now, snapshot["target_id"], json.dumps(data)),
        )
        return int(cur.lastrowid)


def recent_merges(limit: int = 20) -> list[dict]:
    """Newest merges that can still be undone."""
    cutoff = int(time.time()) - MERGE_LOG_KEEP_SEC
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT m.id, m.created_at, m.target_id, m.data, p.name AS target_name "
            "FROM merge_log m LEFT JOIN people p ON p.id = m.target_id "
            "WHERE m.created_at >= ? ORDER BY m.id DESC LIMIT ?",
            (cutoff, limit),
        ).fetchall()
    out = []
    for r in rows:
        data = json.loads(r["data"])
        srcs = data.get("sources", [])
        out.append({
            "id": r["id"], "created_at": r["created_at"], "target_id": r["target_id"],
            "target_name": r["target_name"],
            "source_names": [src["name"] for src in srcs],
            "source_count": len(srcs),
            "face_count": sum(len(src["face_ids"]) for src in srcs),
        })
    return out


class MergeUndoError(Exception):
    pass


def undo_merge(log_id: int) -> dict:
    """Revert a journaled merge: recreate the source people and move their faces back.

    Faces that were reassigned elsewhere since the merge stay where they are;
    only faces still on the target move back. Raises MergeUndoError when the
    entry is gone or the target person no longer exists.
    """
    with get_conn() as conn:
        row = conn.execute("SELECT target_id, data FROM merge_log WHERE id=?", (log_id,)).fetchone()
        if row is None:
            raise MergeUndoError("merge not found (already undone or expired)")
        target_id = row["target_id"]
        if conn.execute("SELECT 1 FROM people WHERE id=?", (target_id,)).fetchone() is None:
            raise MergeUndoError("the merged person no longer exists")
        data = json.loads(row["data"])
        restored: list[int] = []
        for src in data.get("sources", []):
            pid = src["id"]
            if conn.execute("SELECT 1 FROM people WHERE id=?", (pid,)).fetchone() is None:
                conn.execute(
                    "INSERT INTO people (id, name, cover_uid, cover_face_id, created) VALUES (?, ?, ?, ?, ?)",
                    (pid, src["name"], src["cover_uid"], src["cover_face_id"], src.get("created")),
                )
            else:
                cur = conn.execute(
                    "INSERT INTO people (name, cover_uid, cover_face_id, created) VALUES (?, ?, ?, ?)",
                    (src["name"], src["cover_uid"], src["cover_face_id"], src.get("created")),
                )
                pid = int(cur.lastrowid)
            kept = {a.lower() for a in (data.get("target_before") or {}).get("aliases", [])}
            for alias in src.get("aliases", []):
                conn.execute("INSERT OR IGNORE INTO person_aliases (person_id, alias) VALUES (?, ?)", (pid, alias))
                if alias.lower() not in kept:
                    conn.execute("DELETE FROM person_aliases WHERE person_id=? AND alias=?", (target_id, alias))
            ids = src.get("face_ids", [])
            for start in range(0, len(ids), _SQL_CHUNK):
                chunk = ids[start : start + _SQL_CHUNK]
                qmarks = ",".join("?" * len(chunk))
                conn.execute(
                    f"UPDATE faces SET person_id=? WHERE person_id=? AND id IN ({qmarks})",
                    (pid, target_id, *chunk),
                )
            restored.append(pid)
        prop = data.get("propagated", [])
        for start in range(0, len(prop), _SQL_CHUNK):
            chunk = prop[start : start + _SQL_CHUNK]
            qmarks = ",".join("?" * len(chunk))
            conn.execute(
                f"UPDATE faces SET person_id=NULL WHERE person_id=? AND id IN ({qmarks})",
                (target_id, *chunk),
            )
        before = data.get("target_before") or {}
        cur = conn.execute(
            "SELECT name, cover_uid, cover_face_id FROM people WHERE id=?", (target_id,)
        ).fetchone()
        srcs = data.get("sources", [])
        for col in ("name", "cover_uid", "cover_face_id"):
            # Only undo a field the merge itself filled from a source.
            if not before.get(col) and cur[col] and any(cur[col] == src.get(col) for src in srcs):
                conn.execute(f"UPDATE people SET {col}=NULL WHERE id=?", (target_id,))
        conn.execute("DELETE FROM merge_log WHERE id=?", (log_id,))
    for pid in [target_id, *restored]:
        _recount_person(pid)
    invalidate_embedding_cache()
    return {"target_id": target_id, "restored": restored}


def face_ids_for_people(person_ids: list[int]) -> list[int]:
    """All face ids belonging to any of `person_ids`, in one chunked query.

    Used to bulk-drop crop-cache files for many people at once instead of one
    connection per person. Returns [] when empty.
    """
    if not person_ids:
        return []
    seen: set[int] = set()
    out: list[int] = []
    for start in range(0, len(person_ids), _SQL_CHUNK):
        chunk = person_ids[start : start + _SQL_CHUNK]
        qmarks = ",".join("?" * len(chunk))
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT id FROM faces WHERE person_id IN (" + qmarks + ")", chunk
            ).fetchall()
        for r in rows:
            if r["id"] not in seen:
                seen.add(r["id"])
                out.append(r["id"])
    return out


def person_mean_embedding(person_id: int) -> np.ndarray | None:
    """Mean of a person's face embeddings (L2-normalized), or None."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT embedding FROM faces WHERE person_id=? AND embedding IS NOT NULL",
            (person_id,),
        ).fetchall()
    if not rows:
        return None
    mats = np.stack([np.frombuffer(r["embedding"], dtype=np.float32) for r in rows])
    mean = mats.mean(axis=0)
    norm = float(np.linalg.norm(mean))
    if norm == 0:
        return None
    return (mean / norm).astype(np.float32)


def person_mean_embeddings() -> dict[int, np.ndarray]:
    """Mean embedding per person, computed with a single query.

    Returns {person_id: L2-normalized mean embedding} for every person that
    has at least one face embedding.
    """
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT person_id, embedding FROM faces "
            "WHERE person_id IS NOT NULL AND embedding IS NOT NULL"
        ).fetchall()
    if not rows:
        return {}
    by_person: dict[int, list[np.ndarray]] = {}
    for r in rows:
        by_person.setdefault(r["person_id"], []).append(
            np.frombuffer(r["embedding"], dtype=np.float32)
        )
    out: dict[int, np.ndarray] = {}
    for pid, mats in by_person.items():
        mean = np.stack(mats).mean(axis=0)
        norm = float(np.linalg.norm(mean))
        if norm > 0:
            out[pid] = (mean / norm).astype(np.float32)
    return out

_person_means_cache: dict[int, np.ndarray] | None = None
_person_means_cache_ts = 0.0
# Stacked form of `_person_means_cache` as (pids, M): row i of M is the
# L2-normalized mean embedding of person pids[i]. Built once per cache
# generation alongside the dict so per-request np.stack is avoided.
_person_means_matrix: tuple[np.ndarray, np.ndarray] | None = None
_EMPTY_PIDS = np.zeros(0, dtype=np.int64)
_EMPTY_MAT = np.zeros((0, 512), dtype=np.float32)


def person_mean_embeddings_from_cache() -> dict[int, np.ndarray]:
    """Person-mean embeddings derived from the shared cached face matrix.

    Unlike `person_mean_embeddings()` (which issues a fresh ~180 k-row SQLite
    fetch on every call), this reuses `_embedding_cache_data()` so the
    expensive load is amortized across requests within the cache TTL. The
    means are computed vectorized via ``np.add.reduceat`` over the sorted
    person-id axis. Used by the interactive "top matches" suggest endpoint.


    The computed means are themselves cached, keyed to the embedding-matrix
    load timestamp: recomputed only when the underlying matrix reloads
    (every ~120 s), NOT on every suggest request.

    The stacked (P, 512) matrix is assembled here too (once per cache
    generation) and exposed via `person_mean_matrix_from_cache()`, so the
    suggest / similar / merge-all endpoints never re-stack the dict.

    """
    global _person_means_cache, _person_means_cache_ts, _person_means_matrix
    data = _embedding_cache_data()
    mat = data["mat"]
    person_ids = data["person_ids"]
    if _person_means_cache is not None and _person_means_cache_ts == _embedding_cache_ts:
        return _person_means_cache
    if mat.shape[0] == 0 or not person_ids:
        _person_means_cache = {}
        _person_means_matrix = (_EMPTY_PIDS, _EMPTY_MAT)
        _person_means_cache_ts = _embedding_cache_ts
        return _person_means_cache
    mask = np.array([p is not None for p in person_ids], dtype=bool)
    if not mask.any():
        _person_means_cache = {}
        _person_means_matrix = (_EMPTY_PIDS, _EMPTY_MAT)
        _person_means_cache_ts = _embedding_cache_ts
        return _person_means_cache
    sub = mat[mask]
    spids = np.array([p for p in person_ids if p is not None], dtype=np.int64)
    order = np.argsort(spids, kind="stable")
    sorted_pids = spids[order]
    sorted_mat = sub[order]
    unique, first_idx = np.unique(sorted_pids, return_index=True)
    sums = np.add.reduceat(sorted_mat, first_idx, axis=0)
    counts = np.diff(np.append(first_idx, len(sorted_pids)))[:, None]
    means = sums / counts
    norms = np.linalg.norm(means, axis=1, keepdims=True)
    out: dict[int, np.ndarray] = {}
    for i, u in enumerate(unique):
        n = norms[i, 0]
        if n != 0:
            out[int(u)] = (means[i] / n).astype(np.float32)
    # Insertion order matches the dict keys (unique is sorted), so row i of M
    # is the mean embedding of person pids[i]. Publish dict, matrix and
    # generation stamp together under the lock so a concurrent reader never
    # pairs a new dict with an old matrix.
    matrix = (
        np.array(list(out.keys()), dtype=np.int64),
        np.stack(list(out.values())) if out else _EMPTY_MAT,
    )
    with _embedding_cache_lock:
        _person_means_cache = out
        _person_means_matrix = matrix
        _person_means_cache_ts = _embedding_cache_ts
    return out


def person_mean_matrix_from_cache() -> tuple[np.ndarray, np.ndarray]:
    """Person-mean embeddings as a stacked (P, 512) matrix, cached per generation.

    Returns `(pids, M)` where row i of M is the L2-normalized mean embedding
    of person `pids[i]`. Built once when `person_mean_embeddings_from_cache`
    (re)computes the means — i.e. once per embedding-cache load (~120 s), not
    per request — so the ~100 MB stacking cost at 49k people is amortized
    instead of paid on every suggest / similar / merge-all call.
    """
    person_mean_embeddings_from_cache()
    matrix = _person_means_matrix
    if matrix is None:  # pragma: no cover - defensive; dict func always sets it
        means = person_mean_embeddings_from_cache()
        matrix = (
            _EMPTY_PIDS if not means else np.array(list(means.keys()), dtype=np.int64),
            _EMPTY_MAT if not means else np.stack(list(means.values())),
        )
    return matrix


def invalidate_embedding_cache() -> None:
    """Drop the cached face-embedding matrix, person means, and face sidecar.

    Mutations that change which faces belong to which person (merge, bulk
    merge, face (re)assignment, deletion) must call this so the next
    ``person_mean_matrix_from_cache`` / ``_embedding_cache_data`` read rebuilds
    from the DB/sidecar instead of serving stale person_ids. Without it a
    just-merged-away person lingers in the cached `pids` array and is rendered
    via the missing-row fallback (``person <id> · 0 photos · 0 faces``) until
    the ~120 s TTL expires.

    The face sidecar mmap is dropped too (`sidecar.invalidate_face_cache`) so a
    rebuild re-reads the indexer's on-disk rewrite; note that the indexer only
    rewrites the sidecar on its own debounced schedule, so the api.py live-row
    filter is the hard guarantee against a still-stale on-disk file.
    """
    global _embedding_cache, _embedding_cache_ts, _person_means_cache
    global _person_means_cache_ts, _person_means_matrix, _seen_generation
    invalidate_face_cache()
    with _embedding_cache_lock:
        _embedding_cache = None
        _embedding_cache_ts = 0.0
        _person_means_cache = None
        _person_means_cache_ts = 0.0
        _person_means_matrix = None
    # Tell the OTHER processes (sibling uvicorn workers, the indexer) too.
    try:
        _seen_generation = bump_cache_generation()
    except Exception:  # pragma: no cover - a failed bump only delays coherence
        log.warning("cache generation bump failed", exc_info=True)


_GENERATION_KEY = "people_generation"
_seen_generation: int | None = None


def bump_cache_generation() -> int:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO cache_state (key, value) VALUES (?, 1) "
            "ON CONFLICT(key) DO UPDATE SET value = value + 1",
            (_GENERATION_KEY,),
        )
        return int(conn.execute("SELECT value FROM cache_state WHERE key=?", (_GENERATION_KEY,)).fetchone()[0])


# Signed-URL epoch. It is mixed into the HMAC of every signed media URL, so
# bumping it invalidates all outstanding ones at once (they otherwise stay
# valid for up to an hour, with no way to revoke them). Bumped when a user is
# disabled or deleted, changes password, or has all sessions revoked.
_SIGN_EPOCH_KEY = "sign_epoch"
_SIGN_EPOCH_TTL = 15.0
_SIGN_EPOCH_MAX_STALE = 300.0


class SignEpochUnavailable(RuntimeError):
    """The signed-URL epoch could not be read and no recent value is cached."""

_sign_epoch_cache: tuple[float, int] | None = None


def sign_epoch() -> int:
    """Current signed-URL epoch (0 until first bumped). Cached per process.

    A media request must not cost a query, so each worker re-reads it at most
    every _SIGN_EPOCH_TTL seconds; another worker's bump is honoured within
    that window.

    Fails closed: if the value cannot be read, the last known one is used
    only while it is younger than _SIGN_EPOCH_MAX_STALE; after that (or with
    nothing cached) this raises SignEpochUnavailable, and signed URLs are
    neither minted nor accepted. Falling back to epoch 0 would quietly
    re-validate every URL a bump had revoked.
    """
    global _sign_epoch_cache
    now = time.time()
    cached = _sign_epoch_cache
    if cached is not None and now - cached[0] < _SIGN_EPOCH_TTL:
        return cached[1]
    try:
        with get_conn() as conn:
            row = conn.execute("SELECT value FROM cache_state WHERE key=?", (_SIGN_EPOCH_KEY,)).fetchone()
        value = int(row[0]) if row else 0
    except Exception as exc:
        if cached is not None and now - cached[0] < _SIGN_EPOCH_MAX_STALE:
            return cached[1]
        raise SignEpochUnavailable("signed-URL epoch could not be read") from exc
    _sign_epoch_cache = (now, value)
    return value


def bump_sign_epoch() -> int:
    """Invalidate every outstanding signed media URL."""
    global _sign_epoch_cache
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO cache_state (key, value) VALUES (?, 1) "
            "ON CONFLICT(key) DO UPDATE SET value = value + 1",
            (_SIGN_EPOCH_KEY,),
        )
        value = int(conn.execute("SELECT value FROM cache_state WHERE key=?", (_SIGN_EPOCH_KEY,)).fetchone()[0])
    _sign_epoch_cache = (time.time(), value)
    return value


def current_cache_generation() -> int:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM cache_state WHERE key=?", (_GENERATION_KEY,)).fetchone()
    return int(row[0]) if row else 0


def _drop_caches_if_generation_changed() -> None:
    """Cheap PK lookup on every cached read: drop this process's caches when
    another process invalidated (merge, reassignment) since we last looked."""
    global _seen_generation, _embedding_cache, _embedding_cache_ts
    global _person_means_cache, _person_means_cache_ts, _person_means_matrix
    try:
        gen = current_cache_generation()
    except Exception:  # pragma: no cover
        return
    if _seen_generation is None:
        _seen_generation = gen
        return
    if gen != _seen_generation:
        _seen_generation = gen
        invalidate_face_cache()
        with _embedding_cache_lock:
            _embedding_cache = None
            _embedding_cache_ts = 0.0
            _person_means_cache = None
            _person_means_cache_ts = 0.0
            _person_means_matrix = None


def _like_escape(s: str) -> str:
    """Escape LIKE wildcards so user input is matched literally."""
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def all_people(q: str | None = None, limit: int | None = None, offset: int = 0) -> list[sqlite3.Row]:
    """People ordered by photo_count DESC.

    With `q`, restricts to people whose name or an alias contains the query
    (case-insensitive substring). With `limit`/`offset`, paginates.
    """
    sql = (
        "SELECT p.id, p.name, p.cover_uid, p.cover_face_id, "
        "       p.face_count, p.photo_count "
        "FROM people p "
    )
    params: list = []
    if q:
        sql += ("WHERE (p.name COLLATE NOCASE LIKE ? ESCAPE '\\' OR p.id IN "
                "(SELECT person_id FROM person_aliases WHERE alias LIKE ? ESCAPE '\\')) ")
        params += [f"%{_like_escape(q)}%"] * 2
    sql += "ORDER BY p.photo_count DESC, p.id ASC"
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params += [limit, offset]
    with get_conn() as conn:
        return conn.execute(sql, params).fetchall()


def count_people(q: str | None = None) -> int:
    """Total people (optionally matching `q`). Cheap — uses no joins."""
    with get_conn() as conn:
        if q:
            return conn.execute(
                "SELECT COUNT(*) FROM people WHERE name COLLATE NOCASE LIKE ? ESCAPE '\\'",
                (f"%{_like_escape(q)}%",),
            ).fetchone()[0]
        return conn.execute("SELECT COUNT(*) FROM people").fetchone()[0]


def photos_for_person(person_id: int, limit: int = 200, offset: int = 0) -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            """SELECT ph.* FROM photos ph
               WHERE ph.uid IN (
                   SELECT DISTINCT f.photo_uid FROM faces f
                   WHERE f.person_id=? AND f.photo_uid IS NOT NULL
               )
               AND ph.status='done'
               ORDER BY ph.capture_time DESC LIMIT ? OFFSET ?""",
            (person_id, limit, offset),
        ).fetchall()


def count_faces_for_person(person_id: int) -> int:
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM faces WHERE person_id=?", (person_id,)).fetchone()[0]


def faces_for_person(person_id: int, limit: int = 500) -> list[sqlite3.Row]:
    """Every face belonging to a person (id, photo_uid, confidence, bbox).

    Used by the cover picker so a person's cover photo can be chosen from
    any of their detected faces. bbox is returned as the raw JSON string;
    callers deserialize it with json.loads.
    """
    with get_conn() as conn:
        return conn.execute(
            """SELECT f.id, f.photo_uid, f.confidence, f.bbox
               FROM faces f
               WHERE f.person_id=? AND f.photo_uid IS NOT NULL
               ORDER BY f.confidence DESC, f.id ASC
               LIMIT ?""",
            (person_id, limit),
        ).fetchall()


# --- clips ----------------------------------------------------------------
# One table per search model, so switching SEARCH_MODEL re-embeds the library
# in the background while search keeps using the previous model's vectors.

CLIP_TABLES = {"clip": "clips", "siglip2": "clips_siglip2"}


def _clip_table(model: str | None = None) -> str:
    return CLIP_TABLES[model or settings.search_model]


def insert_clip(photo_uid: str, embedding: bytes, conn: sqlite3.Connection | None = None,
                model: str | None = None) -> None:
    with _with_conn(conn) as c:
        c.execute(
            f"INSERT INTO {_clip_table(model)} (photo_uid, embedding) VALUES (?,?) "
            "ON CONFLICT(photo_uid) DO UPDATE SET embedding=excluded.embedding",
            (photo_uid, sqlite3.Binary(embedding)),
        )


def all_clips(model: str | None = None) -> list[sqlite3.Row]:
    with get_conn() as conn:
        try:
            return conn.execute(f"SELECT photo_uid, embedding FROM {_clip_table(model)}").fetchall()
        except sqlite3.OperationalError:  # table not created yet: the indexer migrates, not the API
            return []


def clip_count(model: str | None = None) -> int:
    with get_conn() as conn:
        try:
            return conn.execute(f"SELECT COUNT(*) FROM {_clip_table(model)}").fetchone()[0]
        except sqlite3.OperationalError:
            return 0


# --- search helpers -------------------------------------------------------

def search_photos_by_place(query: str, limit: int = 200, offset: int = 0) -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM photos WHERE status='done' AND thumb_path IS NOT NULL "
            "AND thumb_path != '' AND hidden = 0 AND place IS NOT NULL "
            "AND place COLLATE NOCASE LIKE ? ESCAPE '\\' "
            "ORDER BY capture_time DESC LIMIT ? OFFSET ?",
            (f"%{_like_escape(query)}%", limit, offset),
        ).fetchall()


def place_stats(limit: int = 500, q: str | None = None) -> list[sqlite3.Row]:
    """Aggregate distinct places with photo counts, most popular first.

    Returns rows with (place, city, photo_count) where city is the first
    segment of `place` (before the comma). With `q`, restricts to places
    whose name contains the query (case-insensitive substring).
    """
    sql = (
        "SELECT place, COUNT(*) AS photo_count FROM photos "
        "WHERE status='done' AND place IS NOT NULL "
    )
    params: list = []
    if q:
        sql += "AND place COLLATE NOCASE LIKE ? ESCAPE '\\' "
        params.append(f"%{_like_escape(q)}%")
    sql += "GROUP BY place ORDER BY photo_count DESC LIMIT ?"
    params.append(limit)
    with get_conn() as conn:
        return conn.execute(sql, params).fetchall()


def count_places() -> int:
    """Total number of distinct places with photos."""
    with get_conn() as conn:
        return conn.execute(
            "SELECT COUNT(DISTINCT place) FROM photos "
            "WHERE status='done' AND place IS NOT NULL"
        ).fetchone()[0]


def map_markers(limit: int = 1000, q: str | None = None) -> list[sqlite3.Row]:
    """Aggregate distinct places with photo counts and mean GPS coordinates.

    Returns rows with (place, city, photo_count, lat, lng, cover_uid) where city is the
    first segment of `place` (before the comma) and cover_uid is the uid of a
    representative photo for that place.

    Performance note (issue #5): the previous implementation used a correlated
    scalar subquery for ``cover_uid`` which SQLite executes once per output
    row (``EXPLAIN QUERY PLAN`` reported ``CORRELATED SCALAR SUBQUERY 1``).
    On the live 79 k-row DB this drove /api/map cold latency to ~134 ms.

    The new implementation computes ``MAX(capture_time)`` per place in a CTE
    (walked by ``idx_photos_place``), then joins back to ``photos`` on
    ``(place, capture_time)`` to recover the cover uid. The cover join
    probes the new partial index ``idx_photos_done_time`` so the cover CTE
    is built once and the JOIN is O(places) rather than
    O(rows × correlated subquery). On the live prod DB this drops cold
    latency to ~24 ms (well under the 60 ms target). ``uid`` is used as a
    tiebreaker for the rare case where two photos share both ``place`` and
    ``capture_time`` (clock-skew duplicates): without it the JOIN would
    emit multiple cover rows for the same place and inflate the result
    set. Validated against the prod DB: byte-for-byte identical to the
    previous correlated-subquery formulation.
    """
    q_clause = "AND place COLLATE NOCASE LIKE ? ESCAPE '\\' " if q else ""
    params: list = []
    if q:
        params.append(f"%{_like_escape(q)}%")
    with get_conn() as conn:
        return conn.execute(
            f"""
            WITH places AS (
              SELECT place,
                     COUNT(*) AS photo_count,
                     AVG(gps_lat) AS lat,
                     AVG(gps_lng) AS lng
              FROM photos
              WHERE status='done'
                AND place IS NOT NULL
                AND gps_lat IS NOT NULL
                AND gps_lng IS NOT NULL
                AND thumb_path IS NOT NULL
                AND thumb_path != ''
                {q_clause}
              GROUP BY place
            ),
            newest AS (
              SELECT place, MAX(capture_time) AS cover_ts
              FROM photos
              WHERE status='done'
                AND thumb_path IS NOT NULL
                AND thumb_path != ''
                AND place IS NOT NULL
              GROUP BY place
            ),
            cover AS (
              SELECT place, uid AS cover_uid
              FROM (
                SELECT n.place, p.uid,
                       ROW_NUMBER() OVER (
                         PARTITION BY n.place ORDER BY p.uid ASC
                       ) AS rn
                FROM newest n
                JOIN photos p
                  ON p.place = n.place
                 AND p.capture_time = n.cover_ts
                 AND p.status='done'
                 AND p.thumb_path IS NOT NULL
                 AND p.thumb_path != ''
              )
              WHERE rn = 1
            )
            SELECT p.place,
                   p.photo_count,
                   p.lat,
                   p.lng,
                   c.cover_uid
            FROM places p
            LEFT JOIN cover c ON c.place = p.place
            ORDER BY p.photo_count DESC
            LIMIT ?
            """,
            (*params, limit),
        ).fetchall()


def done_photos(limit: int = 200, offset: int = 0, before: int | None = None,
                only_favorites: bool = False, include_archived: bool = True,
                user_id: int | None = None, after: int | None = None,
                cursor: tuple[int | None, str] | None = None) -> list[sqlite3.Row]:
    """Indexed photos with thumbnails, newest first.

    `before` optionally restricts to photos captured at or before the given
    epoch timestamp (used as a date-anchor jump).

    `after` returns the photos captured strictly after the given timestamp,
    paged from the closest one outwards (offset counts from `after`), but
    still returned newest first. The grid uses it to scroll back up towards
    today after a date jump.

    `only_favorites=True` returns only photos the given user has favorited
    (used by the Favorites view). `include_archived=False` hides archived
    photos from the default grid — they remain accessible from the Archive view.

    `cursor` = (capture_time, uid) of the last photo already shown: keyset
    paging that stays fast at any depth (OFFSET walks every skipped row) and
    never repeats or skips a photo when new ones arrive. It replaces `offset`.
    Newest-first order is (capture_time DESC, uid DESC), undated photos last.
    """
    params: list = []
    if only_favorites:
        if user_id is None:
            return []
        # Drive from the (small) favourites set: with the INDEXED BY hint the
        # planner walked the whole done-photos index newest-first probing the
        # favourites subquery per row.
        sql = (
            "SELECT p.* FROM user_favorites uf JOIN photos p ON p.uid = uf.photo_uid "
            "WHERE uf.user_id=? AND p.status='done' AND p.thumb_path IS NOT NULL "
            "AND p.thumb_path != '' AND p.hidden = 0"
        )
        params.append(user_id)
    else:
        sql = (
            "SELECT * FROM photos INDEXED BY idx_photos_done_time "
            "WHERE status='done' AND thumb_path IS NOT NULL AND thumb_path != '' "
            "AND hidden = 0"
        )
    if not include_archived:
        sql += " AND archived = 0"
    if before is not None:
        sql += " AND capture_time <= ?"
        params.append(before)
    if after is not None:
        sql += " AND capture_time > ? ORDER BY capture_time ASC LIMIT ? OFFSET ?"
        params += [after, limit, offset]
        with get_conn() as conn:
            return conn.execute(sql, params).fetchall()[::-1]
    if cursor is not None:
        ctime, cuid = cursor
        undated = f"SELECT * FROM ({sql} AND capture_time IS NULL AND uid < ? ORDER BY uid DESC LIMIT ?)"
        if ctime is None:
            with get_conn() as conn:
                return conn.execute(undated, [*params, cuid, limit]).fetchall()
        # Two index seeks instead of one OR (which forces a scan from the top):
        # the dated rows at/below the cursor, then the undated tail.
        dated = (f"SELECT * FROM ({sql} AND capture_time <= ? AND NOT (capture_time = ? AND uid >= ?) "
                 "ORDER BY capture_time DESC, uid DESC LIMIT ?)")
        compound = (f"SELECT * FROM ({dated} UNION ALL {undated}) "
                    "ORDER BY capture_time IS NULL, capture_time DESC, uid DESC LIMIT ?")
        with get_conn() as conn:
            return conn.execute(
                compound, [*params, ctime, ctime, cuid, limit, *params, "\uffff", limit, limit]
            ).fetchall()
    sql += " ORDER BY capture_time DESC, uid DESC LIMIT ? OFFSET ?"
    params += [limit, offset]
    with get_conn() as conn:
        return conn.execute(sql, params).fetchall()


def photo_cursor(row: sqlite3.Row) -> str:
    """Opaque keyset cursor for done_photos(cursor=...)."""
    t = row["capture_time"]
    return f"{'' if t is None else int(t)}:{row['uid']}"


def parse_photo_cursor(raw: str) -> tuple[int | None, str] | None:
    t, sep, uid = (raw or "").partition(":")
    if not sep or not uid:
        return None
    if t == "":
        return None, uid
    try:
        return int(t), uid
    except ValueError:
        return None


def archived_photos(limit: int = 200, offset: int = 0) -> list[sqlite3.Row]:
    """Photos the user has archived, newest first."""
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM photos "
            "WHERE status='done' AND thumb_path IS NOT NULL AND thumb_path != '' "
            "AND hidden = 0 AND archived = 1 "
            "ORDER BY capture_time DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()


def set_favorited(uid: str, favorited: bool) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE photos SET favorited=? WHERE uid=?", (1 if favorited else 0, uid))


def set_archived(uid: str, archived: bool) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE photos SET archived=? WHERE uid=?", (1 if archived else 0, uid))


def set_hidden(uid: str, hidden: bool) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE photos SET hidden=? WHERE uid=?", (1 if hidden else 0, uid))


def get_tags(uid: str) -> list[str]:
    with get_conn() as conn:
        row = conn.execute("SELECT tags FROM photos WHERE uid=?", (uid,)).fetchone()
    if not row or not row["tags"]:
        return []
    try:
        return list(json.loads(row["tags"]))
    except Exception:
        return []


def set_tags(uid: str, tags: list[str]) -> list[str]:
    """Replace the tag set for a photo. De-duped, lower-cased, blanks dropped."""
    clean: list[str] = []
    seen: set[str] = set()
    for t in tags:
        if not isinstance(t, str):
            continue
        t = t.strip().lower()
        if not t or t in seen:
            continue
        seen.add(t)
        clean.append(t)
    with get_conn() as conn:
        conn.execute(
            "UPDATE photos SET tags=? WHERE uid=?",
            (json.dumps(clean) if clean else None, uid),
        )
        # Keep the normalized join table in sync so photos_by_tag() stays a
        # sargable indexed JOIN instead of a LIKE scan (issue #85).
        conn.execute("DELETE FROM photo_tags WHERE photo_uid=?", (uid,))
        if clean:
            conn.executemany(
                "INSERT OR IGNORE INTO photo_tags (photo_uid, tag) VALUES (?, ?)",
                [(uid, t) for t in clean],
            )
    return clean


def all_tags() -> list[tuple[str, int]]:
    """Distinct user tags with counts (photos tagged with them)."""
    with get_conn() as conn:
        # CROSS JOIN pins the scan order so the planner drives from the tiny
        # photo_tags table (covering idx_photo_tags_tag scan) instead of
        # scanning every done photo through idx_photos_status (issue #85).
        rows = conn.execute(
            "SELECT pt.tag, COUNT(*) AS n "
            "FROM photo_tags pt CROSS JOIN photos p ON p.uid = pt.photo_uid "
            "WHERE p.status='done' "
            "GROUP BY pt.tag "
            "ORDER BY n DESC, pt.tag ASC"
        ).fetchall()
    return [(r["tag"], r["n"]) for r in rows]


def photos_by_tag(tag: str, limit: int = 200, offset: int = 0) -> list[sqlite3.Row]:
    """Photos that carry the given tag (case-insensitive).

    Sargable via the photo_tags join table (issue #85): the tag equality is
    resolved with an index instead of a LIKE scan over every done photo.
    """
    with get_conn() as conn:
        # CROSS JOIN pins the join order: drive from the tag equality on the
        # covering idx_photo_tags_tag index, then rowid-probe photos. Without
        # it the planner picks idx_photos_hidden/status and scans every done
        # photo probing photo_tags per row (issue #85).
        return conn.execute(
            "SELECT p.* FROM photo_tags pt "
            "CROSS JOIN photos p ON p.uid = pt.photo_uid "
            "WHERE p.status='done' AND p.thumb_path IS NOT NULL AND p.thumb_path != '' "
            "AND p.hidden = 0 AND pt.tag = ? "
            "ORDER BY p.capture_time DESC LIMIT ? OFFSET ?",
            (tag.lower(), limit, offset),
        ).fetchall()


FILTER_MAX_PEOPLE = 5


def _filter_clause(person_ids: list[int] | None = None, place: str | None = None,
                   tag: str | None = None, date_from: int | None = None,
                   date_to: int | None = None, only_favorites: bool = False,
                   user_id: int | None = None, include_archived: bool = False,
                   person_groups: list[list[int]] | None = None, kind: str | None = None) -> tuple[str, list]:
    """WHERE clause (over alias ``p``) for the combinable photo filters.

    Every person in ``person_ids`` must appear in the photo (AND), which is
    what "photos of A and B together" means. ``person_groups`` does the same
    with groups of ids: several people rows may carry the same name.
    """
    where = [
        "p.status='done'", "p.thumb_path IS NOT NULL", "p.thumb_path != ''", "p.hidden = 0",
    ]
    params: list = []
    if not include_archived:
        where.append("p.archived = 0")
    for pid in (person_ids or [])[:FILTER_MAX_PEOPLE]:
        where.append("EXISTS (SELECT 1 FROM faces f WHERE f.photo_uid = p.uid AND f.person_id = ?)")
        params.append(int(pid))
    for ids in (person_groups or [])[:FILTER_MAX_PEOPLE]:
        marks = ",".join("?" * len(ids))
        where.append(f"EXISTS (SELECT 1 FROM faces f WHERE f.photo_uid = p.uid AND f.person_id IN ({marks}))")
        params.extend(int(pid) for pid in ids)
    if place:
        where.append("p.place IS NOT NULL AND p.place COLLATE NOCASE LIKE ? ESCAPE '\\'")
        params.append(f"%{_like_escape(place)}%")
    if tag:
        where.append("EXISTS (SELECT 1 FROM photo_tags pt WHERE pt.photo_uid = p.uid AND pt.tag = ?)")
        params.append(tag.strip().lower())
    if kind:
        where.append("EXISTS (SELECT 1 FROM photo_kinds pk WHERE pk.photo_uid = p.uid AND pk.kind = ?)")
        params.append(kind)
    if date_from is not None:
        where.append("p.capture_time >= ?")
        params.append(int(date_from))
    if date_to is not None:
        where.append("p.capture_time <= ?")
        params.append(int(date_to))
    if only_favorites:
        where.append("EXISTS (SELECT 1 FROM user_favorites uf WHERE uf.photo_uid = p.uid AND uf.user_id = ?)")
        params.append(user_id if user_id is not None else -1)
    return " AND ".join(where), params


def named_people() -> list[tuple[int, str]]:
    """(id, name) of every named person who has photos, most photographed first."""
    with get_conn() as conn:
        return [(r["id"], r["name"]) for r in conn.execute(
            "SELECT id, name FROM people WHERE name IS NOT NULL AND TRIM(name) != '' AND photo_count > 0 "
            "ORDER BY photo_count DESC")]


def event_cursor() -> str | None:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM sync_state WHERE key = 'event_cursor'").fetchone()
        return row[0] if row else None


def set_event_cursor(cursor: str | None) -> None:
    with get_conn() as conn:
        conn.execute("INSERT INTO sync_state (key, value) VALUES ('event_cursor', ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (cursor,))


def set_photo_kinds(kinds: dict[str, list[str]]) -> int:
    """Store Proton's categories for these photos; writes only what changed, returns how many photos did."""
    with get_conn() as conn:
        known = {r[0] for r in conn.execute("SELECT uid FROM photos")}
        current: dict[str, set[str]] = {}
        for uid, kind in conn.execute("SELECT photo_uid, kind FROM photo_kinds"):
            current.setdefault(uid, set()).add(kind)
    changed = [(uid, set(ks)) for uid, ks in kinds.items() if uid in known and set(ks) != current.get(uid, set())]
    for start in range(0, len(changed), UPSERT_CHUNK):
        chunk = changed[start:start + UPSERT_CHUNK]
        with get_conn() as conn:
            conn.executemany("DELETE FROM photo_kinds WHERE photo_uid = ?", [(uid,) for uid, _ in chunk])
            conn.executemany("INSERT OR IGNORE INTO photo_kinds (photo_uid, kind) "
                             "SELECT uid, ? FROM photos WHERE uid = ?", [(k, uid) for uid, ks in chunk for k in ks])
    return len(changed)


def photos_missing_words(limit: int = 64, exclude: set[str] | None = None) -> list[sqlite3.Row]:
    """Done images (not videos) whose thumbnail has not been read for text yet, newest first."""
    exclude = exclude or set()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT uid, thumb_path FROM photos p WHERE status='done' "
            "AND thumb_path IS NOT NULL AND thumb_path != '' "
            "AND COALESCE(media_type, '') NOT LIKE 'video/%' "
            "AND NOT EXISTS (SELECT 1 FROM photo_words w WHERE w.photo_uid = p.uid) "
            "ORDER BY capture_time DESC LIMIT ?",
            (limit + len(exclude),),
        ).fetchall()
    return [r for r in rows if r["uid"] not in exclude][:limit]


def set_photo_words(found: list[tuple[str, str]]) -> None:
    """Store the words read in each (uid, words) photo; empty words mean there is nothing to read."""
    with get_conn() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO photo_words (photo_uid, words) SELECT uid, ? FROM photos WHERE uid = ?",
            [(f" {words} " if words else "", uid) for uid, words in found])


def photos_with_words(words: list[str]) -> set[str]:
    """Uids of the visible photos where every one of these words is written."""
    if not words:
        return set()
    clause, params = _filter_clause()
    written = " AND ".join(["w.words LIKE ? ESCAPE '\\'"] * len(words))
    with get_conn() as conn:
        return {r[0] for r in conn.execute(
            f"SELECT p.uid FROM photo_words w JOIN photos p ON p.uid = w.photo_uid "
            f"WHERE w.words != '' AND {written} AND {clause}",
            [*(f"% {_like_escape(w)} %" for w in words), *params])}


def kind_counts() -> list[tuple[str, int]]:
    """Proton categories with their number of visible photos, largest first."""
    clause, params = _filter_clause()
    with get_conn() as conn:
        return [(r[0], r[1]) for r in conn.execute(
            f"SELECT pk.kind, COUNT(*) AS n FROM photo_kinds pk JOIN photos p ON p.uid = pk.photo_uid "
            f"WHERE {clause} GROUP BY pk.kind ORDER BY n DESC", params)]


def saved_searches(user_id: int) -> list[dict]:
    with get_conn() as conn:
        return [{"id": r["id"], "name": r["name"], "query": json.loads(r["query"])} for r in conn.execute(
            "SELECT id, name, query FROM saved_searches WHERE user_id = ? ORDER BY name COLLATE NOCASE", (user_id,))]


def save_search(user_id: int, name: str, query: dict) -> int:
    """Create a saved search, or replace the user's one of the same name."""
    with get_conn() as conn:
        return conn.execute(
            "INSERT INTO saved_searches (user_id, name, query, created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id, name) DO UPDATE SET query = excluded.query RETURNING id",
            (user_id, name, json.dumps(query), int(time.time()))).fetchone()[0]


def delete_saved_search(user_id: int, search_id: int) -> bool:
    with get_conn() as conn:
        return conn.execute("DELETE FROM saved_searches WHERE id = ? AND user_id = ?",
                            (search_id, user_id)).rowcount > 0


def reject_names(person_id: int, cluster_ids: list[int]) -> int:
    """Remember that these clusters are not ``person_id``; returns how many were recorded."""
    with get_conn() as conn:
        return sum(conn.execute(
            "INSERT OR IGNORE INTO name_rejections (person_id, cluster_id) "
            "SELECT ?, id FROM people WHERE id = ?", (person_id, cid)).rowcount for cid in cluster_ids)


def name_rejections() -> set[tuple[int, int]]:
    with get_conn() as conn:
        return {(r[0], r[1]) for r in conn.execute("SELECT person_id, cluster_id FROM name_rejections")}


def filtered_photos(limit: int = 200, offset: int = 0, oldest_first: bool = False,
                    **filters) -> list[sqlite3.Row]:
    """Photos matching every given filter (see `_filter_clause`), newest first by default."""
    clause, params = _filter_clause(**filters)
    order = "ASC" if oldest_first else "DESC"
    with get_conn() as conn:
        return conn.execute(
            f"SELECT p.* FROM photos p WHERE {clause} ORDER BY p.capture_time {order} LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()


def photos_in_places(places: list[str], limit: int = 200, offset: int = 0, oldest_first: bool = False,
                     **filters) -> list[sqlite3.Row]:
    """Photos whose place is exactly one of ``places`` and that match the filters, by date."""
    if not places:
        return []
    clause, params = _filter_clause(**filters)
    marks = ",".join("?" * len(places))
    order = "ASC" if oldest_first else "DESC"
    with get_conn() as conn:
        return conn.execute(
            f"SELECT p.* FROM photos p WHERE {clause} AND p.place IN ({marks}) "
            f"ORDER BY p.capture_time {order} LIMIT ? OFFSET ?",
            [*params, *places, limit, offset],
        ).fetchall()


def photo_uids_in_places(places: list[str], **filters) -> set[str]:
    """Uids of the photos taken at one of ``places`` that match the filters."""
    if not places:
        return set()
    clause, params = _filter_clause(**filters)
    marks = ",".join("?" * len(places))
    with get_conn() as conn:
        return {r[0] for r in conn.execute(
            f"SELECT p.uid FROM photos p WHERE {clause} AND p.place IN ({marks})", [*params, *places])}


def filtered_photo_uids(**filters) -> set[str]:
    """Uids matching the filters, to restrict a similarity search to them."""
    clause, params = _filter_clause(**filters)
    with get_conn() as conn:
        return {r[0] for r in conn.execute(f"SELECT p.uid FROM photos p WHERE {clause}", params)}


def duplicate_groups(limit: int = 500) -> list[list[sqlite3.Row]]:
    """Photos whose Proton content-hash (sha1) appears more than once.

    Returns a list of groups (each is a list of sqlite3.Row). Groups are
    ordered by total photo count DESC so the worst offenders appear first.
    Members keep the ``hidden ASC, capture_time DESC`` sort so a dismissed
    copy stays visible (styled) at the end of its group.

    Single self-join (issue #90): the derived `g` table picks the top-`limit`
    duplicate sha1s with a ROW_NUMBER window preserving the count-DESC group
    order, so one round-trip returns every member of every group.
    """
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT p.* FROM photos p "
            "JOIN ("
            "  SELECT sha1, ROW_NUMBER() OVER (ORDER BY COUNT(*) DESC, sha1) AS grp "
            "  FROM photos "
            "  WHERE status='done' AND sha1 IS NOT NULL AND sha1 != '' "
            "  GROUP BY sha1 HAVING COUNT(*) > 1 "
            "  ORDER BY COUNT(*) DESC, sha1 "
            "  LIMIT ?"
            ") g ON g.sha1 = p.sha1 "
            "WHERE p.status='done' "
            "ORDER BY g.grp, p.hidden ASC, p.capture_time DESC, p.uid ASC",
            (limit,),
        ).fetchall()
    out: list[list[sqlite3.Row]] = []
    for r in rows:
        if out and out[-1][0]["sha1"] == r["sha1"]:
            out[-1].append(r)
        else:
            out.append([r])
    return out


def person_map_markers(person_id: int, limit: int = 500) -> list[sqlite3.Row]:
    """Aggregate GPS-tagged photos for one person into clustered map markers.

    Same shape as ``map_markers`` but restricted to photos carrying faces of
    this person. Drives the per-person "where I've seen them" map.
    """
    with get_conn() as conn:
        return conn.execute(
            "SELECT photos.place, COUNT(*) AS photo_count, "
            "AVG(photos.gps_lat) AS lat, AVG(photos.gps_lng) AS lng, "
            "(SELECT uid FROM photos p2 "
            "  WHERE p2.place = photos.place AND p2.status='done' "
            "  AND p2.thumb_path IS NOT NULL AND p2.thumb_path != '' "
            "  AND EXISTS (SELECT 1 FROM faces f "
            "    WHERE f.photo_uid = p2.uid AND f.person_id = ?) "
            "  ORDER BY p2.capture_time DESC LIMIT 1) AS cover_uid "
            "FROM photos "
            "WHERE photos.status='done' AND photos.hidden = 0 "
            "AND photos.gps_lat IS NOT NULL AND photos.gps_lng IS NOT NULL "
            "AND photos.place IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM faces f "
            "  WHERE f.photo_uid = photos.uid AND f.person_id = ?) "
            "GROUP BY photos.place ORDER BY photo_count DESC LIMIT ?",
            (person_id, person_id, limit),
        ).fetchall()


def memories_for_today(month: int, day: int, limit: int = 200) -> list[sqlite3.Row]:
    """Photos whose capture_time falls on (month, day) in any previous year.

    "On this day" / "memories" feature — pairs with the current calendar
    date so the UI can surface "X years ago today" thumbnails. Only photos
    at least ~10 months old qualify, so today's own photos (and a same-day
    burst) never show up as a memory — the docstring promised this before
    the query did.
    """
    with get_conn() as conn:
        return conn.execute(
            "SELECT *, CAST((julianday('now') - julianday(capture_time, 'unixepoch')) AS INTEGER) AS age_days "
            "FROM photos INDEXED BY idx_photos_month_day "
            "WHERE status='done' AND thumb_path IS NOT NULL AND thumb_path != '' "
            "AND hidden = 0 "
            "AND strftime('%m-%d', capture_time, 'unixepoch') = ? "
            "AND capture_time IS NOT NULL "
            "AND capture_time < CAST(strftime('%s', 'now', '-300 days') AS INTEGER) "
            "ORDER BY capture_time DESC LIMIT ?",
            (f"{int(month):02d}-{int(day):02d}", limit),
        ).fetchall()


def photo_anchors(limit: int = 500) -> list[sqlite3.Row]:
    """Group done-with-thumb photos by year-month for the date rail.

    Returns rows (ym, first_ts, n) where ym is 'YYYY-MM', first_ts is the
    largest capture_time in that month (the newest photo of the month) and n
    the number of photos in it (the scrubber sizes each month by it).
    """
    with get_conn() as conn:
        return conn.execute(
            "SELECT substr(date(capture_time, 'unixepoch'), 1, 7) AS ym, "
            "       MAX(capture_time) AS first_ts, COUNT(*) AS n "
            "FROM photos INDEXED BY idx_photos_ym "
            "WHERE status='done' AND thumb_path IS NOT NULL AND thumb_path != '' "
            "  AND capture_time IS NOT NULL "
            "GROUP BY ym ORDER BY ym DESC LIMIT ?",
            (limit,),
        ).fetchall()


# --- albums ---------------------------------------------------------------

_ALBUM_RESCAN_STATE_KEY = "last_full_album_rescan"


def _mark_albums_dirty(conn: sqlite3.Connection, album_uids: set[str]) -> None:
    """Flag albums as needing a recount at the next albums sync (issue #95).

    Runs inside an existing transaction (no new connection). Idempotent — an
    album that is already dirty is left alone.
    """
    if not album_uids:
        return
    uids = list(album_uids)
    for start in range(0, len(uids), _SQL_CHUNK):
        chunk = uids[start : start + _SQL_CHUNK]
        placeholders = ",".join("?" * len(chunk))
        conn.execute(f"UPDATE albums SET dirty=1 WHERE dirty=0 AND uid IN ({placeholders})", chunk)


def _mark_dirty_for_photos(conn: sqlite3.Connection, photo_uids: list[str]) -> None:
    """Flag every album referenced by the given photos as needing a recount.

    Used when photos leave the counted set (deletion paths), where the albums
    column stays authoritative but the aggregates must be recomputed.
    """
    if not photo_uids:
        return
    album_uids: set[str] = set()
    for start in range(0, len(photo_uids), _SQL_CHUNK):
        chunk = photo_uids[start : start + _SQL_CHUNK]
        qmarks = ",".join("?" * len(chunk))
        for row in conn.execute(
            f"SELECT albums FROM photos WHERE uid IN ({qmarks})", chunk
        ):
            if not row["albums"]:
                continue
            try:
                album_uids.update(json.loads(row["albums"]))
            except ValueError:
                continue
    _mark_albums_dirty(conn, album_uids)


def _get_album_sync_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute(
        "SELECT value FROM albums_sync_state WHERE key=?", (key,)
    ).fetchone()
    return row["value"] if row else None


def _set_album_sync_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO albums_sync_state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def _recalc_album(conn: sqlite3.Connection, album_uid: str) -> None:
    """Recompute one album's count/cover/span and its join-table membership.

    Scans only the rows of `photo_albums` for this album (indexed), so a single
    album recount is a handful of rows — the payload of the incremental sync.
    """
    rows = conn.execute(
        """SELECT p.uid AS photo_uid, p.capture_time
           FROM photo_albums pa
           JOIN photos p ON p.uid = pa.photo_uid
           WHERE pa.album_uid = ?
             AND p.status='done' AND p.thumb_path IS NOT NULL AND p.thumb_path != ''""",
        (album_uid,),
    ).fetchall()
    # Rebuild this album's join-table rows from exactly what we counted, so
    # deletions and status changes in the hooks fall out naturally.
    conn.execute("DELETE FROM photo_albums WHERE album_uid=?", (album_uid,))
    if not rows:
        # All photos left the counted set; reset the aggregates to empty so the
        # album disappears from all_albums() instead of keeping a stale count.
        conn.execute(
            "UPDATE albums SET photo_count=0, cover_uid=NULL, start_ts=NULL, end_ts=NULL, dirty=0 "
            "WHERE uid=?",
            (album_uid,),
        )
        return
    n = 0
    cover_ts = 0
    cover_uid: str | None = None
    lo: int | None = None
    hi: int | None = None
    photo_uids: list[str] = []
    for r in rows:
        photo_uids.append(r["photo_uid"])
        n += 1
        ts = r["capture_time"] or 0
        if ts >= cover_ts:
            cover_ts = ts
            cover_uid = r["photo_uid"]
        if ts:
            lo = ts if lo is None or ts < lo else lo
            hi = ts if hi is None or ts > hi else hi
    conn.executemany(
        "INSERT OR IGNORE INTO photo_albums (photo_uid, album_uid) VALUES (?, ?)",
        [(uid, album_uid) for uid in photo_uids],
    )
    conn.execute(
        """UPDATE albums SET photo_count=?, cover_uid=?, start_ts=?, end_ts=?, dirty=0
           WHERE uid=?""",
        (n, cover_uid, lo, hi, album_uid),
    )


def _rescan_albums(conn: sqlite3.Connection) -> None:
    """Full recompute: recount every album referenced by a done-with-thumb photo.

    This is the pre-#95 behaviour (a complete rescan of the photos table),
    kept as a periodic repair pass so edits that bypass the dirty-flag hooks
    (raw SQL, pre-upgrade rows) get reconciled eventually. It clears the dirty
    flags for every album it touches because they are being recomputed here.
    """
    rows = conn.execute(
        """SELECT p.uid, p.capture_time, p.albums FROM photos p
           WHERE p.status='done' AND p.thumb_path IS NOT NULL AND p.thumb_path != ''
             AND p.albums IS NOT NULL AND p.albums != ''"""
    ).fetchall()
    counts: dict[str, int] = {}
    covers: dict[str, tuple[int, str]] = {}
    spans: dict[str, tuple[int | None, int | None]] = {}
    membership: dict[str, list[str]] = {}
    for r in rows:
        try:
            uids = json.loads(r["albums"])
        except Exception:
            continue
        for u in uids:
            if u not in membership:
                membership[u] = []
            membership[u].append(r["uid"])
            counts[u] = counts.get(u, 0) + 1
            # Track newest capture_time per album to pick the cover, and the
            # min/max span to order albums chronologically.
            cur = covers.get(u)
            ts = r["capture_time"] or 0
            if cur is None or ts >= cur[0]:
                covers[u] = (ts, r["uid"])
            lo, hi = spans.get(u, (None, None))
            if ts:
                spans[u] = (
                    ts if lo is None or ts < lo else lo,
                    ts if hi is None or ts > hi else hi,
                )
    for u, n in counts.items():
        conn.execute("DELETE FROM photo_albums WHERE album_uid=?", (u,))
        conn.executemany(
            "INSERT OR IGNORE INTO photo_albums (photo_uid, album_uid) VALUES (?, ?)",
            [(uid, u) for uid in membership[u]],
        )
        lo, hi = spans.get(u, (None, None))
        conn.execute(
            """UPDATE albums SET photo_count=?, cover_uid=?, start_ts=?, end_ts=?, dirty=0
               WHERE uid=?""",
            (n, covers.get(u, (None, None))[1], lo, hi, u),
        )


def sync_albums(albums: list[dict]) -> int:
    """Upsert album names from the bridge, then reconcile local counts/covers.

    `albums` is [{uid, name}]. Covers and photo counts are derived from the
    local index (newest done-with-thumb photo per album), so no extra Proton
    downloads are needed.

    Incremental (issue #95): photo write paths flag the albums they touch on
    the `albums.dirty` column, so a typical cycle only recounts the albums that
    actually changed instead of rescanning every done photo (~79k rows today).
    A periodic full rescan (albums_full_rescan_sec, default 6 h) reconciles any
    drift from edits that bypassed the hooks.
    """
    now = int(time.time())
    with get_conn() as conn:
        conn.executemany(
            """INSERT INTO albums (uid, name, cover_uid, photo_count, synced_at)
               VALUES (?, ?, NULL, NULL, ?)
               ON CONFLICT(uid) DO UPDATE SET name=excluded.name, synced_at=excluded.synced_at""",
            [(a["uid"], a.get("name"), now) for a in albums],
        )

        last_rescan = _get_album_sync_state(conn, _ALBUM_RESCAN_STATE_KEY)
        full_due = (
            last_rescan is None
            or now - int(last_rescan) >= settings.albums_full_rescan_sec
        )
        if full_due:
            _rescan_albums(conn)
            _set_album_sync_state(conn, _ALBUM_RESCAN_STATE_KEY, str(now))
            return len(albums)

        # Incremental: recount only the albums the write hooks flagged.
        dirty = {
            r[0] for r in conn.execute("SELECT uid FROM albums WHERE dirty=1")
        }
        for uid in dirty:
            _recalc_album(conn, uid)
    return len(albums)


def album_names(uids: list[str]) -> dict[str, str]:
    """Resolve album uids to their synced names from the local albums table.

    Unknown uids (albums the 10-minute sync hasn't seen yet) are omitted;
    callers decide how to render them.
    """
    if not uids:
        return {}
    marks = ",".join("?" * len(uids))
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT uid, name FROM albums WHERE uid IN ({marks})",
            tuple(uids),
        ).fetchall()
    return {r["uid"]: r["name"] or r["uid"] for r in rows}


def all_albums(q: str | None = None) -> list[sqlite3.Row]:
    """Albums ordered chronologically by their earliest photo, newest first.

    With `q`, restricts to albums whose name contains the query
    (case-insensitive substring).
    """
    sql = "SELECT * FROM albums WHERE photo_count IS NOT NULL "
    params: list = []
    if q:
        sql += "AND name COLLATE NOCASE LIKE ? ESCAPE '\\' "
        params.append(f"%{_like_escape(q)}%")
    sql += "ORDER BY (start_ts IS NULL), start_ts DESC, name ASC"
    with get_conn() as conn:
        return conn.execute(sql, params).fetchall()


def album_photos(album_uid: str, limit: int = 200, offset: int = 0) -> list[sqlite3.Row]:
    """Done-with-thumb photos in an album, newest first."""
    with get_conn() as conn:
        return conn.execute(
            "SELECT p.* FROM photo_albums pa "
            "CROSS JOIN photos p ON p.uid = pa.photo_uid "
            "WHERE p.status='done' AND p.thumb_path IS NOT NULL AND p.thumb_path != '' "
            "AND pa.album_uid = ? "
            "ORDER BY p.capture_time DESC LIMIT ? OFFSET ?",
            (album_uid, limit, offset),
        ).fetchall()


# --- users & auth tokens ---------------------------------------------------

def create_user(username: str, password_hash: str, role: str = "read",
                display_name: str | None = None) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO users (username, display_name, password_hash, role, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (username, display_name or username, password_hash, role, int(time.time())),
        )
        return cur.lastrowid


def get_user_by_id(user_id: int) -> sqlite3.Row | None:
    with get_conn() as conn:
        return conn.execute(
            "SELECT id, username, display_name, role, created_at, last_login_at, disabled, "
            "totp_enabled, totp_secret_enc FROM users WHERE id=?",
            (user_id,),
        ).fetchone()


def get_user_by_username(username: str) -> sqlite3.Row | None:
    """Returns the full user row including password_hash (server-side only)."""
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE username=? COLLATE NOCASE", (username,)
        ).fetchone()


def list_users() -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            "SELECT id, username, display_name, role, created_at, last_login_at, disabled, "
            "totp_enabled FROM users ORDER BY username COLLATE NOCASE"
        ).fetchall()


def update_user(user_id: int, *, display_name: str | None = None,
                role: str | None = None, disabled: bool | None = None,
                password_hash: str | None = None) -> bool:
    """Patch one or more user fields. Returns True if a row was updated."""
    sets: list[str] = []
    params: list = []
    if display_name is not None:
        sets.append("display_name=?")
        params.append(display_name)
    if role is not None:
        if role not in ("read", "write", "admin"):
            raise ValueError(f"invalid role: {role}")
        sets.append("role=?")
        params.append(role)
    if disabled is not None:
        sets.append("disabled=?")
        params.append(1 if disabled else 0)
    if password_hash is not None:
        sets.append("password_hash=?")
        params.append(password_hash)
    if not sets:
        return False
    params.append(user_id)
    with get_conn() as conn:
        cur = conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE id=?", params)
        changed = cur.rowcount > 0
    if changed and (disabled or password_hash is not None):
        bump_sign_epoch()
    return changed


def delete_user(user_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM users WHERE id=?", (user_id,))
        deleted = cur.rowcount > 0
    if deleted:
        bump_sign_epoch()
    return deleted


def touch_last_login(user_id: int) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE users SET last_login_at=? WHERE id=?",
                     (int(time.time()), user_id))


def _hash_token(token: str) -> str:
    """Return the SHA-256 hex digest of *token*.

    Tokens are stored as hashes so that a DB/backup disclosure does not yield
    live bearer tokens (issue #34). SHA-256 is appropriate here because tokens
    are 256-bit random strings — no slow KDF needed, and lookup stays O(1).
    """
    return hashlib.sha256(token.encode()).hexdigest()


def new_token_family() -> str:
    import secrets
    return secrets.token_hex(8)


def mark_token_rotated(token: str, family: str) -> bool:
    """Atomically retire a refresh token; True only for the caller that did it.

    The ``rotated_at IS NULL`` guard makes this the single claim on the
    token: of two concurrent refreshes with the same token exactly one gets
    True and may mint a new pair. The row is kept (see the schema comment),
    and a token issued before families existed is stamped with *family* so
    a later replay of it can revoke what was minted from it.
    """
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE auth_tokens SET rotated_at=?, family=COALESCE(family, ?) "
            "WHERE token=? AND rotated_at IS NULL",
            (int(time.time()), family, _hash_token(token)),
        )
        return cur.rowcount == 1


def revoke_token_family(family: str | None, token: str | None = None) -> int:
    """Delete every token of a login family (or just *token* for pre-family rows)."""
    with get_conn() as conn:
        if family:
            return conn.execute("DELETE FROM auth_tokens WHERE family=?", (family,)).rowcount
        if token:
            return conn.execute("DELETE FROM auth_tokens WHERE token=?", (_hash_token(token),)).rowcount
    return 0


def issue_token(user_id: int, kind: str, expires_in: int, *,
                user_agent: str | None = None, ip: str | None = None,
                family: str | None = None) -> str:
    """Mint a new opaque bearer token (32 random bytes hex-encoded).

    The raw token is returned to the caller (and ultimately to the HTTP
    response). Only its SHA-256 hash is stored in the database.
    """
    import secrets
    token = secrets.token_hex(32)
    now = int(time.time())
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO auth_tokens (token, user_id, kind, expires_at, created_at, user_agent, ip, family) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (_hash_token(token), user_id, kind, now + expires_in, now, user_agent, ip, family),
        )
    return token


def lookup_token(token: str) -> sqlite3.Row | None:
    """Return the (token, user_id, kind, expires_at) row if active, else None.

    Joined with users so the caller can see role/disabled without a second query.
    The input *token* is hashed before the SELECT — the DB only stores digests.
    """
    with get_conn() as conn:
        return conn.execute(
            """SELECT t.token, t.user_id, t.kind, t.expires_at, t.family, t.rotated_at,
                      u.username, u.display_name, u.role, u.disabled
               FROM auth_tokens t JOIN users u ON u.id = t.user_id
               WHERE t.token = ?""",
            (_hash_token(token),),
        ).fetchone()


def revoke_token(token: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM auth_tokens WHERE token=?", (_hash_token(token),))
        return cur.rowcount > 0


def revoke_all_tokens(user_id: int) -> int:
    """Sign the user out of every device. Returns number of tokens deleted."""
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM auth_tokens WHERE user_id=?", (user_id,))
        n = cur.rowcount
    bump_sign_epoch()
    return n


def revoke_all_tokens_except(user_id: int, keep_token: str) -> int:
    """Sign the user out of every device except the one using *keep_token*.

    Used by self-service password change: the current session stays alive
    while every other session is revoked. Returns number of tokens deleted.
    """
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM auth_tokens WHERE user_id=? AND token<>?",
            (user_id, _hash_token(keep_token)),
        )
        return cur.rowcount


def compact_database() -> dict:
    """VACUUM the index and return before/after sizes.

    Reclaims free pages (21% of the file in production) that VACUUM INTO
    backups already skip. Needs the writer lock for the duration — call it
    from the admin UI when the indexer is idle; a busy database surfaces as
    an OperationalError the route turns into a 409.
    """
    before = settings.db_path.stat().st_size if settings.db_path.exists() else 0
    conn = sqlite3.connect(str(settings.db_path), timeout=5, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    after = settings.db_path.stat().st_size if settings.db_path.exists() else 0
    return {"before_bytes": before, "after_bytes": after, "reclaimed_bytes": max(0, before - after)}


def purge_expired_tokens() -> int:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM auth_tokens WHERE expires_at < ?", (int(time.time()),))
        return cur.rowcount


# --- TOTP 2FA --------------------------------------------------------------

def set_totp_secret(user_id: int, secret_enc: str | None) -> None:
    """Store (or clear) the encrypted TOTP secret for a user.

    ``secret_enc`` is the AES-GCM ciphertext produced by
    ``auth.encrypt_totp_secret``. Setting it does NOT enable 2FA — callers
    must also call ``set_totp_enabled`` once the user confirms a valid code.
    """
    with get_conn() as conn:
        if secret_enc is None:
            conn.execute("UPDATE users SET totp_secret_enc=NULL, totp_last_counter=NULL WHERE id=?", (user_id,))
        else:
            conn.execute("UPDATE users SET totp_secret_enc=? WHERE id=?", (secret_enc, user_id))


def get_totp_secret(user_id: int) -> str | None:
    """Return the encrypted TOTP secret for a user, or None if not enrolled."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT totp_secret_enc FROM users WHERE id=?", (user_id,)
        ).fetchone()
    return row["totp_secret_enc"] if row else None


def set_totp_enabled(user_id: int, enabled: bool) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET totp_enabled=? WHERE id=?", (1 if enabled else 0, user_id)
        )


def get_totp_last_counter(user_id: int) -> int | None:
    """Counter of the last TOTP code this user redeemed (None = never)."""
    with get_conn() as conn:
        row = conn.execute("SELECT totp_last_counter FROM users WHERE id=?", (user_id,)).fetchone()
    return row["totp_last_counter"] if row else None


def set_totp_last_counter(user_id: int, counter: int | None) -> None:
    """Record the counter of an accepted TOTP code so it cannot be replayed."""
    with get_conn() as conn:
        conn.execute("UPDATE users SET totp_last_counter=? WHERE id=?", (counter, user_id))


def totp_enabled(user_id: int) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT totp_enabled FROM users WHERE id=?", (user_id,)
        ).fetchone()
    return bool(row and row["totp_enabled"])


def create_pending_2fa(user_id: int, expires_in: int) -> str:
    """Mint a short-lived, single-use token for the second login step.

    The raw token is returned to the caller; only its SHA-256 hash is stored
    (same scheme as auth_tokens, issue #34). A user may hold at most one
    pending token — a new login invalidates any previous one.
    """
    import secrets
    token = secrets.token_hex(32)
    now = int(time.time())
    with get_conn() as conn:
        conn.execute("DELETE FROM pending_2fa WHERE user_id=?", (user_id,))
        conn.execute(
            "INSERT INTO pending_2fa (token, user_id, expires_at, created_at) "
            "VALUES (?, ?, ?, ?)",
            (_hash_token(token), user_id, now + expires_in, now),
        )
    return token


def consume_pending_2fa(token: str) -> sqlite3.Row | None:
    """Atomically redeem a pending 2FA token.

    Returns the (user_id, expires_at) row and deletes the token in the same
    transaction, so a token can never be redeemed twice. The caller is
    responsible for checking ``expires_at``.
    """
    with get_conn() as conn:
        row = conn.execute(
            "SELECT user_id, expires_at FROM pending_2fa WHERE token=?",
            (_hash_token(token),),
        ).fetchone()
        if row is None:
            return None
        conn.execute("DELETE FROM pending_2fa WHERE token=?", (_hash_token(token),))
        return row


def revoke_pending_2fa_for_user(user_id: int) -> int:
    """Drop any outstanding pending token (e.g. on disable or logout)."""
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM pending_2fa WHERE user_id=?", (user_id,))
        return cur.rowcount


def backfill_legacy_favorites(admin_user_id: int) -> int:
    """One-time: copy photos.favorited=1 rows into user_favorites for the admin.

    Called when the first admin is created, only if photos.favorited=1 rows
    exist. After the copy, photos.favorited is cleared (kept as the historical
    "anyone starred this" flag; the per-user view is authoritative). Idempotent
    on the user_favorites side (INSERT OR IGNORE).
    """
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE favorited=1"
        ).fetchone()[0]
        if cur == 0:
            return 0
        conn.execute(
            """INSERT OR IGNORE INTO user_favorites (user_id, photo_uid, created_at)
               SELECT ?, uid, COALESCE(processed_at, ?) FROM photos WHERE favorited=1""",
            (admin_user_id, int(time.time())),
        )
        conn.execute("UPDATE photos SET favorited=0")
        return cur


# --- per-user favorites ----------------------------------------------------

def favorite_photo(user_id: int, photo_uid: str) -> bool:
    """Add to favorites. Returns True if it was already favorited."""
    with get_conn() as conn:
        try:
            conn.execute(
                "INSERT INTO user_favorites (user_id, photo_uid, created_at) VALUES (?, ?, ?)",
                (user_id, photo_uid, int(time.time())),
            )
            return False
        except sqlite3.IntegrityError:
            return True


def unfavorite_photo(user_id: int, photo_uid: str) -> bool:
    """Remove from favorites. Returns True if a row was deleted."""
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM user_favorites WHERE user_id=? AND photo_uid=?",
            (user_id, photo_uid),
        )
        return cur.rowcount > 0


def is_favorite(user_id: int, photo_uid: str) -> bool:
    with get_conn() as conn:
        return conn.execute(
            "SELECT 1 FROM user_favorites WHERE user_id=? AND photo_uid=?",
            (user_id, photo_uid),
        ).fetchone() is not None


def favorite_uids(user_id: int, uids: list[str]) -> set[str]:
    """Return the subset of `uids` that the user has favorited (batch query)."""
    if not uids:
        return set()
    out: set[str] = set()
    with get_conn() as conn:
        for start in range(0, len(uids), _SQL_CHUNK):
            chunk = uids[start : start + _SQL_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT photo_uid FROM user_favorites "
                f"WHERE user_id=? AND photo_uid IN ({placeholders})",
                [user_id, *chunk],
            ):
                out.add(r["photo_uid"])
    return out


# --- login rate limiter -------------------------------------------------------

def login_limit_get(kind: str, key: str) -> sqlite3.Row | None:
    with get_conn() as conn:
        return conn.execute(
            "SELECT failures, lockout_count, locked_until, first_at FROM login_limits WHERE kind=? AND key=?",
            (kind, key),
        ).fetchone()


def login_limit_put(kind: str, key: str, failures: int, lockout_count: int,
                    locked_until: float, first_at: float) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO login_limits (kind, key, failures, lockout_count, locked_until, first_at) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(kind, key) DO UPDATE SET failures=excluded.failures, "
            "lockout_count=excluded.lockout_count, locked_until=excluded.locked_until, first_at=excluded.first_at",
            (kind, key, failures, lockout_count, locked_until, first_at),
        )


def login_limit_delete(kind: str, key: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM login_limits WHERE kind=? AND key=?", (kind, key))


def login_limit_prune(now: float, window_sec: float) -> int:
    """Drop entries that are neither locked nor inside their failure window."""
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM login_limits WHERE locked_until <= ? AND first_at + ? <= ?",
            (now, window_sec, now),
        )
        return cur.rowcount
