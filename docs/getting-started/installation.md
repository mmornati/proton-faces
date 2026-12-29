# Installation

Proton Faces ships as a Docker Compose stack of three services: `proton-bridge`, `indexer`, and `app`. You can also run it as a single process for local development or run the demo without any Proton account.

## Pick a mode

<div class="pf-cards" markdown>

<div class="pf-card" markdown>
### Docker Compose (recommended)
Three containers, isolated processes, ML on dedicated cores, single `docker compose up` to start.
</div>

<div class="pf-card" markdown>
### [Demo mode](demo-mode.md)
No Proton account and no session file. Try the app on a fixture of freely licensed photos.
</div>

<div class="pf-card" markdown>
### Single process
Set `RUN_INDEXER=1` on the `app` container to run the recognition pipeline in-process. Handy for debugging or low-resource boxes.
</div>

<div class="pf-card" markdown>
### ‍💻 Local dev (Python)
Install requirements, run `python main.py`. See [reference/configuration.md](../reference/configuration.md) for the env vars you need.
</div>

</div>

## Docker Compose (production layout)

### 1. Get a Proton session file

First-time user? Install the [Proton Drive CLI](https://proton.me/download/drive/cli), run `proton-drive auth login` once (browser-based, ~2 minutes), then export the session:

```bash
scripts/export-session.sh    # writes credentials/auth-session.json (chmod 600)
```

Already have the CLI session in `pass`? The one-liner works too:

```bash
pass show ch.proton.drive/drive-sdk-cli/auth-session > credentials/auth-session.json
```

See the [Session file guide](session-export.md) for the full recipe, including the macOS Keychain variant, the Windows Credential Manager, and the most secure option — the SDK's GPG-encrypted `pass` store (`PROTON_DRIVE_CREDENTIALS_STORE=pass`).

!!! warning "Keep this file private"
    `auth-session.json` contains your account tokens. It is mounted **into the bridge container only** (issue #32) — the indexer and the internet-facing `app` container have no path to it, so a vulnerability in one of them cannot leak your session. The mount is writable because the SDK rewrites the file on token refresh; see [Session file](session-export.md) for the full layout. The file should never be committed to git (the repo's `.gitignore` already excludes `credentials/`).

### 2. Configure

```bash
cp .env.example .env
# Three secrets are required; compose refuses to start without them.
for v in BRIDGE_TOKEN INDEXER_TOKEN SIGNING_SECRET; do
  echo "$v=$(openssl rand -hex 32)" >> .env
done
# Inside the containers DATA_DIR is always /data.
# To persist data on a specific host disk, set the compose-level mount:
# DATA_MOUNT=/srv/proton-faces/data
```

`BRIDGE_TOKEN`, `INDEXER_TOKEN` and `SIGNING_SECRET` have no default; `docker compose up` fails
until all three are set.

!!! note "Not every variable in `.env` reaches the containers"
    `compose.yml` has no `env_file`: a service only sees the variables its `environment:` block
    names. Several documented tunables are not in that list and need a `compose.override.yml`.
    See [Configuration → Where to set things](../reference/configuration.md#where-to-set-things).

### 3. Start

```bash
docker compose up -d
```

Then open **http://localhost:8080** and sign in with the admin account you created with:

```bash
ADMIN_PASSWORD=changeme scripts/create-admin.sh admin
```

Prebuilt images are published to the GitHub Container Registry, so `docker compose up` pulls them — no building on the server. `compose.yml` has no `build:` keys; to run your own build, build `app/Dockerfile` and `bridge/Dockerfile` yourself and point the `image:` lines at the result from a `compose.override.yml`.

### 4. Watch the indexer catch up

```bash
docker compose logs -f indexer
```

You'll see lines like:

```
INFO indexer: sync: 1234 remote, 87 new, 0 gone
INFO indexer: processed pic-...: 2 faces, clip=ok
INFO indexer: cluster: 5 clusters from 23 faces
```

The web UI becomes useful right away as results stream in.

## Single-process layout (fallback)

```bash
echo "RUN_INDEXER=1" >> .env
docker compose up -d
```

This collapses the indexer into the `app` container. Same UI, same API. Slightly worse latency on small boxes (face detection preempts the API event loop), but fewer moving parts.

## Local Python install

For hacking on the code itself:

```bash
cd app
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# Bake or download the ML models into ./data/models (see Dockerfile for the steps)
DATA_DIR=./data MODELS_DIR=./data/models python src/main.py
```

Open http://localhost:8080.

## Volumes

| Path | Purpose | Persist by default? |
|---|---|---|
| `data` (named volume) | Thumbnails, face crops, SQLite index, vector files, backups, the full-res image cache and the bridge's SDK cache | Yes |
| `credentials/` | Your Proton session file, mounted into the bridge only. The mount is writable: the SDK rewrites the file when it refreshes tokens | You manage |
| `bridge-gnupg`, `bridge-pass-store` (named volumes) | GPG keyring and `pass` store, used only with `PROTON_DRIVE_CREDENTIALS_STORE=pass` | Yes |

To persist the data volume on a specific host disk, set `DATA_MOUNT` in `.env`:

```bash
DATA_MOUNT=/srv/proton-faces/data
```

The directory must be writable by UID 1000 (the user all containers run as).

> **Running the image directly (`docker run`).** The images do **not** declare a `VOLUME`, so
> when you run them outside compose you must mount the data directory yourself, e.g.
> `-v proton-faces-data:/data`. Compose does this automatically (it mounts
> `${DATA_MOUNT:-data}:/data` on every service); the note only matters for manual `docker run`
> experiments, where an unmounted `/data` writes to the container's ephemeral filesystem and
> is lost when the container is removed.

## Updating

```bash
docker compose pull
docker compose up -d
```

The data volume is preserved across updates. The schema migrates automatically on `init_db()`.

### Image tags

Images are published to GHCR only after the full test suite has passed on the commit they are built from.

| Tag | What it points to | Moves when |
|---|---|---|
| `:latest` | The highest stable release (`vX.Y.Z`). Default in `compose.yml`. | A new highest release is cut (a patch on an older line does not move it). |
| `:X.Y.Z` | One release, e.g. `:1.6.0`. | Never. |
| `:X.Y` | The newest patch of that minor line, e.g. `:1.6`. | A new `X.Y.*` release. |
| `:edge` | The tested head of `main`: newest fixes, not yet in a release. | Every merge to `main` whose tests pass. |
| `:sha-<7>` | One exact commit, e.g. `:sha-605b34a`. | Never. |

Pre-releases (`vX.Y.Z-rc.N`) publish `:X.Y.Z-rc.N` and `:sha-<7>` only. Every image carries the OCI labels `org.opencontainers.image.revision` (the built commit), `org.opencontainers.image.version` and `org.opencontainers.image.created`:

```bash
docker image inspect ghcr.io/mmornati/proton-faces-app:edge \
  --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}'
```

To track `main` (e.g. a nightly auto-update), replace `:latest` with `:edge` on every `image:` line of `compose.yml`.

### Pinning images to a version or digest

`docker compose pull` always fetches whatever `:latest` (or `:edge`) currently points to. For a supply-chain-conscious deployment you can pin to an immutable reference instead:

- **Versioned tag** — every `vX.Y.Z` release publishes `ghcr.io/mmornati/proton-faces-{bridge,app}:X.Y.Z` (no `v` prefix). Pin a release:

  ```yaml
  image: ghcr.io/mmornati/proton-faces-app:1.2.3
  ```

- **Digest pin** — the strongest guarantee: the image is identified by its content hash, so a compromised or broken publish can never be pulled silently. Resolve the digest of a known-good tag, then pin it:

  ```bash
  docker buildx imagetools inspect ghcr.io/mmornati/proton-faces-app:1.2.3
  ```

  ```yaml
  image: ghcr.io/mmornati/proton-faces-app@sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08
  ```

  With a digest pin, `docker compose pull` only updates when the digest itself changes — bump it deliberately when you want to upgrade.

## Releases

Releases are cut from git tags, and only from a commit whose [Test workflow](https://github.com/mmornati/proton-faces/actions/workflows/test.yml) run on `main` succeeded — the [release workflow](https://github.com/mmornati/proton-faces/actions/workflows/release.yml) refuses anything else.

The usual way: run the **Release** workflow from the Actions tab on `main` and enter the version (e.g. `1.2.3`). It tags the current `main` commit, builds and pushes the versioned images (it calls the [publish workflow](https://github.com/mmornati/proton-faces/actions/workflows/publish.yml) directly, since a tag pushed by a workflow triggers no other workflow), then creates a GitHub Release whose notes list every merged PR since the previous tag plus a full changelog diff.

Pushing a tag by hand also works:

```bash
git tag v1.2.3
git push origin v1.2.3
```

The publish workflow then builds the images on the tag push (after re-running the tests) and the release workflow writes the release.

To rebuild the images of an existing tag (e.g. a release whose images are missing), run the **publish** workflow from the Actions tab with that tag as input.

Each release links the matching images, e.g. `ghcr.io/mmornati/proton-faces-app:1.2.3`. The images are the release artifacts — there are no binary assets attached to the release itself. Deploy a specific release by pinning `compose.yml` as shown above, or track the newest release with `docker compose pull && docker compose up -d`.

## Uninstalling

```bash
docker compose down            # stop containers, keep the data volume
docker compose down --volumes  # also wipe the data volume
```

`down --volumes` removes the index, thumbnails and caches, and the `bridge-gnupg` / `bridge-pass-store` volumes. With the default `unsafe_file` store the session file is a bind mount (`credentials/auth-session.json`) and survives; delete it yourself to log the bridge out. With the `pass` store the session lives in those two volumes and is removed with them.

---

**Next:** the [Quickstart](quickstart.md) walks you through your first search.
