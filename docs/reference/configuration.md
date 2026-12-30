# Configuration

Proton Faces is configured entirely through environment variables. The `app` and `indexer` containers share most of them; the bridge has its own (set in `compose.yml`, mostly Proton SDK env vars).

!!! warning "A variable in `.env` is not automatically visible to the containers"
    `compose.yml` has no `env_file`. Compose reads `.env` only to fill the `${VAR}` placeholders written in `compose.yml`, so a container sees a variable only when its `environment:` block names it. The tables below say which variables are wired that way; the others need a `compose.override.yml` (see [Where to set things](#where-to-set-things)).

## Compose-level (host-side)

Defaults are the ones `compose.yml` applies. **In `.env`?** says whether setting the variable in `.env` has an effect with the stock `compose.yml`.

| Variable | Default | In `.env`? | Description |
|----------|---------|-----------|-------------|
| `DATA_MOUNT` | named volume `data` | yes | Host path or `:volume` that backs `DATA_DIR`. On a server with a big disk, set `DATA_MOUNT=/srv/proton-faces/data`. The directory must be writable by UID 1000. |
| `DEMO_DATA_MOUNT` | named volume `demo-data` | yes | Same as `DATA_MOUNT`, for the `indexer-demo` and `app-demo` services. Deliberately separate: the demo writes its fixture and a `demo` admin with a publicly known password into its index. Never point it at the production data. |
| `AUTH_SESSION_MOUNT` | `./credentials/auth-session.json` | yes | Host path to the Proton session file (issue #32). The file is bind-mounted **only into the proton-bridge container** at `/data/auth-session.json` — the indexer and `app` containers have no path to it. The mount is writable because the SDK refreshes the file on disk. Override if your session lives elsewhere; the directory must be readable (and writable for refresh) by UID 1000. |
| `PORT` | `8080` | yes | Host port the web UI binds to. |
| `BIND_ADDRESS` | `0.0.0.0` | yes | Host address that port is published on. Behind a reverse proxy on the same host set `127.0.0.1`: a Docker-published port bypasses host firewalls such as ufw, so the default would also serve plain HTTP beside the proxy. |
| `SYNC_INTERVAL` | `600` (code default `300`) | yes | Seconds between sync ticks. Each tick is a cheap check of the newest `SYNC_TIP_SIZE` timeline entries; the full scan that reconciles deletions runs every `FULL_SCAN_INTERVAL`. Without compose (`python main.py`) the default is `300`. |
| `SYNC_LIMIT` | `0` | yes | Default sync limit (0 = all photos). |
| `WORKERS` | `3` (code default `2`) | yes | Number of recognition workers. |
| `CLUSTER_INTERVAL` | `1800` | yes | Default seconds between people-clustering runs. |
| `CLUSTER_MAX_FACES` | `5000` | no (override file) | Max unassigned faces per clustering run (0 = no cap). |
| `GPS_INTERVAL` | `21600` | yes | Default seconds between GPS/place enrichment runs. |
| `ALBUM_FULL_RESCAN_SEC` | `21600` (6 h) | no (override file) | How often (seconds) the albums sync runs a full photos-table rescan as a repair pass. Between rescans the sync is incremental (issue #95): only albums whose membership changed are recounted. Lower it to converge out-of-band edits faster at the cost of more scanning. |
| `FACE_SIM_THRESHOLD` | `0.45` | yes | Default cosine similarity threshold for face auto-tagging. |
| `MIN_CLUSTER_SIZE` | `3` | yes | Minimum faces to form a person cluster. Affects new clusters only; existing people are untouched. |
| `MIN_SAMPLES` | `2` | yes | HDBSCAN `min_samples`. `1` makes every face a cluster core and produces many spurious small clusters. New clusters only. |
| `PROTON_SYNC_GRACE_CYCLES` | `2` | yes | Grace period before a photo missing from the Proton timeline is marked deleted, counted in full-scan intervals: the photo must stay missing for `PROTON_SYNC_GRACE_CYCLES × max(SYNC_INTERVAL, FULL_SCAN_INTERVAL)` seconds. Protects against partial listings. Values below `1` are treated as `1`. |
| `FULLRES_RETRY_AFTER_SEC` | `600` | yes | How long a photo may wait in the full-res stage before it is queued again. Unsticks videos stranded by a bridge outage. |
| `FULLRES_BACKOFF_SEC` | `900` | yes | Per-photo pause after a failed full-res attempt, so one stuck video does not saturate the bridge's download queue. |
| `FULLRES_DRAIN_INTERVAL_SEC` | `15` | yes | Pause between two successful full-res downloads while the indexer drains a backlog. Bounds sustained bandwidth. |
| `SYNC_ENABLED` | `1` | no (override file) | `0` stops automatic sync and full scans; **Sync now** in the admin area still works. Initial value only: the admin **Sync** section overrides it at runtime (stored in `DATA_DIR/sync_config.json`). |
| `SYNC_TIP_SIZE` | `10` | no (override file) | How many of the newest timeline entries each sync tick fetches to detect new uploads. Overridable from the admin **Sync** section. |
| `FULL_SCAN_INTERVAL` | `21600` (6 h) | no (override file) | Seconds between full scans, the only path that reconciles deletions. `0` = manual only. Overridable from the admin **Sync** section. |
| `SYNC_DELETION_THRESHOLD` | `0.10` | no (override file) | A full scan stages no deletion when the remote listing is smaller than `1 − threshold` of the local count, and treats it as a truncated listing instead. Overridable from the admin **Sync** section. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset (off) | yes | OTLP/HTTP base URL of your collector, such as `http://otel-collector:4318`. Set it to export metrics from `app` and `indexer`. See [Observability](observability.md). |
| `OTEL_SDK_DISABLED` | `false` | yes | `true` turns metrics export off even with an endpoint set. |
| `OTEL_METRIC_EXPORT_INTERVAL` | `60000` | yes | Metrics export interval in milliseconds. |
| `LOG_LEVEL` | `INFO` | yes | Default logging verbosity. |
| `DEMO_ADMIN_PASSWORD` | `proton-faces` | yes (demo services) | Password for the auto-created `demo` admin in demo mode. |
| `RUN_INDEXER` | `0` | yes | Set `1` on the `app` service to start the in-process indexer (legacy single-process layout). |
| `INDEXER_STATUS_PORT` | `8091` | yes | Internal-only port on the `indexer` container for its `/status` endpoint. |
| `BRIDGE_CACHE_STALE_SEC` | `21600` (6 h) | no (override file) | Age (seconds) at which the on-disk Proton SDK cache is flagged "stale" by the admin Server-checks panel. Only fires when full-res downloads are also failing. Lower it to surface stale caches earlier; raise it if your bridge is idle for longer than 6 h. |
| `ORT_INTRA_OP_THREADS` | `1` | yes | Threads per ONNX Runtime session (CLIP). Default `1` prevents the indexer's workers + CLIP sessions from oversubscribing the CPU; raise only on a box with spare cores. `OMP_NUM_THREADS=1` is set in compose for the OpenMP-backed kernels (insightface). |
| `CLIP_BATCH_SIZE` | `4` | no (override file) | Max photos embedded per CLIP session.run in the indexer when the pending queue is deep (issue #98). With `ORT_INTRA_OP_THREADS=1`, batch>1 reuses per-core work and raises indexer throughput during a bulk backlog at the same CPU quota. Set `1` to disable batching. |
| `CLIP_BATCH_QUEUE_DEPTH` | `8` | no (override file) | Pending-queue depth at which indexer workers switch from batch=1 to `CLIP_BATCH_SIZE` micro-batching. Below it (typical for interactive reclaims) workers embed one photo at a time to keep first-result latency low. |
| `MODEL_IDLE_UNLOAD_SEC` | `900` | no (override file) | Seconds a process may sit idle before it releases its ONNX sessions (several hundred MB of RAM) and trims the heap. The `indexer` counts from its last processed photo (image encoder + InsightFace), each `app` worker from its last text or face search, or from its warm-up (text encoder + InsightFace). They reload on the next photo or search, which then takes a few seconds longer. `0` keeps them loaded for the life of the process; set it on `app` alone to keep searches fast at all times. With `RUN_INDEXER=1` only the indexer's rule applies. |
| `WEBP_METHOD` | `4` | no (override file) | WebP encoder effort for thumbnails/video posters. `6` (Pillow default) is the slowest; `4` is near-identical size at a fraction of the CPU (issue #101). |
| `APP_MEM_LIMIT` | `6g` | yes | Memory cap for the `app` container. Each uvicorn worker loads its own CLIP ONNX session (~838 MB RSS measured) + a per-worker matrix cache; 2 workers fit comfortably under 6 GiB. Lower it on small boxes if you also lower `UVICORN_WORKERS`. |
| `APP_CPUS` | `2.0` | yes | CPU cap for the `app` container, so CLIP/search can't starve the other containers on the host. |

## In-container

Set inside `compose.yml` for each service. Most match the compose-level defaults above; the in-container values are set explicitly so the single-process dev path (`python main.py` on the host) works without docker compose.

| Variable | Default in `app`/`indexer` | Description |
|----------|----------------------------|-------------|
| `DATA_DIR` | `/data` (in-container) | Persistent data (thumbnails, SQLite, vectors). Hardcoded to `/data` in both containers; override only for local single-process dev. |
| `MODELS_DIR` | `/models` (in-container) | Where the ML models live (baked into the image). Override only for testing. |
| `BRIDGE_URL` | `http://proton-bridge:8090` | Bridge container address (internal docker network). |
| `PORT` | `8080` (in-container) | Web UI port inside the `app` container. |
| `INDEXER_STATUS_URL` | `http://indexer:8091` | Where the `app` container reads the indexer's status from. For local single-process dev with `RUN_INDEXER=1`, override to `http://127.0.0.1:8091`. |
| `RUN_INDEXER` | `0` | Set `1` on the `app` container to start the in-process indexer. |
| `UVICORN_WORKERS` | `2` | Number of uvicorn workers serving the API. Each worker lazily loads its own CLIP ONNX session (~838 MB RSS) + a per-worker matrix cache, so this is the dominant term in the `app` container's memory footprint. Keep low on memory-constrained hosts; raise on memory-rich ones. Ignored when `RUN_INDEXER=1` (single-process mode). |
| `WARM_MODELS` | `1` | Pre-load the CLIP + InsightFace sessions in every uvicorn worker at startup (lifespan hook, issue #97) so the first `/api/search` and `/api/search/face` after a deploy/restart don't pay a multi-second model load inside a user request. Models are baked into the image and warmed at build time; this re-applies the per-process load in each worker. Set `0` to defer loading to the first request (tests/CLI use `0`). A failed warm-up is logged and non-fatal — the lazy path remains the fallback. The sessions are released again after `MODEL_IDLE_UNLOAD_SEC` without a search. |
| `SEARCH_MULTILINGUAL` | `1` | Embed text search queries with the multilingual encoder baked into `/models/mclip` (French, German, Italian, Spanish and 50+ other languages, same vector space as CLIP, so no re-index). It also uses less RAM than the English CLIP text encoder it replaces. `0` uses the English-only CLIP text encoder; it is also the fallback when the files are missing. |
| `SEARCH_MODEL` | `clip` | Model behind text search, read by the indexer **and** the app: `clip` (OpenAI CLIP ViT-B/32) or `siglip2` (Google SigLIP 2 ViT-B/16 in `/models/siglip2`: natively multilingual, about twice as accurate on our French retrieval benchmark, ~3× the CPU per photo, ~0.6 GB more RAM per app worker). Each model keeps its own vectors, so switching re-embeds every thumbnail in the background (`clip-backfill` thread, about one night for 80k photos on an N100) while search keeps serving the previous model until the new one covers 98 % of its photos; `/api/status` → `search_index` shows the progress. Switching back is instant. Falls back to `clip` when the SigLIP 2 files are missing. |
| `OCR_ENABLED` | `0` | `1` reads the text written in photos (signs, tickets, screenshots) so that search finds it. Read by the indexer **and** the app. The indexer's `ocr` thread reads the existing thumbnails in the background, then new photos, with PP-OCRv6 small from `/models/ocr`; expect up to ~0.7 GB more RAM on the indexer and none on the app. See [Search → Text in photos](../user-guide/search.md#text-in-photos). |
| `LOG_LEVEL` | `INFO` | Logging verbosity: `DEBUG` / `INFO` / `WARNING` / `ERROR`. |
| `FULL_SEMAPHORE_MAX` | `8` | Concurrent `/full` downloads one uvicorn worker forwards to the bridge. Not passed by `compose.yml`. |
| `SIDECAR_DIR` | `DATA_DIR/index` | Where the memory-mapped embedding files (`embeddings.npy`, CLIP matrices and their metadata) are written. Not passed by `compose.yml`. |
| `EXPOSE_API_DOCS` | `0` | `1` serves `/docs`, `/redoc` and `/openapi.json`. Off by default in every mode. Not passed by `compose.yml`. |
| `EXPOSE_OPERATIONAL_DETAILS` | `0` | `1` adds the hostname, the data path, the full platform string and the disk's total / used / free byte counts to `/api/admin/overview`. Not passed by `compose.yml`. |
| `FACE_SEARCH_MAX_UPLOAD_BYTES` | `8388608` (8 MB) | Largest file `POST /api/search/face` accepts. The request body is capped at this value plus 64 KB of multipart framing, before authentication. Not passed by `compose.yml`. |
| `FACE_SEARCH_MAX_IMAGE_PIXELS` | `50000000` | Largest decoded pixel count for a face-search upload (decompression-bomb guard). Not passed by `compose.yml`. |
| `APP_VERSION` | `dev` | Version string shown in the admin overview. Set by the image build. |
| `PHOTOS_DIR` | unset | Legacy Google Takeout import directory. Deprecated. |

### Demo flags

| Variable | Default | Description |
|----------|---------|-------------|
| `DEMO_MODE` | unset | `1` enables demo mode (no real Proton account). Set by the `indexer-demo` and `app-demo` compose services. Also turns `DEMO_HARDENING_MODE` on. |
| `DEMO_HARDENING_MODE` | on in `DEMO_MODE`, off otherwise | Master switch: every flag below that is **unset** takes its safe value (`DEMO_ALLOW_PUBLIC_THUMBS=0`, `DEMO_LOGIN_LOGS=0`, the three `DEMO_DISABLE_*=1`). A flag set explicitly always wins. `1` turns it on outside demo mode; `0` cannot turn it off inside demo mode. |
| `DEMO_ADMIN_PASSWORD` | `proton-faces` | Password of the auto-created `demo` admin. There is no prompt: unset means the default. |
| `DEMO_LOGIN_LOGS` | `0` | Log the demo admin password source at WARN on first boot. The password itself is NEVER logged regardless of this flag. Set `1` to log whether the password came from `DEMO_ADMIN_PASSWORD` or the default. |
| `DEMO_ALLOW_PUBLIC_THUMBS` | `0` | Binary media endpoints (`/thumb`, `/full`, `/cover`, `/crop`) are **secure by default**: they require a bearer token or a short-lived signed URL from `/api/sign`. Set `1` to make them world-readable (the `demo` compose profile does this so static `<img>` tags keep working). |
| `DEMO_DISABLE_ADMIN_AREA` | `0` | 404 the admin overview, schedule, sync, checks, maintenance and bridge-cache routes, plus the self-service password (`/api/auth/password`) and 2FA (`/api/auth/2fa/*`) routes. It does **not** close the user-management or backup routes, which have their own flags below. The demo compose services set it; there the other two are on as well through `DEMO_HARDENING_MODE`. |
| `DEMO_DISABLE_ADMIN_USER_MANAGEMENT` | `0` | 404 every `/api/admin/users*` route. Not passed by `compose.yml`; on in demo mode through `DEMO_HARDENING_MODE`. |
| `DEMO_DISABLE_BACKUPS` | `0` | 404 every `/api/admin/backup*` route. Not passed by `compose.yml`; on in demo mode through `DEMO_HARDENING_MODE`. |

To close the whole admin area outside demo mode, set all three `DEMO_DISABLE_*` flags, or set `DEMO_HARDENING_MODE=1` (which also keeps binary endpoints signed-only).

## Auth

| Variable | Default | Description |
|----------|---------|-------------|
| `SIGNING_SECRET` | required (prod) | HMAC key for the short-lived signed URLs on binary media endpoints (`/thumb`, `/full`, `/cover`, `/crop`). **Required outside `DEMO_MODE`** — the app refuses to start without it (`compose.yml` fails the `app` service with `${SIGNING_SECRET:?…}`), so a known default can't be used to forge signed URLs and signed URLs stay valid across all uvicorn workers (default 2, see `UVICORN_WORKERS`). Generate with `openssl rand -hex 32`. In `DEMO_MODE` the `app-demo` compose service passes `SIGNING_SECRET` through and accepts it empty: the app then mints a secret at each boot (logged as a warning) that all its workers share, so signed URLs do not survive a restart. |
| `INDEXER_TOKEN` | required (prod) | Shared secret the `app` container sends in the `X-Indexer-Token` header when proxying to the `indexer` container's control API on `:8091` (`/status`, `/trigger-sync`, `/sync-config` — `/healthz` is intentionally auth-free for compose healthchecks). **Required outside `DEMO_MODE`** — the indexer refuses to start without it (`compose.yml` fails both `indexer` and `app` services with `${INDEXER_TOKEN:?…}`), so the control API on the compose internal network cannot be triggered by any container that doesn't already know the secret. The `app` and `indexer` services share the same env var in `compose.yml` so they cannot drift. Generate with `openssl rand -hex 32`. In `DEMO_MODE` the `indexer-demo`/`app-demo` compose services allow an unset token (each falls back to a per-boot ephemeral value and logs a warning); operators that want stable across-restart auth can still set `INDEXER_TOKEN` explicitly. |
| `TOTP_ENCRYPTION_KEY` | _(falls back to `SIGNING_SECRET`)_ | Root key for the AES-GCM encryption of stored TOTP secrets. Set it separately from `SIGNING_SECRET` so the URL-signing secret can be rotated freely; rotating this value makes every enrolled 2FA secret undecryptable (recover with `python main.py --disable-2fa <user>`). |
| `STATUS_TOKEN` | _(empty, off)_ | Read-only token for a monitoring tool, sent as `Authorization: Bearer …` to `GET /api/status`. It returns library counts, indexer state and disk usage, without the `config` block, and is not a login: every other route answers 401. It does not expire. At least 32 characters, otherwise it is ignored with a warning. Generate with `openssl rand -hex 32`. |
| `AUTH_ACCESS_TTL` | `28800` (8 hours) | Bearer access-token lifetime in seconds. Set `0` for effectively no expiry during a session (not recommended). |
| `AUTH_REFRESH_TTL` | `2592000` (30 days) | Bearer refresh-token lifetime in seconds. |
| `AUTH_2FA_PENDING_TTL` | `300` (5 minutes) | How long a pending 2FA token stays valid (seconds) during the two-step login. After this window the user must re-enter username + password. |
| `AUTH_COOKIE_SECURE` | `0` | FP-1: set the `Secure` flag on the HttpOnly refresh-token cookie (`pf_refresh`). Default `0` so local `http://` testing and the demo work; set `1` behind TLS (the `app` compose service does). A `Secure` cookie is only sent over HTTPS, so leaving it `0` behind TLS is a regression of the XSS-exfiltration fix. |
| `TRUSTED_PROXY_IPS` | _(unset)_ | Comma-separated IPs/CIDRs (or `*`) whose `X-Forwarded-For`/`X-Forwarded-Proto` uvicorn trusts. Unset keeps uvicorn's loopback-only default, so behind a reverse proxy every request carries the proxy's address and the login limiter's per-IP layer throttles everyone behind it together. Set it to the proxy's network (e.g. `172.18.0.0/16`) so the real client IP reaches the limiter. |
| `CLIENT_IP_HEADER` | _(unset)_ | Request header holding the real client IP when a CDN or tunnel sits in front of the reverse proxy, e.g. `CF-Connecting-IP` behind a Cloudflare tunnel (the proxy's `X-Forwarded-For` is then the tunnel container, so `TRUSTED_PROXY_IPS` alone still collapses every client onto one address). Used only by the login rate limiter, and only for requests whose peer (after `TRUSTED_PROXY_IPS` processing) is itself inside `TRUSTED_PROXY_IPS` — so both must be set, and the trusted range must cover the tunnel's address as the proxy reports it. Any other request, or an invalid/missing header value, keeps the socket peer, so a client that bypasses the proxy chain cannot choose its own limiter key. |
| `AUTH_MAX_CONCURRENT_LOGINS` | `4` | Max bcrypt password checks running at once per uvicorn worker. Excess logins wait up to 10 s and then receive `503` + `Retry-After` — bounds the CPU a credential-stuffing flood can pin. |
| `MAX_JSON_BODY_BYTES` | `262144` (256 KB) | Ceiling on any non-multipart request body; larger bodies get `413` before parsing. `/api/search/face` has its own ceiling instead: `FACE_SEARCH_MAX_UPLOAD_BYTES` plus 64 KB of multipart framing, also enforced before auth. |
| `API_THREADPOOL_SIZE` | `16` | Threads the API runs sync routes on (anyio's default is 40). Each thread keeps its own SQLite connection and page cache, so this bounds memory more than throughput. |
| `SQLITE_CACHE_KB` | `8000` | Per-connection SQLite page cache in KB. Connections are thread-local, so the app's cost is `API_THREADPOOL_SIZE × SQLITE_CACHE_KB`. |
| `INDEXER_SQLITE_CACHE_KB` | `64000` | Value compose passes as `SQLITE_CACHE_KB` to the indexer, which has only a handful of long-lived threads. |
| `SQLITE_MMAP_MB` | `256` | SQLite memory-mapped I/O window in MB. Pages live in the OS page cache, shared by every connection and process (reclaimable, not counted as anonymous RSS), so setting it to roughly the size of `index.sqlite3` keeps the whole index readable from RAM. `0` disables mmap. |
| `FULL_CACHE_MAX_MB` | `2048` | Disk budget in MB for full-resolution images kept under `DATA_DIR/fullcache` after their first `/full` fetch; later views are served from disk instead of a Proton download + decrypt. Images only (videos and Range requests are never stored), least recently viewed evicted first, deleted photos purged with their thumbnails. `0` disables the cache. |
| `ADMIN_PASSWORD` | unset → prompt | Pre-set the first admin's password so `--create-admin` runs non-interactively (e.g. from an init container). At least 8 characters or the command rejects it. |

## Performance tuning

A few knobs are worth knowing for large libraries:

```bash
# More parallel recognition workers (capped at #cores - 1)
WORKERS=6

# Less frequent clustering (cheaper if you don't add photos often)
CLUSTER_INTERVAL=3600

# More aggressive face auto-tagging
FACE_SIM_THRESHOLD=0.40

# More frequent sync (faster pick-up of new photos, more API calls)
SYNC_INTERVAL=120
```

The default `WORKERS=3` keeps one core free for the API event loop on a 4-core box. On a 6-core box, `WORKERS=5` is a reasonable ceiling.

## Bridge-only env vars

The `proton-bridge` container reads these (set in `compose.yml`):

| Variable | Default | Description |
|----------|---------|-------------|
| `PORT` | `8090` | Bridge container port (internal only). |
| `BRIDGE_HOST` | `0.0.0.0` | Bridge bind address. Set to `127.0.0.1` when running outside Docker to avoid LAN exposure (issue #43). Not passed by `compose.yml`. |
| `BRIDGE_TOKEN` | _(required)_ | Shared secret the `app` and `indexer` containers send as `Authorization: Bearer` to the bridge. `docker compose up` fails loudly when unset, and the bridge process exits at boot with an empty token unless `BRIDGE_HOST` is loopback or `BRIDGE_AUTH_DISABLED=1`. Generate with `openssl rand -hex 32`. |
| `BRIDGE_AUTH_DISABLED` | `0` | Explicit opt-out of bridge authentication for loopback-only dev setups. Never set it on a bridge reachable from other containers or the LAN. Not passed by `compose.yml`. |
| `DATA_DIR` | `/data` | Where the bridge caches the session + work files. |
| `PROTON_DRIVE_CREDENTIALS_STORE` | `unsafe_file` | Session storage backend. `unsafe_file` (default) keeps the plaintext session at `/data/auth-session.json` (the `AUTH_SESSION_MOUNT` bind mount). `pass` selects the SDK's encrypted store: the bridge image ships `pass` + `gnupg`, and its entrypoint generates a container-local GPG key (in the `bridge-gnupg` volume), initializes the store (in the `bridge-pass-store` volume), and migrates an existing plaintext session on first start. See [Session file → Encrypted store](../getting-started/session-export.md#encrypted-store-pass). Live only since PR #129 — earlier compose files hardcoded `unsafe_file`. |
| `PROTON_DRIVE_CACHE_DIR` | `/data` | Where the SDK caches encrypted blobs. |
| `PROTON_DRIVE_BASE_URL` | `drive-api.proton.me` | Custom Proton API environment. Read by the Proton SDK CLI, not by code in this repo, and commented out in `compose.yml`: uncomment the line there (or use an override file) before setting it. |
| `PROTON_DRIVE_SKIP_MANIFEST_VERIFICATION` | `0` | `1` skips the end-to-end manifest and address-key verification on downloads. Workaround for full-res downloads that hang on some migrated accounts (issue #39). Leave at `0` unless you hit that hang. |
| `PROTON_BRIDGE_RATE_LIMIT` | `0` (image default; `3` in `compose.yml`) | Sustained outbound requests/second at the *operation* layer: one token per bridge operation start (timeline sync, node listing, album sync, thumbnail batch, full-res download). Honors `Retry-After` on 429 responses. |
| `PROTON_BRIDGE_RATE_BURST` | `10` (image default; `2` in `compose.yml`) | Burst allowance for the operation-layer bucket. Outside the image, with the variable unset, the bridge derives `max(1, ceil(rate × 2))`. |
| `PROTON_BRIDGE_RATE_LIMIT_HTTP` | derived: `RATE_LIMIT × 10` | Requests/second at the SDK's HTTP transport — the patched `HTTPClient` acquires a token before **every** upstream HTTPS call (paginated listings, block downloads, thumbnail requests), not just operation starts (issue #44). Unset/empty derives as `PROTON_BRIDGE_RATE_LIMIT × 10` (default compose: 3 ops/s → 30 HTTP req/s); explicit `0` disables this layer. Also honors `Retry-After` on 429/503. |
| `PROTON_BRIDGE_FULL_RES_TIMEOUT_MS` | `300000` | Full-res download queue-slot clamp and the `/full` MIME-lookup deadline (issue #55). The client can further clamp via the `X-Timeout-Ms` header. |
| `PROTON_BRIDGE_TIMELINE_TIMEOUT_MS` | `1800000` | Deadline for a full `/timeline` sync (pagination + node-key decrypt) (issue #55). |
| `PROTON_BRIDGE_NODES_TIMEOUT_MS` | `300000` | Deadline for the `/nodes` metadata lookup (issue #55). |
| `PROTON_BRIDGE_ALBUMS_TIMEOUT_MS` | `300000` | Deadline for the `/albums` listing (issue #55). |
| `PROTON_BRIDGE_THUMBNAILS_TIMEOUT_MS` | `300000` | Deadline for a `/thumbnails` batch download (issue #55). |
| `PROTON_BRIDGE_MAX_VIDEO_TEMP_BYTES` | `2147483648` (2 GiB) | Cap (bytes) on the temp file a video full-res request may materialize to disk (issue #62). `0` disables the cap. When the node's claimed size exceeds it, the bridge refuses with **507 Insufficient Storage** before any download starts — the temp file lives on the same volume as the SQLite index, so an uncapped multi-GB video can starve every service. HEAD requests are answered from node metadata and never write a temp file. |
| `BRIDGE_SDK_LOGS` | `0` (off) | Full Proton SDK console logging: per-block download detail and upstream debug statements (issue #70). Default OFF — the SDK's unaudited log statements are noisy and widen the blast radius for accidental secret logging. Set to `1` only when troubleshooting a bridge issue. `warn`/`error` logs are always emitted regardless. |

## Local dev (single-process)

For `python main.py` on the host:

```bash
DATA_DIR=./data \
MODELS_DIR=./data/models \
BRIDGE_URL=http://127.0.0.1:8090 \
LOG_LEVEL=DEBUG \
RUN_INDEXER=1 \
INDEXER_STATUS_URL=http://127.0.0.1:8091 \
ADMIN_PASSWORD=changeme \
python -m main --create-admin admin
```

Then open http://localhost:8080.

## Verifying the config

The `?` overlay in the footer shows seven values under **Config** for a signed-in user: `SYNC_INTERVAL`, `CLUSTER_INTERVAL`, `GPS_INTERVAL`, `WORKERS`, `FACE_SIM_THRESHOLD`, `MIN_CLUSTER_SIZE` and `PHOTOS_DIR`. They come from the `app` container, so they reflect the indexer only when both containers get the same values. For anything else, check what a container actually received:

```bash
docker compose exec app env | sort
docker compose exec indexer env | sort
```

## Where to set things

- **In `.env`** for the variables `compose.yml` references as `${VAR}` (or pass them inline: `KEY=value docker compose up -d`).
- **In a `compose.override.yml`** next to `compose.yml` for everything else. Compose merges it automatically; don't edit `compose.yml` itself.

These variables are read by the code but are **not** in the stock `compose.yml`, so `.env` alone has no effect on them:

- `app` and `indexer`: `ALBUM_FULL_RESCAN_SEC`, `API_THREADPOOL_SIZE`, `AUTH_2FA_PENDING_TTL`, `AUTH_ACCESS_TTL`, `AUTH_REFRESH_TTL`, `AUTH_MAX_CONCURRENT_LOGINS`, `BRIDGE_CACHE_STALE_SEC`, `CLIP_BATCH_SIZE`, `CLIP_BATCH_QUEUE_DEPTH`, `CLUSTER_MAX_FACES`, `DEMO_DISABLE_ADMIN_USER_MANAGEMENT`, `DEMO_DISABLE_BACKUPS`, `DEMO_HARDENING_MODE`, `DEMO_LOGIN_LOGS`, `EXPOSE_API_DOCS`, `EXPOSE_OPERATIONAL_DETAILS`, `FACE_SEARCH_MAX_UPLOAD_BYTES`, `FACE_SEARCH_MAX_IMAGE_PIXELS`, `FULL_CACHE_MAX_MB`, `FULL_SCAN_INTERVAL`, `FULL_SEMAPHORE_MAX`, `MAX_JSON_BODY_BYTES`, `MODEL_IDLE_UNLOAD_SEC`, `SEARCH_MULTILINGUAL`, `SIDECAR_DIR`, `SQLITE_MMAP_MB`, `SYNC_DELETION_THRESHOLD`, `SYNC_ENABLED`, `SYNC_TIP_SIZE`, `TOTP_ENCRYPTION_KEY`, `WEBP_METHOD`, and the `OTEL_*` variables other than the three listed above.
- `proton-bridge`: `BRIDGE_HOST`, `BRIDGE_AUTH_DISABLED`, `PROTON_DRIVE_BASE_URL`.

`SQLITE_CACHE_KB` is passed to the indexer only, from `INDEXER_SQLITE_CACHE_KB`. `ADMIN_PASSWORD` is read by `scripts/create-admin.sh` on the host, which feeds it to the container on stdin.

Example `compose.override.yml`:

```yaml
services:
  app:
    environment:
      - FULL_CACHE_MAX_MB=0
      - AUTH_ACCESS_TTL=3600
      - TOTP_ENCRYPTION_KEY=${TOTP_ENCRYPTION_KEY:?}
  indexer:
    environment:
      - MODEL_IDLE_UNLOAD_SEC=0
```

Set a variable on both `app` and `indexer` when both read it (the sync, clustering and cache settings).

---

**Next:** [REST API](api.md) lists every endpoint.
