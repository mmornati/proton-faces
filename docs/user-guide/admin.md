# Admin area

Admins get a **⚙ gear** button in the top-right of the header. Click it to open a single scrolling panel with these sections: **Server**, **Maintenance**, **Server checks**, **Backup**, **Schedule**, **Indexer sync** and **Users**.

The gear icon only appears if you're logged in as a user with the `admin` role.

![Admin overview](../assets/screenshots/admin-overview.png){ loading=lazy }

## Overview

- **Server** — your role, app version, Python version, uptime, data size. The hostname, the data path, the full platform string and the disk's total / used / free byte counts are filled in only with `EXPOSE_OPERATIONAL_DETAILS=1`.
- **Disk** — disk usage of the data volume (thumbnails dir + SQLite file).
- **Last backup** — timestamp and size of the most recent snapshot.

## Maintenance

Two one-shot actions live under the server overview:

- **Prune small unnamed clusters** — shows how many anonymous people rows
  fall below `MIN_CLUSTER_SIZE` photos, then deletes them on confirmation.
  Faces are not lost: they go back to the unassigned queue and the next
  cluster run regroups them under the current settings. Named people are
  never touched. (`POST /api/admin/people/prune-small`, `dry_run` supported.)
- **Compact index** — runs `VACUUM` on the SQLite index to reclaim free
  pages (backups made with `VACUUM INTO` already skip them). It needs the
  write lock, so run it while the indexer is idle; a busy database answers
  `409`. (`POST /api/admin/db/compact`.)

Two more are reachable elsewhere:

- **Clear bridge cache** — a button on the *Bridge cache* row of the server
  checks. It deletes the Proton SDK's local cache files and restarts the
  bridge; the caches are rebuilt on the next calls. Use it when that check
  reports a stale cache while full-res downloads fail.
  (`GET /api/admin/bridge/cache`, `POST /api/admin/bridge/cache/clear`.)
- **Remove empty people** — API only: deletes anonymous people rows that no
  longer have any face. (`POST /api/admin/people/gc-empty`.)

## Health checks

Eight checks, run on demand with **Run checks now** (`POST /api/admin/checks`), each with an ok/bad pill and a short status:

1. **DB integrity** — SQLite `PRAGMA integrity_check`.
2. **Free disk space** — `shutil.disk_usage` on `DATA_DIR`.
3. **Backup freshness** — last backup is within the configured retention window.
4. **Backup dir writable** — `_backups/` is creatable + writeable.
5. **Data dir writable** — `DATA_DIR` is creatable + writeable.
6. **Indexer liveness** — the indexer's status endpoint (`INDEXER_STATUS_PORT`) responds within 2 s.
7. **Proton bridge reachability** — `/api/health` reports the bridge is online + logged in.
8. **Bridge cache** — flags the SDK cache when it is older than `BRIDGE_CACHE_STALE_SEC` **and** full-res downloads failed in the last 15 minutes.

![Admin users](../assets/screenshots/admin-users.png){ loading=lazy }

## Backups

Every SQLite snapshot lives under `DATA_DIR/_backups/` as `index-<UTC-stamp>.sqlite3`. Snapshots are created with `VACUUM INTO` so they're consistent against the live WAL DB and non-blocking.

![Admin backups](../assets/screenshots/admin-backups.png){ loading=lazy }

| Action | UI | API |
|---|---|---|
| List snapshots | See the table | `GET /api/admin/backups` |
| Create one now | Click **Create backup now** | `POST /api/admin/backup` |
| Delete a snapshot | Click **Delete** on a row (with confirm) | `DELETE /api/admin/backups/{name}` |
| Prune | Click **Prune** | `POST /api/admin/backups/prune {"keep":N}` |

<div class="pf-video">
  <video src="../assets/screencasts/admin-backup.mp4" controls preload="metadata"></video>
</div>

<p class="pf-shot-caption">Open admin gear → Backup section → click Create backup now → watch the new snapshot appear.</p>

Path traversal is rejected: the snapshot name must be a bare file name (no directory part) of an existing file in `DATA_DIR/_backups/`.

