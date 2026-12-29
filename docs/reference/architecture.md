# Architecture

Proton Faces is intentionally small: a Proton bridge, an indexer, and a FastAPI app, all glued together with a shared SQLite index. This page is the deep dive.

## The 30-second version

```mermaid
flowchart LR
  subgraph PROTON[Proton Drive]
    direction TB
    PD[Encrypted photo library]
  end
  subgraph HOST[Your machine]
    direction TB
    subgraph NET[Compose internal network]
      BRIDGE[proton-bridge<br/>Bun + Proton SDK<br/>read-only]
      INDEXER[indexer<br/>Python threads]
      APP[app<br/>FastAPI + vanilla JS]
    end
    DB[(SQLite index<br/>DATA_DIR/index.sqlite3)]
    THUMBS[(Thumbnails<br/>DATA_DIR/thumbs/)]
  end
  subgraph BROWSER[Your browser]
    UI[Web UI on :8080]
  end

  PD <-->|HTTPS<br/>encrypted| BRIDGE
  BRIDGE -->|NDJSON timeline<br/>+ Type1 thumbnails| INDEXER
  INDEXER <-->|read/write| DB
  INDEXER -->|writes WebP thumbs| THUMBS
  APP <-->|read| DB
  APP -->|reads| THUMBS
  INDEXER -.->|status :8091| APP
  APP -->|HTTPS + JSON| UI
```

Three observations:

1. **The bridge is the only thing that talks to Proton.** It authenticates with your session, decrypts the timeline, fetches thumbnails — and that's it. It never uploads, edits, or deletes a single byte. **The Proton session file is mounted only into the bridge** (issue #32); the indexer and the internet-facing `app` container have no path to it.
2. **The indexer and app share one SQLite DB.** Per-row atomic claims (`UPDATE ... WHERE status='new'`) plus WAL mode + 30s busy_timeout mean the two processes interleave cleanly without any extra coordination.
3. **The web UI is a vanilla-JS single-page app** served as a static file. The backend is just a REST API over a SQLite file.

## Why three containers?

Originally proton-faces was a single FastAPI process that ran the recognition pipeline in background threads. That worked, but face detection could preempt the API event loop — every `/api/photos` request during a recognition burst would stall.

