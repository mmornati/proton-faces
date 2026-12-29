# REST API

Every endpoint exposed by the FastAPI app. All routes require authentication unless noted. Roles: `read` < `write` < `admin`.

Authentication is via `Authorization: Bearer <token>`. Get a token from `POST /api/auth/login` (username + password). The bearer token TTL is `AUTH_ACCESS_TTL` (8 h default). Refresh via `POST /api/auth/refresh` with a refresh token (TTL `AUTH_REFRESH_TTL`, 30 d default).

## Conventions

- All responses are JSON unless the endpoint is documented as binary.
- Timestamps are epoch seconds (integer) unless noted.
- Photo `uid` is a string (Proton's node uid).
- Person `id` is an integer (SQLite autoincrement).
- Errors are `{"detail": "<message>"}` with the appropriate HTTP status.
- List routes clamp `limit` (default 200, maximum 500 unless stated), `offset` (maximum 1,000,000; 10,000 on `/api/faces/unassigned` and `/api/people/{id}/faces`) and similarity `threshold` values (minimum 0.2). Use the `cursor` of `/api/photos` for deep paging.
- An integer beyond 64 bits, in a path, a query string or a body, answers `400 integer out of range`.
- JSON bodies are capped at `MAX_JSON_BODY_BYTES` (256 KB); larger ones get `413`.
- The interactive OpenAPI pages (`/docs`, `/redoc`, `/openapi.json`) are off unless `EXPOSE_API_DOCS=1`.

## Auth

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| POST | `/api/auth/login` | none | `{username, password}` → `{access_token, refresh_token, token_type, expires_in, user}`. Also sets the refresh token as the HttpOnly `pf_refresh` cookie (FP-1). When the account has 2FA on, the answer is `{2fa_required: true, pending_token, user}` instead and no token is issued: finish with `/api/auth/2fa/verify`. `429` after too many failures, `503` + `Retry-After` when too many logins are being checked at once |
| POST | `/api/auth/2fa/verify` | none | Second login step: `{pending_token, code}` → the same token answer as a login without 2FA. The pending token expires after `AUTH_2FA_PENDING_TTL` |
| POST | `/api/auth/refresh` | none | Reads the refresh token from the HttpOnly `pf_refresh` cookie, falls back to a `{refresh_token}` body. Rotates the refresh token (P-02) and re-sets the cookie → new `{access_token, refresh_token, user}` |
| POST | `/api/auth/logout` | bearer | Revoke the access token and the HttpOnly refresh cookie's token (F-08), then clear the cookie |
| GET | `/api/auth/me` | bearer | Current user (`{id, username, display_name, role, admin_area, totp_enabled}`). `admin_area` is `false` when `DEMO_DISABLE_ADMIN_AREA` is on |
| POST | `/api/auth/password` | bearer | Change your own password: `{current_password, new_password}` (8 characters minimum) → `{ok, revoked_sessions}`. Every other session of the user is revoked |
| POST | `/api/auth/2fa/setup` | bearer | Start 2FA enrollment: `{password}` → `{secret, otpauth_uri, issuer}`. `409` when 2FA is already on |
| POST | `/api/auth/2fa/confirm` | bearer | `{code}` from the authenticator app → `{ok, totp_enabled: true}` |
| POST | `/api/auth/2fa/disable` | bearer | Turn your 2FA off with `{code}` or `{password}` |
| GET | `/api/auth/limits` | none | Public; UI uses this for the login screen |

`/api/auth/password` and the three bearer `2fa` routes answer `404` when `DEMO_DISABLE_ADMIN_AREA` is on (the public demo).

## Public status

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/api/health` | none | `{ok: true, bridge: {reachable, loggedIn}}` |
| GET | `/api/status` | none / any | Without a valid access token: `now` and bridge reachability only. With one: library stats, indexer state, disk usage and config (footer + `?` overlay data). With [`STATUS_TOKEN`](configuration.md): the same without config. |
| GET | `/api/stats` | read | Library counts only (photos by status, faces, CLIP embeddings, people) |
| GET | `/api/bridge_health` | read | Bridge reachability and session state, cached for 30 s |

## Photos

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/api/photos?limit=200&offset=0` | read | Page of indexed photos (`{photos: [...], next_cursor}`) |
| GET | `/api/photos?limit=200&cursor=<next_cursor>` | read | Next page by keyset cursor (main grid and favorites): fast at any depth, no duplicates when photos arrive meanwhile. `400` on a malformed cursor |
| GET | `/api/photos?place=Lille` | read | Photos from a place |
| GET | `/api/photos?before=1716240000` | read | Photos captured before an epoch timestamp |
| GET | `/api/photos?only_favorites=true` | read | Your favorites |
| GET | `/api/photos?tag=dog` | read | Photos carrying a tag |
| GET | `/api/photos?include_archived=true` | read | Include archived photos in the grid (hidden by default) |
| GET | `/api/photos/archived` | read | Every archived photo |
| GET | `/api/memories?month=&day=` | read | "On this day" photos (`{month, day, photos}`) |
| GET | `/api/duplicates?limit=200` | read | Groups by sha1 (`{groups: [...]}`) |
| GET | `/api/photos/{uid}` | read | Single photo row |
| GET | `/api/photos/{uid}/meta` | read | Full metadata + live Proton node info + album names |
| GET | `/api/photos/{uid}/thumb` | bearer or signed URL (binary) | 512px WebP, immutable cache |
| GET | `/api/photos/{uid}/full` | bearer or signed URL (binary) | Full-resolution stream (HTTP Range supported). `?download=1` adds `Content-Disposition: attachment` |
| POST | `/api/sign` | bearer | `{paths: [...], ttl?}` → `{urls: [{path, sig, exp}], ttl}`. Each path must start with `/api/` and end in `/thumb`, `/full`, `/cover` or `/crop`; 1000 paths at most; `ttl` is clamped to 30–3600 s (default 300). Append `?sig=&exp=` to the path so `<img>`/`<video>` tags can load it. One invalid path rejects the whole request with `400` |
| PATCH | `/api/photos/{uid}` | write | Toggle `favorited` / `archived` / `hidden` (any subset) |
| POST | `/api/photos/bulk` | write | Apply one change to many photos: `{uids: [...], favorited?, archived?, add_tags?, remove_tags?}`, 500 uids at most. Unknown uids are skipped and counted in `missing` |
| GET | `/api/photos/{uid}/faces` | read | All face rows for this photo |
| GET | `/api/photos/{uid}/tags` | read | User tags |
| PUT | `/api/photos/{uid}/tags` | write | Replace the tag list (`{tags: [...]}`) |
| GET | `/api/photos/anchors` | read | Year-month anchors for the date rail |

## Tags

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/api/kinds` | read | `{kinds: [{name, count}, ...]}`: Proton's photo categories (`Selfies`, `Screenshots`, …), usable as `kind=` on `/api/photos` and `/api/search` |
| GET | `/api/tags` | read | `{tags: [{name, count}, ...]}` |

## Albums

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/api/albums?q=` | read | `{albums: [{uid, name, photo_count, start_ts, end_ts, cover_url}], total}`; `q` filters by name, `total` counts all albums |
| GET | `/api/albums/{album_uid}/photos` | read | Photos in an album |

## Places

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/api/places?limit=500&q=` | read | `{places: [{place, city, count}], total}` (`limit` up to 5000) |
| GET | `/api/map?limit=1000&q=` | read | `{markers: [{place, city, count, lat, lng, thumb_url}]}` (`limit` up to 5000) |

## People & faces

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/api/people?q=&limit=200&offset=0` | read | List clusters, optional name filter |
| GET | `/api/people/{id}/cover` | bearer or signed URL (binary) | Face-crop cover JPEG, immutable cache |
| GET | `/api/people/{id}/faces` | read | Every face of a person, with crop URLs (cover picker) |
| POST | `/api/people/{id}/cover` | write | Set cover photo `{face_id}` |
| GET | `/api/people/{id}/photos` | read | Photos containing this person |
| GET | `/api/people/{id}/map` | read | Per-person map markers |
| GET | `/api/people/duplicates?threshold=0.40&limit=50` | read | Suggested merges |
| GET | `/api/people/suggested-merges?threshold=0.40&limit=50&offset=0` | read | People that have look-alikes, named first: `{people, total, named, limit, offset}` |
| GET | `/api/people/{id}/similar?threshold=0.40&limit=50&offset=0` | read | People whose mean face embedding is close to this one: `{similar, total}` |
| POST | `/api/people/{id}/name` | write | Rename (auto-merges if name exists, and then returns `undo_id`) |
| PUT | `/api/people/{id}/aliases` | write | Replace a named person's other names `{aliases: [...]}` (20 at most) |
| POST | `/api/people/{src}/merge` | write | Explicit merge `{target_id}`; returns `undo_id` |
| POST | `/api/people/{id}/merge_all` | write | Merge the people in `{source_ids: [...]}` (500 at most) into `{id}`; returns `merged_count` and `undo_id` |
| POST | `/api/people/{id}/merge_all_similar` | write | Merge every person similar to `{id}`: `{threshold?, max_sources?, dry_run?}`. `max_sources` is capped at 500; `dry_run: true` returns the candidate count without merging |
| GET | `/api/people/merges?limit=20` | read | Merges of the last 30 days that can be undone |
| POST | `/api/people/merges/{id}/undo` | write | Undo a merge; `409` when it can no longer be undone |
| POST | `/api/people/{id}/split` | write | Move `{face_ids, name}` to a new person; returns `{new_person_id, moved}` |
| GET | `/api/faces/unassigned?limit=200&offset=0` | read | The unassigned queue (`limit` up to 500) |
| GET | `/api/faces/{id}/crop` | bearer or signed URL (binary) | Face-crop JPEG |
| GET | `/api/faces/{id}/suggest?limit=5` | read | Ranked "who might this be" people (face→person-mean-embedding similarity) |
| POST | `/api/faces/{id}/person` | write | Assign (`{person_id}` or `{name}`); propagation kicks in |
| POST | `/api/faces/{id}/unassign` | write | Unassign from person |
| GET | `/api/people/name-suggestions?limit=20&per_person=24` | read | Unnamed groups that look like a named person |
| POST | `/api/people/{id}/reject` | write | `{source_ids}`: never suggest these groups for this person again |

## Search

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/api/search?q=dog&limit=100&offset=0` | read | CLIP text search (`q` up to 300 characters), paginated with `offset`; archived and hidden photos are left out. A city of the library in `q` becomes a place filter (`detect_place=false` turns it off) and the response then carries `interpreted: {place, query, people?, dates?}`. Named people and dates are read too (`detect_people=false`, `detect_dates=false`). With `OCR_ENABLED`, photos where every remaining word is written come first and `interpreted.text` is set (`detect_text=false` turns it off). `tz_offset` is the browser's `getTimezoneOffset()`. `sort` is `relevance`, `date_desc` or `date_asc`: the date orders sort the 300 best matches by date |
| GET | `/api/searches` | read | Your saved searches |
| POST | `/api/searches` | write | `{name, query: {q, people, place, tag, kind, from, to, fav}}`; the same name replaces it |
| DELETE | `/api/searches/{id}` | write | Delete one of your saved searches |
| POST | `/api/search/face` (multipart upload) | read | Face search by example. The file is capped at `FACE_SEARCH_MAX_UPLOAD_BYTES` (8 MB) and `FACE_SEARCH_MAX_IMAGE_PIXELS`; `413` beyond, also for an oversized request body before authentication |

## Admin: users

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/api/admin/users` | admin | List all users |
| POST | `/api/admin/users` | admin | Create a user (`{username, password, role, display_name?}`) |
| PATCH | `/api/admin/users/{id}` | admin | Edit display_name / role / disabled / password |
| DELETE | `/api/admin/users/{id}` | admin | Delete a user (refuses to delete the last admin) |
| POST | `/api/admin/users/{id}/logout` | admin | Revoke all that user's tokens |
| POST | `/api/admin/users/{id}/2fa/disable` | admin | Force-disable a user's 2FA (lost authenticator) |

These routes answer `404` when `DEMO_DISABLE_ADMIN_USER_MANAGEMENT` is on.

## Admin: server ops

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/api/admin/overview` | admin | Server / disk / last backup summary |
| POST | `/api/admin/backup` | admin | Trigger a manual snapshot now |
| GET | `/api/admin/backups` | admin | List snapshots |
| DELETE | `/api/admin/backups/{name}` | admin | Delete a snapshot |
| POST | `/api/admin/backups/prune` | admin | Prune `{keep}` |
| GET | `/api/admin/schedule` | admin | Read the auto-backup schedule |
| PUT | `/api/admin/schedule` | admin | Update the schedule (`{enabled, hour, minute, keep}`); `400` with the rejected field names on invalid values |
| GET | `/api/admin/sync` | admin | Sync state and settings: `{last_sync, last_sync_error, threads, tip_interval, config}` |
| PUT | `/api/admin/sync` | admin | Update the sync settings (`enabled`, `tip_size`, `full_scan_interval`, `deletion_threshold`); stored on the indexer, no restart |
| POST | `/api/admin/sync/trigger` | admin | Ask the indexer to run a full scan on its next sync-loop iteration |
| POST | `/api/admin/checks` | admin | Run the eight health checks on demand |
| GET | `/api/admin/bridge/cache` | admin | State of the Proton SDK cache files in the bridge; `502` when the bridge does not answer |
| POST | `/api/admin/bridge/cache/clear` | admin | Delete the SDK cache files and restart the bridge |
| POST | `/api/admin/people/gc-empty` | admin | Delete anonymous, face-less placeholder `people` rows (`{deleted: N, ok: true}`); idempotent sweep, never touches named people |
| POST | `/api/admin/people/prune-small` | admin | Retroactively apply `MIN_CLUSTER_SIZE`: body `{min_photos?, dry_run?}`; deletes anonymous clusters with fewer photos than the threshold, releasing their faces to the unassigned queue. `dry_run: true` returns `candidate_count` only. Named people are never touched. |
| POST | `/api/admin/db/compact` | admin | `VACUUM` the SQLite index and truncate the WAL; returns `before_bytes`, `after_bytes`, `reclaimed_bytes`. `409` while the indexer holds the write lock. |

The backup routes answer `404` when `DEMO_DISABLE_BACKUPS` is on, the others when `DEMO_DISABLE_ADMIN_AREA` is on. See [Demo flags](configuration.md#demo-flags).

## Static

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/` | none | The single-page web UI (vanilla JS) |
| GET | `/app.js`, `/i18n.js`, `/sw.js`, `/manifest.json`, `/vendor/*`, … | none | Static files, served from the root. There is no `/assets/` or `/static/` prefix |

## Example: search by face

```bash
curl -X POST http://localhost:8080/api/search/face \
  -H "Authorization: Bearer $TOKEN" \
  -F "file=@/path/to/face.jpg"
```

Response:

```json
{
  "results": [
    { "uid": "…", "thumb_url": "…", "score": 0.81, "favorited_by_me": false, "tags": [], "archived": false, "hidden": false, "kind": "image" },
    ...
  ],
  "total": 17
}
```

## Example: rename a person

```bash
curl -X POST http://localhost:8080/api/people/7/name \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "Alice"}'
```

Response (newly created):

```json
{ "ok": true, "merged": false }
```

Or, when the name already exists:

```json
{ "ok": true, "merged": true, "target_id": 3, "photo_count": 42, "face_count": 18 }
```

---

**Next:** [Security & privacy](security-privacy.md) explains what's on disk, what's not, and how the auth model works.
