# Changelog

All notable changes to proton-faces are documented here. The format is based on [Keep a Changelog](https://keepachangelog.com/), and this project adheres to [Semantic Versioning](https://semver.org/).

Releases are cut by pushing a `v*` tag (or running the **Release** workflow with a version) — see [Installation → Releases](getting-started/installation.md#releases). The GitHub Release notes are generated from merged PRs; this file is the curated, human-written record.

## Unreleased

## 1.9.2 — 2026-12-30

Highlights: the app gives its memory back when nobody searches. No new feature.

### Changed

- The app releases its search models (text encoder + InsightFace) after `MODEL_IDLE_UNLOAD_SEC` (default 15 min) without a search, as the indexer already did. The first search after a pause reloads them and takes longer; set `MODEL_IDLE_UNLOAD_SEC=0` on the `app` service to keep them loaded.

## 1.9.1 — 2026-12-29

Highlights: the fixes from a security and stability audit. No new feature.

### Security

- The demo profile no longer shares the production data volume: the demo fixture and its `demo` admin account (public password) could end up in a real index.
- `POST /api/people/{id}/merge_all` accepts at most 500 `source_ids`; list offsets are capped; an integer beyond 64 bits answers `400` instead of `500`.
- JSON fields of the wrong type (a list where a string is expected) answer `400` instead of `500` on the user-management and people routes.
- `POST /api/search/face`: the request body is now capped before authentication (file limit + 64 KB of multipart framing). An anonymous client could previously make the app spool an arbitrarily large upload to disk before getting its `401`.

### Upgrade notes

- The demo services now store their data in a volume of their own (`demo-data`, or `DEMO_DATA_MOUNT`). An existing local demo starts from the fixture again; its old data is still in the `data` volume. If you ran the demo and a real library on the same volume, delete the `demo` user from the admin area.

### Fixed

- Photos could stay in `downloading` forever after a restart in the middle of a thumbnail batch, or when the bridge left a photo out of its answer. They now go back to the queue or are marked in error.
- Bridge: a slow or stalled reader of a full-resolution stream no longer lets the download buffer grow without bound or hold a download slot past its deadline; video temp files are removed once, whether the stream ends, fails or is cancelled.
- Demo mode: `/api/photos/{uid}/full` answered `500`.
- A fresh named data volume was owned by root, so a new install crash-looped with `PermissionError: /data/work`.

### Changed

- Documentation aligned with the code: the three required secrets in the install steps, the demo command (`docker compose --profile demo up -d indexer-demo app-demo`), the full-resolution image cache in the privacy pages, which variables `compose.yml` passes to the containers, the scope of `DEMO_DISABLE_ADMIN_AREA`, and 19 routes missing from the API reference.

### Dependencies

- tokenizers 1.0, insightface 2.2, starlette 1.11, python-multipart 0.0.37, opentelemetry-sdk 1.46; bridge base image Bun 1.5.

## 1.9.0 — 2026-12-24

Highlights: people can have several names, and search can find the text written in photos.

### Upgrade notes

- Pull both images and restart all three services. There is no new required setting.
- Reading text in photos is off by default. To turn it on, set `OCR_ENABLED=1` on **both** the indexer and the app; see [Search → Text in photos](user-guide/search.md#text-in-photos).

### Added

- `OCR_ENABLED=1` (off by default): search finds the text written in photos, such as signs, tickets and screenshots.
- Other names for people ("Mamie", a nickname): understood by search, face tagging and the People search box.

### Fixed

- The app creates the tables a new version adds, instead of failing on some pages until the upgraded indexer has started.

## 1.8.0 — 2026-12-24

Highlights: search understands people and dates, the People page suggests who unnamed faces are, and new photos are picked up without listing the whole library.

### Upgrade notes

- Pull both images and restart all three services. New tables are created at startup; there is no new required setting.
- The bridge now signs in to Proton under its own client name. If Proton refuses the existing session, sign in again: `docker compose exec proton-bridge proton-bridge login`, then `docker compose restart proton-bridge`.

### Added

- `STATUS_TOKEN` (optional, off by default): a read-only token that lets a monitoring tool read library counts, indexer state and disk usage from `/api/status`. No other route accepts it.
- Search reads people and dates in the query, in French and English: "Anna plage été 2022". Each shows as a removable chip, like the city.
- **Who is this?** on the People page: unnamed groups that look like a named person, to confirm or reject in one click.
- **Type** filter with Proton's own categories (selfies, screenshots, panoramas…).
- Saved searches, private to each user.
- `proton-bridge login`: create the Proton session without installing the CLI.

### Changed

- The bridge is built on Proton's SDK `cli/v0.9.0` and identifies itself as `external-drive-proton_faces`, as Proton asks of third-party clients, instead of `cli-drive`.
- Between full scans the indexer asks Proton only for what changed. A new upload costs two requests instead of a listing of the whole library, and deletions and album changes are noticed at the next check instead of the next full scan. The full scan remains, and only it confirms deletions.
- Search queries are limited to 300 characters.

## 1.7.1 — 2026-12-21

Highlights: switching the search model writes far less to disk.

### Upgrade notes

- Pull the new images and restart the indexer, which carries the fix. There is no new setting and no database change. Vectors that are already computed are kept.

### Fixed

- Re-embedding the library for a new search model no longer rewrites the face and search files on disk every minute: the search file is refreshed every 15 minutes while it runs, and once more at the end. One 80k-photo switch to SigLIP 2 had written about 550 GB.

## 1.7.0 — 2026-12-20

Highlights: an optional, much more accurate search model (SigLIP 2), place names understood inside search queries, and search results sorted by date.

### Upgrade notes

- Pull both images and restart the indexer as well as the app: the indexer creates the new `clips_siglip2` table at startup.
- `SEARCH_MODEL` defaults to `clip`, so nothing changes until you opt in. To switch, set `SEARCH_MODEL=siglip2` on **both** the indexer and the app. The indexer then re-embeds every thumbnail in the background: about 0.9 s per photo per core on an Intel N100, so roughly 21 h for 80k photos on one thread, or about half that with `ORT_INTRA_OP_THREADS=2` on the indexer. Search keeps serving CLIP until 98 % of the photos have SigLIP 2 vectors. Follow the progress in `/api/status` under `search_index`. Photos added during the re-embedding become searchable at the switch-over.
- With `siglip2`, each app worker uses about 0.6–0.75 GB more RAM, and a query takes about 0.3 s on an N100.
- The app image is about 0.9 GB larger (SigLIP 2 image and text encoders).

### Added

- `SEARCH_MODEL=siglip2` runs text search on Google's SigLIP 2 ViT-B/16, which is natively multilingual and about twice as precise as CLIP on French queries. The indexer re-embeds the library in the background, and search switches over once the new vectors are complete.
- Search reads a city of your library in the query: "maison à Willems" ranks the houses among the photos taken in Willems, and "Willems" alone lists them by date. A **Place** chip shows the city and removes it with one click.
- Search results can be sorted by date (newest or oldest first) as well as by best match.

### Fixed

- "On this day" no longer shows above search results.

### Dependencies

- pillow-heif 1.9.

## 1.6.0 — 2026-12-20

Highlights: search and interface in French, combined filters, multi-select, undo a merge / split a person, a date scrubber on the timeline, an admin area usable on phones, and a strict script CSP.

### Upgrade notes

- Pull both images and restart the stack: the indexer creates the new `merge_log` and `login_limits` tables at startup (the app alone does not migrate the database).
- If your reverse proxy sets its own `Content-Security-Policy`, remove `'unsafe-inline'` from its `script-src`, or keep it: the app's header is the stricter one either way, and browsers enforce both.
- The app image is about 135 MB larger (multilingual text encoder). `SEARCH_MULTILINGUAL=0` falls back to the English encoder; there is no re-indexing either way.
- `PROTON_DRIVE_SKIP_MANIFEST_VERIFICATION` now defaults to `0`. Set it back to `1` only if full-resolution downloads hang.

### Added

- **Search in French (and 50+ other languages)** — text queries go through a multilingual encoder distilled into CLIP's space (`clip-ViT-B-32-multilingual-v1`, int8 ONNX, pinned and checksummed), so "chien sur la plage" works without re-indexing. `SEARCH_MULTILINGUAL=0` restores the English-only encoder.
- **French interface** — the UI follows the browser language (French or English) and the account menu switches it. The translations live in `static/i18n.js`, outside the SPA code.
- **Combined filters** — a Filters panel next to search narrows the grid (or a text search) by people (photos with *all* of them, e.g. two people together), place, tag, a month range and favorites. `GET /api/photos` and `GET /api/search` accept `person` (repeatable), `place`, `tag`, `date_from`, `date_to`, `only_favorites` together.
- **Select several photos at once** — a check on each card (long-press on phones), Shift+click for a range; the bar at the bottom favorites, archives / unarchives, tags or downloads them all. Backed by `POST /api/photos/bulk`.
- **Undo a merge** — every merge (explicit, rename, merge-all, suggested) returns an `undo_id`; the toast has an **Undo** button and a **Recent merges** list on the People page keeps the last 30 days. Undo restores the person, moves its faces back and unassigns the faces auto-tagging added because of the merge.
- **Split a person** — the cover picker has a **Split** mode: tick the faces that belong to someone else and move them to a new person (`POST /api/people/{id}/split`).
- **Download the original** from the photo detail view (`GET /api/photos/{uid}/full?download=1` sends the original file name).
- **Timeline date scrubber** — a draggable date rail beside the photo grid and a year/month picker to jump anywhere in the library (#327).
- **Phone shell** — a More sheet for the views the tab bar hides, URL routing, safe areas and 44 px touch targets (#296); month headings, a quieter phone grid and pull-down to close the viewer (#301); the admin modal is usable on phones (#326).
- **Optional OpenTelemetry metrics** — `app` and `indexer` export request, search, model-load, photo and per-job metrics over OTLP/HTTP when `OTEL_EXPORTER_OTLP_ENDPOINT` is set. Off by default. See [Observability](reference/observability.md). (#284)
- **Revocable signed media URLs** and refresh-token reuse detection (#303).
- **Disk cache for full-resolution photos**, a service-worker thumbnail cache, and a tunable SQLite `mmap` (#315).
- The indexer releases idle ML models after `MODEL_IDLE_UNLOAD_SEC` (#298).

### Changed

- **Strict script CSP** — the SPA's JavaScript moved out of `index.html` into `static/app.js` (plus `theme-init.js`), so the `Content-Security-Policy` now sends `script-src 'self'` without `'unsafe-inline'`: injected inline scripts and `on*=` handlers can no longer run. If your reverse proxy adds its own CSP, remove `'unsafe-inline'` from its `script-src` too.
- **Login limiter shared across workers and restarts** — failure counters and lockouts are stored in SQLite instead of per-worker memory, so `UVICORN_WORKERS=N` no longer multiplies an attacker's budget by N and restarting the app no longer clears a lockout.
- **Cursor pagination for the photo grid** — `/api/photos` returns `next_cursor` and accepts `cursor` (keyset on capture time + uid), so scrolling deep into a large library no longer slows down, and archiving photos from a selection no longer makes the next page skip some.
- **E2E manifest verification is on by default** (`PROTON_DRIVE_SKIP_MANIFEST_VERIFICATION=0`). The Bun 1.2 hang it worked around no longer reproduces on Bun 1.4; set it to `1` only if full-res downloads hang on your account.
- **Smaller app image** — multi-stage build: compilers, `curl` and `unzip` stay in the builder stage; the base image is pinned by digest.
- **Faster first load** — Leaflet and markercluster load only when a map is first shown, not on every page.
- Each process loads only the CLIP encoder it uses (#293); face detection and CLIP run outside the write transaction (#291).
- The SPA shell is always revalidated and the service worker is network-first (#299).
- Image publishing is gated on the test suite; `:edge` is built from `main` (#274).
- The `indexer` service has a compose healthcheck (`/healthz`).
- Successful `/api/status`, `/api/health` and `/healthz` probes are no longer written to the access log.
- **E2E smoke test in CI** — `scripts/e2e_smoke.py` starts a real server on a seeded database and drives the SPA with Playwright (desktop in English, phone in French).
- Dependabot groups minor/patch Python bumps and GitHub Actions bumps into one PR each.

### Fixed

- **Archived photos are hidden from the Photos grid and from search again**, as documented: `GET /api/photos` now defaults to `include_archived=false`, and text and face search skip archived, hidden (duplicate) and deleted photos.
- **Search results page past the first 200** — `/api/search` honours `offset` and the grid keeps loading results as you scroll (up to 1,000).
- **Videos are searchable** — videos took the full-res path, which wrote a poster but never a CLIP embedding, so most videos never appeared in text search. A background job now embeds the poster of every done photo missing one.
- **Startup no longer rebuilds three dropped indexes** on `photos` (favorited / archived / hidden) on every boot of every process.
- **Proton outages surface as retryable 503s** instead of 500s / cut streams from the bridge; the indexer logs a one-line warning and retries next cycle instead of a traceback.
- **Safe restore** — `restore_db.py` checks the backup's integrity and moves the live database *with its `-wal`/`-shm`* aside before restoring; the FAQ's `cp` recipe could replay a stale WAL onto the restored file.
- Indexer worker threads survive a locked database (#290); the clustering window rotates (#297); face-suggest 500, sync-loop spin and stale-cache face reassignment (#295); thumbnail client timeout, atomic backups and video posters (#300); `/full` content type, streamed sidecar build, memories dates (#302).
- Anonymous `/api/status` returns reachability only (#294); re-authentication and health routes hardened (#292); an admin changing their own password revokes their other sessions (#297).
- The bridge is re-pinned to the Proton Drive SDK after upstream rewrote its history (#323).

## 1.5.0 — 2026-10-18

### Added

- Opt-in face names, swipe and slideshow in the photo viewer (#273).
- **User-selectable person cover photo** — the "main photo" shown on each People card is no longer stuck at "highest-confidence crop". A **Set photo** button on each card opens a face-crop grid picker; a **Set as cover** action is also available from the face popover in photo detail. Backed by `GET /api/people/{id}/faces` and `POST /api/people/{id}/cover`.
- **New public site.** GitHub Pages now serves a hand-built product page at the root (`website/`), an 80-second canvas film at [`/video/`](https://mmornati.github.io/proton-faces/video/) (English and French, no video file), and this documentation under [`/docs/`](https://mmornati.github.io/proton-faces/docs/) with a matching "viewfinder" skin. Old documentation URLs redirect to `/docs/`. Build locally with `scripts/build-site.sh`.

### Changed

- The app image moves to Python 3.14 (#272).

## 1.4.0 — 2026-09-21

### Changed

- Python 3.12, insightface 2.0 and numpy 2.x; wider runtime and ML dependency ranges; bcrypt 5.0 with the 72-byte password limit enforced; Bun 1.4 for the bridge (#232–#238).
- The Nocturne design system moves to standalone CSS files (#236).
- Anonymous clusters below the size threshold are hidden, with a prune-small admin action (#247).

### Security

- F-09/F-03 invariants restored, metadata XSS closed, list inputs bounded (#241); login CPU bounded with a per-IP budget, TOTP replay guard and body-size limit (#242); full CSP and HSTS, vendored Leaflet, TOTP key split (#248).

### Fixed

- Bridge uid sweep, cache flush, fail-closed token and 429 mapping (#243); indexer transaction integrity, atomic sidecars, EXIF orientation (#249); UI refresh race and authenticated face search (#245); `done_photos()` planner regression (#239).

## 1.3.0 — 2026-09-20

### Changed

- `api.py` split into an aggregator and route modules (#231).

## 1.1.0 — 2026-09-20

### Fixed

- **Admin schedule setter no longer silently ignores invalid values** — `PUT /api/admin/schedule` now returns `400` with the list of rejected fields (out-of-range hour/minute/keep, non-numeric values, non-boolean `enabled`) instead of keeping the old values and reporting success (issue #111).
- **Scheduled backups no longer skip their minute** — the backup worker now catches up with a single backup if it was down at the scheduled time, instead of racing the exact `hh:mm` on its 60-second tick and silently missing the slot (issue #111).
- Bridge: FIFO limiter, video HEAD from metadata, bounded uid accumulation, opt-in SDK logs, async fs calls (#212–#219).
- Demo profile services (`indexer-demo`, `app-demo`) now carry the same container hardening as prod (`cap_drop: ALL`, `no-new-privileges`, `mem_limit`, `pids_limit`, CPU caps) — demo is the profile most likely to be exposed publicly (issue #110).

### Changed

- Faster thumbnails (WebP method 4), keyset pagination in the indexer's pending rebuild, chunked `IN (...)` lists (#220–#230).

## 1.0.0 — 2026-09-16

### Added

- Google-Photos-like features: videos, favorites, archive, tags, memories, duplicates, person map, live search (#2).
- Multi-user auth with roles and per-user favorites (#10); web admin area — users, backups, schedule, health checks (#11).
- Indexer split into its own container (#7); signed-URL gate for binary endpoints and demo hardening flags (#16).
- **MkDocs documentation site** with dark-slate + amber Material theme, deployed to GitHub Pages ([docs site](https://mmornati.github.io/proton-faces/)).
- **`DEMO_MODE`** (`DEMO_MODE=1`) — runs the full app without a Proton account. Built-in fixture of 82 CC0/Unsplash photos (32 face portraits + 50 picsum scenes), auto-created `demo` admin user, GPS-injected for the places demo.
- **`docker compose --profile demo`** brings up only `indexer-demo` + `app-demo`; the proton-bridge container is skipped.
- **`scripts/fetch-demo-assets.py`** — fetches the demo fixture (idempotent, re-runnable).
- **`scripts/capture_screenshots.py`** — Playwright-driven capture of every UI view (PNG screenshots + MP4 screencasts). Used to generate the docs assets.
- `compose.yml` now includes the demo profile services.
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