## Schedule

A daily auto-backup runs inside the `app` container. Configurable:

- **Enabled** — on/off.
- **Hour** — 0–23 UTC.
- **Minute** — 0–59.
- **Keep** — 1–365 (oldest pruned after every successful backup).

Stored at `DATA_DIR/admin_config.json`. The daemon thread wakes every minute and runs at most one backup per UTC day, so a missed backup doesn't pile up — if the worker was down at the scheduled time, it catches up with a single backup on the next wake.

Invalid values (out-of-range hour/minute/keep, non-numeric, or a non-boolean `enabled`) are rejected with `400` and a `detail` listing every rejected field; the stored schedule is left unchanged.

### API

| Endpoint | Purpose |
|----------|---------|
| `GET /api/admin/schedule` | Read the schedule |
| `PUT /api/admin/schedule` | Update the schedule |

## Indexer sync

Shows the sync settings and lets you change them without a restart: automatic sync on/off, how many recent timeline entries each tick checks, the full-scan interval and the deletion safety threshold. **Sync now** starts a sync immediately. The values start from the `SYNC_*` / `FULL_SCAN_INTERVAL` environment variables and are then stored in `DATA_DIR/sync_config.json`.

| Endpoint | Purpose |
|----------|---------|
| `GET /api/admin/sync` | Read the sync settings |
| `PUT /api/admin/sync` | Update them |
| `POST /api/admin/sync/trigger` | Start a sync now |

## Users

List every account, create new ones, edit display name / role / disabled / password.

![Admin users tab](../assets/screenshots/admin-users.png){ loading=lazy }

| Action | UI | API |
|---|---|---|
| List users | See the table | `GET /api/admin/users` |
| Create | Fill the form | `POST /api/admin/users` |
| Edit | Click **Edit** on a row (inline row opens) | `PATCH /api/admin/users/{id}` |
| Reset password | Same inline row | (body `{"password":"…"}`) |
| Force-disable 2FA | Click **Disable** next to the 2FA pill (with confirm) | `POST /api/admin/users/{id}/2fa/disable` |
| Sign out everywhere | Click **Logout** on a row | `POST /api/admin/users/{id}/logout` |
| Delete | Click **Delete** (with confirm) | `DELETE /api/admin/users/{id}` |

### Constraints

- **Username ≥ 2 chars**, **password ≥ 8 chars** (validated on create + edit).
- **Cannot delete the last admin** — the server refuses so nobody can lock themselves out.
- **Role** must be one of `read`, `write`, `admin`. The role hierarchy is `read ⊂ write ⊂ admin`.
- **Disabled** users keep their tokens but get a `403 user disabled` on every request.
- **Display name** is purely cosmetic; defaults to the username.

### Bulk sign-out

`POST /api/admin/users/{id}/logout` revokes **every** bearer token for that user. Useful when a device is lost.

## Adding users outside the UI

Same data, same endpoints. From the host:

```bash
# Interactive (asks for password on stdin)
scripts/create-admin.sh mom

# Non-interactive (read password from env)
ADMIN_PASSWORD=mysecret scripts/create-admin.sh mom

# Inline with display name
scripts/create-admin.sh kid --display-name "Kid"
```

The first admin can also be created with `docker compose exec app python main.py --create-admin <username>`.

## Resetting a forgotten password

```bash
docker compose exec app python main.py --reset-password mom
```

You'll be prompted for a new password on stdin (or set `ADMIN_PASSWORD=...` first). All that user's existing tokens are revoked automatically.

## Recovering a lost authenticator (2FA)

If a user loses their authenticator app (or the only admin is locked out), 2FA can be stripped from the CLI — no code needed:

```bash
docker compose exec app python main.py --disable-2fa mom
```

This clears the TOTP secret, turns 2FA off, and revokes any half-finished pending login, so the user can sign in with just their password and re-enroll from the account menu (click your username, bottom-left → **Enable 2FA**). The same recovery is available to an admin through the UI (Admin → users → *Disable 2FA*).

---

**Next:** [Status & diagnostics](status.md) covers the bottom status bar and the `?` overlay.
