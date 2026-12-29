<div align="center">

# 📸 Proton Faces

**Private, self-hosted face · object · location search for your Proton Drive Photos.**

Everything runs on your own hardware inside Docker — your photos never leave your machine, and
nothing is ever written back to Proton Drive.

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Made with FastAPI](https://img.shields.io/badge/made%20with-FastAPI-009688.svg)](https://fastapi.tiangolo.com)
[![ML: ONNX Runtime](https://img.shields.io/badge/ML-ONNX%20Runtime-000000.svg)](https://onnxruntime.ai)
[![Stack: Docker](https://img.shields.io/badge/stack-Docker-2496ED.svg)](https://www.docker.com)
[![Privacy: no telemetry](https://img.shields.io/badge/privacy-no%20telemetry-brightgreen.svg)](#privacy)

<br>

<img src="docs/assets/screencasts/mobile-browse.gif" alt="Browsing the Proton Faces mobile app" width="300" style="border-radius: 24px; border: 1px solid #333; box-shadow: 0 24px 60px rgba(0, 0, 0, 0.5);">

<br>

*Search your whole library like Google Photos — but 100% private and offline.*

</div>

---

## Why it exists

Proton Photos are **end-to-end encrypted** — so nobody but you (and your own machine) can ever
look at them. That also means *you* have to do the searching. Proton Faces turns your encrypted
photo library into a fully searchable archive — people, places, objects, free text — without
ever uploading a single byte back. The index and every ML model run on your own hardware; the
only component that ever talks to Proton is a strictly **read-only** bridge.

---

## Features

| Capability | How it works | Status |
|---|---|---|
| 👥 **People** | RetinaFace + ArcFace detect and embed every face; HDBSCAN clusters them into persons you can name | ✅ |
| 🔍 **"Who is this?"** | Drop a photo of a face → find every other photo of the same person | ✅ |
| 🏷️ **Face tagging UX** | Face-crop covers, clickable face boxes on each photo, name one face and **all look-alikes are auto-tagged** | ✅ |
| 📍 **Places** | GPS reverse-geocoding → **interactive world map** with clustered markers (Leaflet + OSM) | ✅ |
| 📝 **Free-text search** | Zero-shot CLIP — type *"dog"*, *"car"*, *"beach"*, *"Lille"* | ✅ |
| 📱 **iPhone (HEIC) photos** | Proton serves no preview → we decode the full-res file locally and generate our own thumbnail | ✅ |
| 🗺️ **Unassigned queue** | Review faces that didn't cluster yet and name them in bulk | ✅ |
| 🎥 **Videos** | Detected and indexed with a poster frame; played in the viewer, streamed from Proton | ✅ |
| 🔐 **2FA (TOTP)** | Optional per-user two-factor auth with any authenticator app | ✅ |
| 🖼️ **Person cover photos** | Pick which face-crop is the "main photo" on each People card | ✅ |
| 🔀 **Suggested merges** | Review-and-select UX for merging look-alike person clusters | ✅ |
| 📱 **Mobile & PWA** | Installable, offline-capable app shell with light/dark themes | ✅ |

---

## Quick start

### 1. Get a Proton session file

`proton-faces` authenticates with a session from the official **Proton Drive CLI** — there is no
OAuth. Install the CLI from the [Proton Drive CLI download page](https://proton.me/download/drive/cli),
sign in once, and export the session for the bridge:

```bash
proton-drive auth login
scripts/export-session.sh    # writes credentials/auth-session.json
```

> The file contains your account tokens — treat it like a password. It is mounted **only** into
> the `proton-bridge` container, and `.gitignore` already excludes `credentials/`. See the
> [session-export guide](https://mmornati.github.io/proton-faces/docs/getting-started/session-export/)
> for GPG-encrypting it at rest.

### 2. Configure

```bash
cp .env.example .env
# Three secrets are required; compose refuses to start without them.
for v in BRIDGE_TOKEN INDEXER_TOKEN SIGNING_SECRET; do
  echo "$v=$(openssl rand -hex 32)" >> .env
done
```

### 3. Start

```bash
docker compose up -d
```

Prebuilt images are published to the GitHub Container Registry, so `docker compose up` pulls
them — no building on the server. `compose.yml` has no `build:` keys; the images are built by
CI from `app/Dockerfile` and `bridge/Dockerfile`.

### 4. Create your admin account

```bash
scripts/create-admin.sh admin          # prompts for a password, or:
ADMIN_PASSWORD=... scripts/create-admin.sh admin
```

### 5. Open the app

Browse to **http://localhost:8080** and sign in. The indexer starts immediately and is fully
resumable — the web UI becomes useful right away as results stream in.

> **Three-process layout.** `docker compose up` starts three containers: `proton-bridge`,
> `indexer`, and `app`. To fall back to the legacy single-process layout (everything in `app`),
> set `RUN_INDEXER=1` in `.env`.

---

## 🛝 Try the demo

```bash
cp .env.example .env
# Three secrets are required; compose refuses to start without them.
for v in BRIDGE_TOKEN INDEXER_TOKEN SIGNING_SECRET; do
  echo "$v=$(openssl rand -hex 32)" >> .env
done
docker compose --profile demo up -d indexer-demo app-demo
```

No Proton account and no session file. Name the two demo services as shown: the profile alone
would also start the production services, which publish the same port. Sign in at
http://localhost:8080 with `demo` / `proton-faces`. The app loads a fixture of 122 freely
licensed photos (72 face portraits from Wikimedia Commons + 50 picsum scenes) — face clustering,
places and search-by-example all work against it. The admin area and the password / 2FA
settings are switched off in the demo profile. Override the password with `DEMO_ADMIN_PASSWORD=...`. See the
[demo-mode guide](https://mmornati.github.io/proton-faces/docs/getting-started/demo-mode/) for details.

---

## 🧠 Tech highlights

- **Three containers, one job each.** `proton-bridge` (Bun + Proton Drive SDK) is the *only*
  component that talks to Proton — strictly read-only. `indexer` runs the recognition pipeline
  (sync / fullres / face detection / CLIP / cluster / GPS) on its own cores. `app` serves the
  FastAPI search API and the vanilla-JS web UI on `:8080`.
- **No GPU required.** All ML runs locally on CPU: InsightFace (RetinaFace + ArcFace) for faces,
  CLIP ViT-B/32 or Google's multilingual SigLIP 2 (`SEARCH_MODEL=siglip2`, about twice as
  precise on French queries) via ONNX Runtime for free-text search, HDBSCAN for people clustering, offline
  reverse-geocoding for places.
- **SQLite is the only datastore.** The `indexer` and `app` containers share the index via WAL
  mode + a 30 s busy_timeout and per-row atomic claims — no extra coordination needed.
- **Nothing is ever written back to Proton.** A small 512px WebP thumbnail per photo is kept
  on disk. Full-resolution originals stream from Proton on demand; images you open are then
  kept in a local cache capped at 2 GB (`FULL_CACHE_MAX_MB`, `0` turns it off). Videos are
  never cached.
- **Safe by default.** Binary photo endpoints require a bearer token or signed URL, bcrypt cost
  12, refresh tokens rotate, login is rate-limited, and every container drops Linux
  capabilities.

See the [architecture](https://mmornati.github.io/proton-faces/docs/reference/architecture/) and
[security & privacy](https://mmornati.github.io/proton-faces/docs/reference/security-privacy/) docs
for the deep dive.

---

## 📚 Documentation

The full user guide is published at **[mmornati.github.io/proton-faces/docs](https://mmornati.github.io/proton-faces/docs/)** — search, people, places, admin area, REST API, architecture, every env var.

Highlights:

- [Quickstart](https://mmornati.github.io/proton-faces/docs/getting-started/quickstart/) — install to your first real search in ~10 minutes
- [Demo mode](https://mmornati.github.io/proton-faces/docs/getting-started/demo-mode/) — run the full app **with zero Proton credentials**
- [People & face tagging](https://mmornati.github.io/proton-faces/docs/user-guide/face-tagging/) — name one face, auto-tag every look-alike
- [REST API](https://mmornati.github.io/proton-faces/docs/reference/api/) — every endpoint
- [Configuration](https://mmornati.github.io/proton-faces/docs/reference/configuration/) — every environment variable
- [Security & privacy](https://mmornati.github.io/proton-faces/docs/reference/security-privacy/) — what's on disk, what's not, how auth works

The docs are rebuilt and published on every push to `main` by the [docs workflow](.github/workflows/docs.yml). To preview locally:

```bash
pip install -r requirements-docs.txt
mkdocs serve         # http://127.0.0.1:8000
```

---

## 🧭 Roadmap / ideas

- Edit album membership (albums are read-only at present)

---

## 🔒 Privacy

- **No telemetry, no cloud APIs.** The only network calls go to Proton's servers.
- All ML models run **locally** (ONNX Runtime + CLIP on CPU, no GPU required).
- The bridge is strictly **read-only** against Proton.
- Everything kept on disk lives in `DATA_DIR`: thumbnails, face crops, the index databases,
  and a capped cache of the full-resolution images you opened (`FULL_CACHE_MAX_MB`). See
  [what is stored](https://mmornati.github.io/proton-faces/docs/reference/security-privacy/).

---

## 📄 License

[MIT](LICENSE) for the code. The bundled InsightFace `buffalo_l` face models are licensed by their
authors for [non-commercial research purposes only](https://github.com/deepinsight/insightface#license).

## ⚠️ Disclaimer

This project is not affiliated with Proton AG. "Proton", "Proton Drive" and "Proton Photos" are
trademarks of their respective owners. Use at your own risk.
