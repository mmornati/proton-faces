# Demo mode

Proton Faces ships with a **demo mode** that lets you explore the app without a Proton account or a session file. The bridge container is not needed; in its place, an in-process `DemoBridge` serves a curated fixture of freely licensed photos.

<div class="pf-banner" markdown>
**Use demo mode** to evaluate proton-faces, demo the project to others, write end-to-end tests against the API, or just play with the UI without touching your real library.
</div>

## Quick start

```bash
cp .env.example .env
# Three secrets are required; compose refuses to start without them.
for v in BRIDGE_TOKEN INDEXER_TOKEN SIGNING_SECRET; do
  echo "$v=$(openssl rand -hex 32)" >> .env
done
docker compose --profile demo up -d indexer-demo app-demo
```

Two things differ from a bare `docker compose --profile demo up -d`:

- **The secrets are still needed.** Compose resolves every `${VAR:?}` in `compose.yml`, including those of the production services, before it starts anything. The demo services themselves ignore `BRIDGE_TOKEN`.
- **Name the two demo services.** A profile adds services, it does not remove the others: without the names, `proton-bridge`, `indexer` and `app` start too, and `app` and `app-demo` both publish host port 8080.

The demo keeps its index, thumbnails and its `demo` admin account in its own volume, `demo-data` (`DEMO_DATA_MOUNT`), separate from the production `data` volume. Demo photos and the publicly known demo password therefore never end up in a real library, even if both sets of services are started.

Open **http://localhost:8080** and sign in with:

- username: `demo`
- password: `proton-faces`

The two containers (`indexer-demo` and `app-demo`) come up with `DEMO_MODE=1`, never contact a bridge, and load the bundled fixture.

Override the password:

```bash
DEMO_ADMIN_PASSWORD=mysecret docker compose --profile demo up -d indexer-demo app-demo
```

## What you get

The fixture is a small but **representative** library:

| | Count | Source |
|---|---|---|
| Faces | 72 | Wikimedia Commons portraits (CC0, CC BY or CC BY-SA, per file) |
| Scenes / objects | 50 | picsum.photos (Unsplash License) |
| **Total photos** | **122** | |
| Distinct people clusters | ~8 | HDBSCAN over face embeddings |
| Cities with markers on the map | 10 | Lille, Paris, Barcelona, Rome, Berlin, Amsterdam, NYC, Tokyo, Lisbon, Edinburgh |
| Albums | 4 | *Summer 2024*, *Trips*, *Portraits*, *Objects & Scenes* |
| Duplicate pairs | 2 | for the Duplicates view |

Every demo photo has a real sha1 hash, real capture time, and the right media type — the same code paths that run on real Proton photos run on these.

## What changes in demo mode

| Path | Real mode | Demo mode |
|---|---|---|
| `proton-bridge` container | Runs and talks to Proton | Not used; not started when you name the two demo services |
| `bridge_client.get_bridge()` | HTTP client to bridge | Returns `DemoBridge` |
| Timeline / nodes / albums | Fetched from Proton's API | Served from `app/src/demo_assets/fixture.json` |
| Thumbnails | Downloaded from Proton | Generated locally from `photos/<uid>.jpg` |
| GPS / place names | From each photo's own EXIF | Injected from the fixture |
| Multi-user auth | Manual `--create-admin` | Default `demo` admin auto-created on first boot |
| Binary media endpoints (`/thumb`, `/full`, `/cover`, `/crop`) | Secure by default (bearer token or signed URL) | World-readable — the profile sets `DEMO_ALLOW_PUBLIC_THUMBS=1` so static `<img>` tags work without JS |
| Admin area (`/api/admin/*`) + self-service password / 2FA | Same as real mode | 404 — the profile sets `DEMO_DISABLE_ADMIN_AREA=1`, and `DEMO_MODE=1` turns hardening on, which also closes the user-management and backup routes (see [Configuration](../reference/configuration.md#demo-flags)). Shared-credential holders can't reconfigure the demo or change the shared password |
| Everything else (CLIP, faces, clustering, search) | Same | Same |

The ML pipeline — InsightFace, CLIP, HDBSCAN — runs **exactly** as it does in real mode. The only thing that's different is where the photo bytes come from.

## How it's wired

- `app/src/demo.py` defines a `DemoBridge` class that mirrors the surface of the real `BridgeClient`.
- `app/src/bridge_client.py::get_bridge()` returns `DemoBridge` when `DEMO_MODE=1` is set.
- The `demo` compose profile adds two services (`indexer-demo` and `app-demo`) with `DEMO_MODE=1`. Neither depends on `proton-bridge`.

You can read the source: [`app/src/demo.py`](https://github.com/mmornati/proton-faces/blob/main/app/src/demo.py).

## Refreshing the fixture

The fixture is committed to the repo under `app/src/demo_assets/`. The scenes come from `scripts/fetch-demo-assets.py` (picsum.photos) and the face portraits from `scripts/rebuild-faces-from-commons.py` (Wikimedia Commons), which replaced the original randomuser.me portraits.

!!! warning "`fetch-demo-assets.py` alone does not reproduce the committed fixture"
    That script still downloads 32 randomuser.me portraits. Run on its own, it produces the old 82-photo set, not the 122 photos in the repo. `rebuild-faces-from-commons.py` then swaps the faces, but it reads a curated selection from `/tmp/all_faces/` and `/tmp/selection.json` that is not in the repo (see the script's docstring).

To wipe the demo volume and start over (`down --volumes` removes **every** volume of the project, the production `data` volume included — on a machine that also holds a real library, run `docker volume rm proton-faces_demo-data` instead):

```bash
docker compose --profile demo down --volumes
docker compose --profile demo up -d indexer-demo app-demo
```

## Using demo mode with your own code

Demo mode is also a convenient way to run automated UI tests against a real proton-faces instance. The capture script in `scripts/capture_screenshots.py` uses it as a target:

```bash
BASE_URL=http://localhost:8080 DEMO_USERNAME=demo DEMO_PASSWORD=proton-faces \
    python scripts/capture_screenshots.py
```

For API scripting, see the [REST API reference](../reference/api.md).

## Limitations

- The fixture photos are **JPEGs only** — no HEIC, no videos. The HEIC + video fallback path in the fullres loop is not exercised by demo mode.
- All photos are ~512px max-side thumbnails on disk (the "full-resolution" view returns the same bytes).
- Album membership is curated, not real Proton albums.
- No EXIF data besides GPS is populated.

These don't affect the UI behavior — every view in the docs site works against demo mode.

## Credits

Every photo in the fixture is free to use, but not all are CC0: the Commons portraits are CC0, CC BY or CC BY-SA and carry attribution requirements. See [`app/src/demo_assets/CREDITS.md`](https://github.com/mmornati/proton-faces/blob/main/app/src/demo_assets/CREDITS.md) for the full per-photo attribution.
