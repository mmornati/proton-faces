# Status & diagnostics

Every view shows a slim bottom status bar with the indexer's live state. Click the `?` in the footer to open the full **Status & diagnostics** overlay.

![Status overlay](../assets/screenshots/status-modal.png){ loading=lazy }

## The bottom status bar

Always visible on every view. Five segments, left to right:

1. **Bridge** — green dot if the bridge is online + logged in, red otherwise.
2. **Progress** — `X / Y photos`. Updates as the indexer progresses.
3. **Counts** — `W faces · Z people`.
4. **Last sync** — `sync: 3m ago`.
5. **(right)** — Press `?` for details.

The bar refreshes every 60 s.

## The `?` overlay

Click the `?` in the footer to open a modal with:

- **Bridge** — reachable or not, Proton session logged in or not.
- **Indexing** — photos indexed, displayable, without preview, stuck in full-res, pending, the count by status, total faces, CLIP embeddings, people.
- **Background jobs** — indexer start time, last sync (and its last error), last cluster, last GPS run, pending queue depth, thread liveness (each background thread's name + alive pill).
- **Storage** — bytes consumed by the thumbnail dir + the SQLite file.
- **Config** — seven values: `SYNC_INTERVAL`, `CLUSTER_INTERVAL`, `GPS_INTERVAL`, `WORKERS`, `FACE_SIM_THRESHOLD`, `MIN_CLUSTER_SIZE`, `PHOTOS_DIR`. Signed-in users only.

Server details (Python version, uptime, disk) are in the admin area, not here.

## The data behind it

The status data comes from two endpoints:

- `GET /api/status` (called every 60 s by the footer)
- `GET /api/admin/overview` (admin-only, more detail)

The `app` container doesn't run the indexer by default (`RUN_INDEXER=0`), so it **proxies** the indexer's `/status` endpoint over the compose network:

```
app  ──HTTP GET /status──▶  indexer:8091
```

The proxy result is cached for 30 s and the call has a 3 s timeout. If the indexer is unreachable, the footer surfaces an honest `—` and the overlay shows the failure.

In single-process mode (`RUN_INDEXER=1`), the proxy falls back to the in-process `_runtime` dict — same shape, no extra round-trip.

## Thread liveness

The indexer runs 8 background threads plus one per recognition worker (11 with the compose default `WORKERS=3`), and one more when OCR is on:

| Thread | What it does |
|---|---|
| `sync` | Every `SYNC_INTERVAL` s, check the newest timeline entries for new uploads; every `FULL_SCAN_INTERVAL` s, diff the whole timeline against the local index |
| `downloader` | Batch-download new thumbnails from the bridge into `work_dir` |
| `fullres` | For HEIC / video, download full-res + generate a local thumbnail |
| `worker-N` (×3) | Run face detection + CLIP on each downloaded photo |
| `cluster` | Every `CLUSTER_INTERVAL` s, run HDBSCAN over new face embeddings |
| `gps` | Every `GPS_INTERVAL` s, spawn a child process for GPS enrichment |
| `albums` | Every `SYNC_INTERVAL` s, refresh Proton album names + counts |
| `sidecar` | Rewrite the memory-mapped embedding files in `DATA_DIR/index` when faces or vectors changed |
| `clip-backfill` | Re-embed thumbnails after a `SEARCH_MODEL` switch |
| `ocr` | Only with `OCR_ENABLED=1`: read the text in thumbnails |

The overlay shows which ones are alive. A dead thread is the most useful diagnostic — it's a clue that something has wedged.

## What to do when…

- **Bridge red.** The proton-bridge container can't reach Proton or you've been signed out. Check `docker compose logs proton-bridge`.
- **Photos pending > 0.** New photos on Proton not yet downloaded. Wait for the next sync, or press **Sync now** in the admin area (`POST /api/admin/sync/trigger`). Do not start a second `indexer_main.py` in the container: the index supports a single indexer.
- **Faces count not growing.** Either no new photos have arrived, or face detection is wedged. Restart the indexer: `docker compose restart indexer`.
- **People count stuck at 0.** There are fewer than `MIN_CLUSTER_SIZE` (default 3) look-alike unassigned faces, or the first cluster run (`CLUSTER_INTERVAL`) has not happened yet. Wait for more photos or lower the value.
- **Last sync > 1 h ago.** Sync loop is stuck. Check the indexer logs.

## API endpoints

| Endpoint | Purpose |
|----------|---------|
| `GET /api/status` | Aggregated status. Without a token: reachability only. For a monitoring tool, set [`STATUS_TOKEN`](../reference/configuration.md) |
| `GET /api/health` | Bridge reachability only (no auth) |
| `GET /api/admin/overview` | Server / disk / last backup (admin only) |
| `POST /api/admin/checks` | Run the eight health checks on demand (admin only) |
| `POST /api/admin/sync/trigger` | Start a sync now (admin only) |

---

**Next:** head to the [Reference](../reference/index.md) section for architecture, configuration, and the full REST API.
