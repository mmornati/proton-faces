# Changelog

All notable changes to proton-faces are documented here. The format is based on [Keep a Changelog](https://keepachangelog.com/), and this project adheres to [Semantic Versioning](https://semver.org/).

Releases are cut by pushing a `v*` tag (or running the **Release** workflow with a version) — see [Installation → Releases](getting-started/installation.md#releases). The GitHub Release notes are generated from merged PRs; this file is the curated, human-written record.

## Unreleased

### Fixed

- **Archived photos are hidden from the Photos grid and from search again**, as documented: `GET /api/photos` now defaults to `include_archived=false`, and text and face search skip archived, hidden (duplicate) and deleted photos.
- **Search results page past the first 200** — `/api/search` honours `offset` and the grid keeps loading results as you scroll (up to 1,000).
- **Videos are searchable** — videos took the full-res path, which wrote a poster but never a CLIP embedding, so most videos never appeared in text search. A background job now embeds the poster of every done photo missing one.
- **Startup no longer rebuilds three dropped indexes** on `photos` (favorited / archived / hidden) on every boot of every process.
- **Proton outages surface as retryable 503s** instead of 500s / cut streams from the bridge; the indexer logs a one-line warning and retries next cycle instead of a traceback.
- **Safe restore** — `restore_db.py` checks the backup's integrity and moves the live database *with its `-wal`/`-shm`* aside before restoring; the FAQ's `cp` recipe could replay a stale WAL onto the restored file.

- **Admin schedule setter no longer silently ignores invalid values** — `PUT /api/admin/schedule` now returns `400` with the list of rejected fields (out-of-range hour/minute/keep, non-numeric values, non-boolean `enabled`) instead of keeping the old values and reporting success (issue #111).
- **Scheduled backups no longer skip their minute** — the backup worker now catches up with a single backup if it was down at the scheduled time, instead of racing the exact `hh:mm` on its 60-second tick and silently missing the slot (issue #111).

### Added

- **French interface** — the UI follows the browser language (French or English) and the account menu switches it. The translations live in `static/i18n.js`, outside the SPA code.
- **Search in French (and 50+ other languages)** — text queries go through a multilingual encoder distilled into CLIP's space (`clip-ViT-B-32-multilingual-v1`, int8 ONNX, pinned and checksummed), so "chien sur la plage" works without re-indexing. `SEARCH_MULTILINGUAL=0` restores the English-only encoder.
- **Select several photos at once** — a check on each card (long-press on phones), Shift+click for a range; the bar at the bottom favorites, archives / unarchives, tags or downloads them all. Backed by `POST /api/photos/bulk`.
- **Combined filters** — a Filters panel next to search narrows the grid (or a text search) by people (photos with *all* of them, e.g. two people together), place, tag, a month range and favorites. `GET /api/photos` and `GET /api/search` accept `person` (repeatable), `place`, `tag`, `date_from`, `date_to`, `only_favorites` together.
- **Undo a merge** — every merge (explicit, rename, merge-all, suggested) returns an `undo_id`; the toast has an **Undo** button and a **Recent merges** list on the People page keeps the last 30 days. Undo restores the person, moves its faces back and unassigns the faces auto-tagging added because of the merge.
- **Split a person** — the cover picker has a **Split** mode: tick the faces that belong to someone else and move them to a new person (`POST /api/people/{id}/split`).
- **Download the original** from the photo detail view (`GET /api/photos/{uid}/full?download=1` sends the original file name).

- **Optional OpenTelemetry metrics** — `app` and `indexer` export request, search, model-load, photo and per-job metrics over OTLP/HTTP when `OTEL_EXPORTER_OTLP_ENDPOINT` is set. Off by default. See [Observability](reference/observability.md).
- **User-selectable person cover photo** — the "main photo" shown on each People card is no longer stuck at "highest-confidence crop". A **Set photo** button on each card opens a face-crop grid picker; a **Set as cover** action is also available from the face popover in photo detail. Backed by `GET /api/people/{id}/faces` and `POST /api/people/{id}/cover`.
- **MkDocs documentation site** with dark-slate + amber Material theme, deployed to GitHub Pages ([docs site](https://mmornati.github.io/proton-faces/)).
- **`DEMO_MODE`** (`DEMO_MODE=1`) — runs the full app without a Proton account. Built-in fixture of 82 CC0/Unsplash photos (32 face portraits + 50 picsum scenes), auto-created `demo` admin user, GPS-injected for the places demo.
- **`docker compose --profile demo`** brings up only `indexer-demo` + `app-demo`; the proton-bridge container is skipped.
- **`scripts/fetch-demo-assets.py`** — fetches the demo fixture (idempotent, re-runnable).
- **`scripts/capture_screenshots.py`** — Playwright-driven capture of every UI view (PNG screenshots + MP4 screencasts). Used to generate the docs assets.

### Changed

- **Strict script CSP** — the SPA's JavaScript moved out of `index.html` into `static/app.js` (plus `theme-init.js`), so the `Content-Security-Policy` now sends `script-src 'self'` without `'unsafe-inline'`: injected inline scripts and `on*=` handlers can no longer run. If your reverse proxy adds its own CSP, remove `'unsafe-inline'` from its `script-src` too.
- **Cursor pagination for the photo grid** — `/api/photos` returns `next_cursor` and accepts `cursor` (keyset on capture time + uid), so scrolling deep into a large library no longer slows down, and archiving photos from a selection no longer makes the next page skip some.
- **E2E smoke test in CI** — `scripts/e2e_smoke.py` starts a real server on a seeded database and drives the SPA with Playwright (desktop in English, phone in French).
- **Login limiter shared across workers and restarts** — failure counters and lockouts are stored in SQLite instead of per-worker memory, so `UVICORN_WORKERS=N` no longer multiplies an attacker's budget by N and restarting the app no longer clears a lockout.
- **E2E manifest verification is on by default** (`PROTON_DRIVE_SKIP_MANIFEST_VERIFICATION=0`). The Bun 1.2 hang it worked around no longer reproduces on Bun 1.4; set it to `1` only if full-res downloads hang on your account.
- The `indexer` service has a compose healthcheck (`/healthz`).
- Successful `/api/status`, `/api/health` and `/healthz` probes are no longer written to the access log.
- **Smaller app image** — multi-stage build: compilers, `curl` and `unzip` stay in the builder stage; the base image is pinned by digest.
- **Faster first load** — Leaflet and markercluster load only when a map is first shown, not on every page.
- Dependabot groups minor/patch Python bumps and GitHub Actions bumps into one PR each.

- **New public site.** GitHub Pages now serves a hand-built product page at the root (`website/`), an 80-second canvas film at [`/video/`](https://mmornati.github.io/proton-faces/video/) (English and French, no video file), and this documentation under [`/docs/`](https://mmornati.github.io/proton-faces/docs/) with a matching "viewfinder" skin. Old documentation URLs redirect to `/docs/`. Build locally with `scripts/build-site.sh`.
- `compose.yml` now includes the demo profile services.
- Demo profile services (`indexer-demo`, `app-demo`) now carry the same container hardening as prod (`cap_drop: ALL`, `no-new-privileges`, `mem_limit`, `pids_limit`, CPU caps) — demo is the profile most likely to be exposed publicly (issue #110).
- `.env.example` documents `DEMO_MODE` and `DEMO_ADMIN_PASSWORD`.

## 0.9.0 — Multi-user auth (PR-9)

### Added

- Local multi-user accounts (username + bcrypt password).
- Roles: `read`, `write`, `admin`.
- Bearer-token authentication with separate access (8 h) and refresh (30 d) tokens.
- Per-user favorites (`user_favorites` table).
- Admin area (gear-icon modal): overview, health checks, backups, schedule, users.

## 0.8.0 — Three-container split (issue #4)

### Changed

- Recognition pipeline moved to its own `indexer` container.
- `app` container serves the FastAPI API + web UI only by default.
- Single-process layout still available via `RUN_INDEXER=1`.

## 0.7.0 — HEIC + video support

### Added

- Local thumbnail generation for HEIC/HEIF photos (no Proton preview).
- Video poster extraction via ffmpeg; ffprobe-based duration.

## 0.6.0 — Face tagging propagation

### Added

- Naming one face auto-tags every unassigned face with cosine similarity above `FACE_SIM_THRESHOLD`.
- Suggested merges (pairwise cluster similarity ≥ 0.40).

## 0.5.0 — Places

### Added

- GPS reverse-geocoding via `reverse_geocoder`.
- Leaflet world map with clustered city markers.
- Per-person map view.

## 0.4.0 — Search

### Added

- Zero-shot CLIP text search.
- Face search by example (multipart upload).
- Free-text search debounced 250 ms.

## 0.3.0 — People + clustering

### Added

- InsightFace (RetinaFace + ArcFace) for detection + embeddings.
- HDBSCAN clustering, incremental.
- People grid with face-crop covers.
- Rename / merge / unassign.

## 0.2.0 — Indexing pipeline

### Added

- Proton bridge (Bun + Proton SDK).
- Thumbnail downloader.
- Recognition workers.
- SQLite index + numpy vector store.

## 0.1.0 — Initial release

### Added

- FastAPI app + vanilla-JS web UI.
- Three-tab navigation (Photos, Favorites, Archive).
- Date rail, "On this day" strip.
- Stars, archive, hide.