The split (issue #4) puts recognition on dedicated CPU cores:

| Container | Role | Owns |
|---|---|---|
| `proton-bridge` | The only component that talks to Proton; holds the session file (issue #32) | The SDK cache files (`DATA_DIR/cache-*.sqlite`) and transient files in `DATA_DIR/work/` (fetched thumbnails, video temp files) |
| `indexer` | Recognition pipeline + clustering + GPS | The authoritative writers of `photos`, `faces`, `clips`, `people` |
| `app` | FastAPI search API + static web UI | Never writes the recognition results the indexer produces (`faces` embeddings, `clips`). It does write what users and admins change: favorites, tags, archived/hidden flags, person names, merges, splits and face assignments, saved searches, users, tokens and login limits, plus backups, `VACUUM` and the full-res image cache |

The `app` container's status footer proxies the indexer's `/status` endpoint over the compose network (port 8091, internal-only — no host port mapping).

The single-process layout is still available: set `RUN_INDEXER=1` on the `app` container and the indexer threads start in-process. Useful for debugging or low-resource boxes.

## Cross-process safety

The SQLite index lives at `DATA_DIR/index.sqlite3` (default `/data/index.sqlite3` inside both containers, mounted from the `data` named volume on the host).

Writes are guarded by atomic claims:

```sql
UPDATE photos SET status='downloading' WHERE uid=? AND status='new'
UPDATE photos SET status='processing' WHERE uid=? AND status='downloading'
```

Each statement is wrapped in a `BEGIN IMMEDIATE` transaction (`_lock = threading.Lock()` in the store layer). WAL mode + a 30s busy_timeout means the app can read while the indexer writes without ever blocking.

The two containers don't share an event loop, a Python interpreter, or any in-memory state. They coordinate purely through the DB.

## Pipeline in detail

```mermaid
sequenceDiagram
    participant S as sync
    participant D as downloader
    participant W as worker
    participant C as cluster
    participant G as gps

    loop every SYNC_INTERVAL (10 min in compose)
        S->>S: check the newest timeline entries for new photos
        S->>S: every FULL_SCAN_INTERVAL (6 h), bridge.timeline_ids() vs local DB
        S->>S: INSERT new photos, stage deletions (grace period)
        S->>W: pending queue
    end

    loop continuous
        D->>D: claim 'new' photos (atomic)
        D->>D: bridge.thumbnails(claimed)
        D->>W: put uid in queue
    end

    loop continuous (3 workers)
        W->>W: claim 'downloading' (atomic)
        W->>W: open WebP, run InsightFace + CLIP
        W->>W: INSERT face + clip rows
        W->>W: mark 'done', move thumb
    end

    loop every CLUSTER_INTERVAL (30 min)
        C->>C: HDBSCAN over new face embeddings
        C->>C: INSERT/UPDATE people + face.person_id
    end

    loop every GPS_INTERVAL (6 h)
        G->>G: spawn subprocess (reverse_geocoder fork fix)
        G->>G: enrich_places() for GPS-without-place
    end
```

### Sync

`sync_once()` is cheap: it fetches only `{uid, captureTime}` from the bridge (no per-photo metadata decryption), diffs against the local DB, marks gone photos as `deleted`, and queues metadata fetches only for uids it hasn't seen before. The same listing carries Proton's photo categories, stored in `photo_kinds`.

Between full scans, each `SYNC_INTERVAL` tick asks the bridge's `/events` for what changed since a cursor kept in `sync_state`. New and edited photos are upserted at once; removed ones are only staged as `pending_removal`, and the full scan confirms them after the grace period. The first cursor is taken just before a full scan. When Proton says the cursor is too old, the next pass is a full scan; when events are unavailable, the indexer falls back to checking the newest photos (`SYNC_TIP_SIZE`).

### Downloader

The Proton API batches at most 30 thumbnail IDs per request. The downloader claims `thumbnails_batch` photos at a time, asks the bridge to fetch them, and pushes the resulting uids into the in-memory `_pending` queue.

Photos whose server-side preview is missing (`no image preview`) are routed to the fullres loop — this is the HEIC / video path.

### Worker

Each worker thread claims one uid from `_pending`, runs face detection + CLIP on the cached thumbnail, writes results to the `faces` + `clips` tables, moves the thumbnail from `work/` to the final cache, and marks the photo `done`.

The full thumbnail bytes are discarded after processing — only the 512px WebP stays on disk.

### Fullres loop

For HEIC / videos that Proton doesn't preview:

- **HEIC / HEIF:** download full-res once, decode with `pillow-heif`, downscale to 512px WebP, run face detection + CLIP, discard full-res.
- **Video:** download once, extract a poster frame at ~10% of the duration via ffmpeg, re-encode as WebP, probe the duration via ffprobe, mark `done` immediately (skip CLIP/faces).

### Cluster

Every `CLUSTER_INTERVAL` seconds, HDBSCAN runs over all face embeddings whose `person_id IS NULL`. Clusters with at least `MIN_CLUSTER_SIZE` faces become `people` rows; smaller groups stay as singletons for the Unassigned queue.

### GPS

Every `GPS_INTERVAL` seconds, a child process is spawned (`python main.py --backfill-gps-exif`). The subprocess:

1. Sweeps photos with no GPS yet (bounded batch, `--gps-limit 50`, HEIC first).
2. Re-downloads each original via the bridge and reads the EXIF GPS block.
3. Reverse-geocodes every photo that has GPS but no place yet.

New uploads get their GPS extracted inline in the fullres loop, so the backfill only drains the pre-EXIF backlog. It runs in a subprocess because `reverse_geocoder` forks a multiprocessing pool on first use, which deadlocks when called from a thread inside the long-lived app process.

`reverse_geocoder` itself has been unreleased since 2016. It's kept as-is rather than replaced or vendored — it has a single, defensively-wrapped call site (`geocode.py`), runs off the request path on a 6h timer, and its results are cached permanently in `photos.place`. See issue #198.

## Data model

```mermaid
erDiagram
    photos ||--o{ faces : has
    photos ||--o| clips : has
    faces }o--|| people : assigned_to
    photos }o--o{ albums : in
    users ||--o{ auth_tokens : has
    users ||--o{ user_favorites : stars
```

| Table | Purpose |
|---|---|
| `photos` | The local view of the timeline. Fields: uid, name, media_type, capture_time, sha1, albums (JSON), size_bytes, duration_sec, favorited (legacy), archived, hidden, tags (JSON), status, thumb_path, gps_lat, gps_lng, place, processed_at, error |
| `people` | A cluster of faces. Fields: id, name, cover_uid, cover_face_id, created |
| `faces` | One row per detected face. Fields: id, photo_uid, person_id, confidence, bbox (JSON), embedding (BLOB 512×float32) |
| `clips` | One row per photo. Fields: photo_uid (PK), embedding (BLOB 512×float32) |
| `albums` | Proton album cache. Fields: uid, name, cover_uid, photo_count, start_ts, end_ts, synced_at |
| `users` | Local family accounts. Fields: id, username, display_name, password_hash (bcrypt), role (read/write/admin), created_at, last_login_at, disabled |
| `auth_tokens` | Bearer tokens. Fields: token (PK, hex), user_id, kind (access/refresh), expires_at, created_at, user_agent, ip |
| `user_favorites` | Per-user star junction table. (user_id, photo_uid, created_at) |

The table above covers the core tables; `auth_tokens.token` holds the SHA-256 hash of the token, and `users` also carries the TOTP columns. The schema (`_SCHEMA` in `app/src/store.py`) has more: `clips_siglip` (SigLIP 2 vectors), `photo_albums`, `photo_tags`, `photo_kinds`, `photo_words` (OCR text), `person_aliases`, `merge_log` (undoable merges), `name_rejections`, `saved_searches`, `login_limits`, `sync_state`, `albums_sync_state` and `cache_state`.

Partial indexes:

- `idx_photos_done_time` — `capture_time DESC WHERE status='done' AND thumb_path IS NOT NULL AND thumb_path != ''` — keeps `/api/photos` cold latency at single-digit ms even on 100k libraries.

## Demo mode

In demo mode no bridge is contacted. `bridge_client.get_bridge()` returns a `DemoBridge` that serves a curated fixture of 122 freely licensed photos (72 Wikimedia Commons face portraits + 50 picsum scenes). The ML pipeline — InsightFace, CLIP, HDBSCAN — runs identically. See the [demo-mode guide](../getting-started/demo-mode.md) for details.

## What's not in the architecture (yet)

- **Multi-bridge support.** One proton-bridge per stack.
- **Push notifications.** Sync is purely poll-based.
- **GPU acceleration.** ONNX Runtime + InsightFace run on CPU only (`CPUExecutionProvider`); no GPU provider is wired.
- **Sync conflict resolution.** Local edits (tags, favorites, archived, hidden) are never written back to Proton — they're a parallel layer on top.

---

**Next:** [Configuration](configuration.md) lists every env var you can tune.
