# REST API

Every endpoint exposed by the FastAPI app. All routes require authentication unless noted. Roles: `read` < `write` < `admin`.

Authentication is via `Authorization: Bearer <token>`. Get a token from `POST /api/auth/login` (username + password). The bearer token TTL is `AUTH_ACCESS_TTL` (8 h default). Refresh via `POST /api/auth/refresh` with a refresh token (TTL `AUTH_REFRESH_TTL`, 30 d default).

## Conventions

- All responses are JSON unless the endpoint is documented as binary.
- Timestamps are epoch seconds (integer) unless noted.
- Photo `uid` is a string (Proton's node uid).
- Person `id` is an integer (SQLite autoincrement).
- Errors are `{"detail": "<message>"}` with the appropriate HTTP status.

## Auth

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| POST | `/api/auth/login` | none | `{username, password}` → `{access_token, refresh_token, expires_in, user}`. Also sets the refresh token as the HttpOnly `pf_refresh` cookie (FP-1) |
| POST | `/api/auth/refresh` | none | Reads the refresh token from the HttpOnly `pf_refresh` cookie, falls back to a `{refresh_token}` body. Rotates the refresh token (P-02) and re-sets the cookie → new `{access_token, refresh_token, user}` |
| POST | `/api/auth/logout` | bearer | Revoke the access token and the HttpOnly refresh cookie's token (F-08), then clear the cookie |
| GET | `/api/auth/me` | bearer | Current user (`{id, username, display_name, role}`) |
| GET | `/api/auth/limits` | none | Public; UI uses this for the login screen |

## Public status

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/api/health` | none | `{ok: true, bridge: {reachable, loggedIn}}` |
| GET | `/api/status` | none / any | Without a valid access token: `now` and bridge reachability only. With one: library stats, indexer state, disk usage and config (footer + `?` overlay data). With [`STATUS_TOKEN`](configuration.md): the same without config. |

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
| GET | `/api/photos/{uid}/full` | bearer or signed URL (binary) | Full-resolution stream (HTTP Range supported) |
| POST | `/api/sign` | bearer | Returns `{sig, exp}` for a binary path (`/thumb`/`/full`/`/cover`/`/crop`), so `<img>`/`<video>` tags can append `?sig=&exp=` to URLs |
| PATCH | `/api/photos/{uid}` | write | Toggle `favorited` / `archived` / `hidden` (any subset) |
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
| GET | `/api/albums` | read | `{albums: [{uid, name, photo_count, start_ts, end_ts, cover_url}]}` |
| GET | `/api/albums/{album_uid}/photos` | read | Photos in an album |

## Places

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/api/places?limit=500` | read | `{places: [{place, city, count}]}` |
| GET | `/api/map?limit=1000` | read | `{markers: [{place, city, count, lat, lng, thumb_url}]}` |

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
| POST | `/api/people/{id}/name` | write | Rename (auto-merges if name exists) |
| PUT | `/api/people/{id}/aliases` | write | Replace a named person's other names `{aliases: [...]}` (20 at most) |
| POST | `/api/people/{src}/merge` | write | Explicit merge `{target_id}`; returns `undo_id` |
| GET | `/api/people/merges?limit=20` | read | Merges of the last 30 days that can be undone |
| POST | `/api/people/merges/{id}/undo` | write | Undo a merge; `409` when it can no longer be undone |
| POST | `/api/people/{id}/split` | write | Move `{face_ids, name}` to a new person; returns `{new_person_id, moved}` |
| GET | `/api/faces/unassigned?limit=500` | read | The unassigned queue |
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
| POST | `/api/search/face` (multipart upload) | read | Face search by example |

## Admin: users

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/api/admin/users` | admin | List all users |
| POST | `/api/admin/users` | admin | Create a user (`{username, password, role, display_name?}`) |
| PATCH | `/api/admin/users/{id}` | admin | Edit display_name / role / disabled / password |
| DELETE | `/api/admin/users/{id}` | admin | Delete a user (refuses to delete the last admin) |
| POST | `/api/admin/users/{id}/logout` | admin | Revoke all that user's tokens |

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
| POST | `/api/admin/checks` | admin | Run the seven health checks on demand |
| POST | `/api/admin/people/gc-empty` | admin | Delete anonymous, face-less placeholder `people` rows (`{deleted: N, ok: true}`); idempotent sweep, never touches named people |
| POST | `/api/admin/people/prune-small` | admin | Retroactively apply `MIN_CLUSTER_SIZE`: body `{min_photos?, dry_run?}`; deletes anonymous clusters with fewer photos than the threshold, releasing their faces to the unassigned queue. `dry_run: true` returns `candidate_count` only. Named people are never touched. |
| POST | `/api/admin/db/compact` | admin | `VACUUM` the SQLite index and truncate the WAL; returns `before_bytes`, `after_bytes`, `reclaimed_bytes`. `409` while the indexer holds the write lock. |

## Static

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/` | none | The single-page web UI (vanilla JS) |
| GET | `/assets/*` | none | JS / CSS / images |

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
