"""Environment configuration for proton-faces."""
from __future__ import annotations

import logging
import os
from pathlib import Path


def _env_bool(key: str, default: bool) -> bool:
    return os.environ.get(key, str(default)).strip().lower() in ("1", "true", "yes", "on")


def is_demo_mode() -> bool:
    """True when DEMO_MODE is enabled — see demo.py."""
    return _env_bool("DEMO_MODE", False)


def demo_hardening_mode() -> bool:
    """Aggregate switch for public-demo safety.

    When DEMO_HARDENING_MODE=1 (or implied by DEMO_MODE in a public-deploy
    context), flip every "safe for public demo" flag to its safe value:

      DEMO_ALLOW_PUBLIC_THUMBS=0       (require signed URLs for /thumb /full /cover /crop)
      DEMO_DISABLE_BACKUPS=1           (404 /api/admin/backup*)
      DEMO_DISABLE_ADMIN_USER_MANAGEMENT=1  (404 /api/admin/users*)
      DEMO_DISABLE_ADMIN_AREA=1        (404 the rest of /api/admin/* + password/2FA)
      DEMO_LOGIN_LOGS=0                (don't log demo admin password source)

    Individual flags still take precedence — set them explicitly to override.
    """
    if _env_bool("DEMO_HARDENING_MODE", False):
        return True
    # Demo mode is always hardened: DEMO_HARDENING_MODE=0 does not turn it
    # off. Relax one flag at a time by setting that flag explicitly.
    return is_demo_mode()


class Settings:
    def __init__(self) -> None:
        self.data_dir = Path(os.environ.get("DATA_DIR", "./data")).resolve()
        self.photos_dir = os.environ.get("PHOTOS_DIR", "")  # legacy Takeout export (deprecated)
        self.bridge_url = os.environ.get("BRIDGE_URL", "http://proton-bridge:8090")
        self.bridge_token = os.environ.get("BRIDGE_TOKEN", "")
        self.port = int(os.environ.get("PORT", "8080"))
        self.sync_interval = int(os.environ.get("SYNC_INTERVAL", "300"))
        self.sync_limit = int(os.environ.get("SYNC_LIMIT", "0"))  # 0 = all photos
        # Whether the sync loop runs at all. When disabled, no auto-sync or
        # auto full-scan runs; a manual "Sync now" admin trigger still works.
        self.sync_enabled = _env_bool("SYNC_ENABLED", True)
        # How many of the most-recent timeline entries the cheap tip check
        # fetches each tick to detect new uploads without a full scan.
        self.sync_tip_size = int(os.environ.get("SYNC_TIP_SIZE", "10"))
        # How often (seconds) the full scan runs, which is the only path that
        # reconciles deletions. 0 = never automatically (manual trigger only).
        self.full_scan_interval = int(os.environ.get("FULL_SCAN_INTERVAL", "21600"))
        # Deletion safety: a full scan refuses to stage deletions (and returns
        # early) if the remote listing is smaller than (1 - threshold) of the
        # local active count, treating that as a truncated timeline listing.
        self.sync_deletion_threshold = float(os.environ.get("SYNC_DELETION_THRESHOLD", "0.10"))
        self.workers = int(os.environ.get("WORKERS", "2"))
        # CLIP micro-batching in the indexer (issue #98): how many CLIP
        # vectors one ONNX session.run computes when the pending queue is
        # deep. With intra_op=1 CPU inference, batch>1 reuses per-core work
        # and raises indexer throughput; shallow queues fall back to batch=1
        # so interactive reclaims stay low-latency.
        self.clip_batch_size = int(os.environ.get("CLIP_BATCH_SIZE", "4"))
        # Pending-queue depth at which workers switch from batch=1 to
        # CLIP_BATCH_SIZE micro-batching. The queue is in-memory and only
        # reliably deep during a bulk download backlog, which is exactly when
        # the batch wins.
        self.clip_batch_queue_depth = int(os.environ.get("CLIP_BATCH_QUEUE_DEPTH", "8"))
        # Seconds the indexer may sit with no photo to process before it
        # releases its ONNX sessions (CLIP image encoder + InsightFace,
        # several hundred MB). They reload on the next photo, which then
        # takes a few seconds longer. 0 keeps them loaded forever.
        self.model_idle_unload_sec = int(os.environ.get("MODEL_IDLE_UNLOAD_SEC", "900"))
        # WebP encoder effort for thumbnails/video posters. 6 (Pillow default)
        # is the slowest; 4 is near-identical size at a fraction of the CPU
        # (issue #101).
        self.webp_method = int(os.environ.get("WEBP_METHOD", "4"))
        # How many uvicorn workers serve the API. Each worker lazily loads its
        # own CLIP ONNX session (~838 MB RSS measured) + a per-worker matrix
        # cache, so the count is the dominant term in the `app` container's
        # memory footprint. Default 2 keeps the total under the 6 GiB default
        # mem_limit; raising it multiplies CLIP memory accordingly. In-process
        # indexer mode (RUN_INDEXER=1) always stays single-process.
        self.uvicorn_workers = int(os.environ.get("UVICORN_WORKERS", "2"))
        # Pre-load the CLIP + InsightFace sessions in each uvicorn worker at
        # startup (api lifespan hook) instead of lazily on the first user
        # request. Models are baked into the image; the warm-up just forces the
        # per-process session/weight load + ONNX graph init so the first
        # /api/search and /api/search/face don't pay a multi-second load.
        # Set to 0 to defer loading to the first request (tests and CLI use 0).
        self.warm_models = _env_bool("WARM_MODELS", True)
        self.cluster_interval = int(os.environ.get("CLUSTER_INTERVAL", "1800"))
        self.cluster_max_faces = int(os.environ.get("CLUSTER_MAX_FACES", "5000"))
        self.gps_interval = int(os.environ.get("GPS_INTERVAL", "21600"))  # 6h
        # How often (seconds) the albums sync runs a full rescan of the photos
        # table as a repair pass. The incremental path (issue #95) flags only
        # changed albums between rescans, so this bounds how long out-of-band
        # edits (raw SQL, pre-upgrade rows) can skew album counts.
        self.albums_full_rescan_sec = int(os.environ.get("ALBUM_FULL_RESCAN_SEC", "21600"))
        self.face_sim_threshold = float(os.environ.get("FACE_SIM_THRESHOLD", "0.45"))
        self.min_cluster_size = int(os.environ.get("MIN_CLUSTER_SIZE", "3"))
        self.log_level = os.environ.get("LOG_LEVEL", "INFO")
        # HDBSCAN min_samples. Default 1 makes every face a cluster core and
        # produces many spurious 2-face "people"; 2 suppresses the worst noise
        # while still clustering every distinct person. Affects only NEW
        # clusters; existing people rows are untouched.
        self.min_samples = int(os.environ.get("MIN_SAMPLES", "2"))
        # Grace cycles for the pending_removal → deleted promotion. A uid must
        # be missing from `timeline_ids()` for this many consecutive sync polls
        # before being marked deleted. Prevents false deletions when Proton
        # returns a stale/partial listing during an incident (e.g. the Aug 27
        # Frankfurt cooling failure + Sep 1 partial outage).
        self.grace_cycles = int(os.environ.get("PROTON_SYNC_GRACE_CYCLES", "2"))
        # How long a `status='full'` row can sit before being re-queued for
        # full-res download. Helps unstuck videos left stranded by a bridge
        # outage (e.g. the 2,286 videos left in `full` on Sep 1).
        self.fullres_retry_after_sec = int(os.environ.get("FULLRES_RETRY_AFTER_SEC", "600"))
        # Per-uid backoff after a failed full-res attempt. The fullres loop
        # skips a uid it tried recently instead of hammering the bridge with
        # the same stuck video every few minutes (which saturates the SDK's
        # download queue and starves interactive full-res requests).
        self.fullres_backoff_sec = int(os.environ.get("FULLRES_BACKOFF_SEC", "900"))
        # Pause between successful full-res downloads. The full-res loop drains
        # a backlog (e.g. videos stranded in `full`) by downloading each file in
        # full, which saturates a home connection when run back-to-back (NAT-table
        # exhaustion shows up as cloudflared QUIC timeouts). A fixed gap between
        # items bounds sustained throughput while still making progress.
        self.fullres_drain_interval_sec = int(os.environ.get("FULLRES_DRAIN_INTERVAL_SEC", "15"))
        # Age (seconds) at which the on-disk Proton SDK cache is considered
        # "stale" by the admin check. Stale alone isn't actionable — a busy
        # bridge may not touch its caches for a while. The check only
        # flags when cache age > this AND /full is also failing, which
        # matches the getFileDownloader-waitForCondition2 hang signature
        # seen after the Aug 27 Frankfurt outage + Sep 1 partial outage.
        # Default 6h.
        self.bridge_cache_stale_sec = int(os.environ.get("BRIDGE_CACHE_STALE_SEC", "21600"))

        # Internal-only endpoint that the `indexer` container exposes on
        # 127.0.0.1 so the `app` container can read its live runtime state
        # (last_sync, live queue depth, thread liveness). Defaults to the
        # compose-network DNS name `indexer` on port 8091; can be overridden
        # for local single-process dev (`http://127.0.0.1:8091`).
        self.indexer_status_port = int(os.environ.get("INDEXER_STATUS_PORT", "8091"))
        self.indexer_status_url = os.environ.get(
            "INDEXER_STATUS_URL", f"http://indexer:{self.indexer_status_port}"
        )
        # Shared secret the `app` container sends in `X-Indexer-Token` when
        # proxying /status, /trigger-sync and /sync-config to the indexer
        # (issue #42). Must be the same value as the indexer's env var;
        # compose injects both from a single `INDEXER_TOKEN` host var so
        # they cannot drift. Empty in tests (the test fixture sets it
        # explicitly on the indexer side; the app proxy reads it on every
        # call so monkeypatch.setattr takes effect without a reload).
        self.indexer_token = os.environ.get("INDEXER_TOKEN", "")

        # Read-only token for monitoring: opens the health and count fields of
        # GET /api/status and nothing else (no route accepts it as a login).
        # Empty (default) = off. Shorter than 32 characters = ignored.
        self.status_token = os.environ.get("STATUS_TOKEN", "").strip()
        if self.status_token and len(self.status_token) < 32:
            logging.getLogger("config").warning(
                "STATUS_TOKEN ignored: it must be at least 32 characters (openssl rand -hex 32)")
            self.status_token = ""

        # FP-1: set the `Secure` flag on the HttpOnly refresh-token cookie.
        # Default OFF so local `http://` testing and the demo work out of the
        # box; production deployments behind TLS should set AUTH_COOKIE_SECURE=1
        # (the `app` compose service does). A `Secure` cookie is only sent over
        # HTTPS, so flipping it on against a plain-http install would silently
        # break refresh.
        self.auth_cookie_secure = _env_bool("AUTH_COOKIE_SECURE", False)

        # Reverse-proxy addresses whose X-Forwarded-For / X-Forwarded-Proto
        # headers uvicorn may trust (comma-separated IPs/CIDRs, or "*").
        # Empty (default) keeps uvicorn's loopback-only default, so
        # request.client.host is the socket peer — behind Traefik that is
        # the proxy container, which collapses the login rate limiter's
        # per-IP key onto one address. Set it to the proxy's network (e.g.
        # 172.18.0.0/16) so the real client IP reaches the limiter.
        self.trusted_proxy_ips = os.environ.get("TRUSTED_PROXY_IPS", "").strip()
        # Header carrying the real client IP when a CDN/tunnel sits in front
        # of the reverse proxy (e.g. CF-Connecting-IP behind Cloudflare, where
        # the proxy's X-Forwarded-For is the tunnel container). Only the login
        # rate limiter uses it, and only for requests whose peer is inside
        # TRUSTED_PROXY_IPS, so a client that bypasses the proxy chain cannot
        # pick its own limiter key by sending the header.
        self.client_ip_header = os.environ.get("CLIENT_IP_HEADER", "").strip()
        # Ceiling on any non-multipart request body (JSON routes). The face
        # search upload is exempt and bounded by FACE_SEARCH_MAX_UPLOAD_BYTES.
        self.max_json_body_bytes = int(os.environ.get("MAX_JSON_BODY_BYTES", str(256 * 1024)))
        # Threads the API runs sync routes on (anyio default 40). Each thread
        # holds its own SQLite connection and page cache.
        self.api_threadpool_size = max(2, int(os.environ.get("API_THREADPOOL_SIZE", "16")))
        # OpenTelemetry metrics stay off unless an OTLP/HTTP endpoint is set. The
        # SDK reads the other OTEL_* variables itself (see telemetry.py).
        self.otel_endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
        self.otel_sdk_disabled = _env_bool("OTEL_SDK_DISABLED", False)
        # Disk budget (MB) for full-resolution images kept after a first /full
        # fetch (data/fullcache, least recently served evicted first). 0 turns
        # the cache off and every /full goes back to Proton.
        self.full_cache_max_mb = max(0, int(os.environ.get("FULL_CACHE_MAX_MB", "2048")))

        # Derived paths
        self.work_dir = self.data_dir / "work"
        self.thumb_dir = self.data_dir / "thumbs"
        self.crops_dir = self.data_dir / "crops"
        self.full_cache_dir = self.data_dir / "fullcache"
        self.backup_dir = self.data_dir / "_backups"
        self.models_dir = Path(os.environ.get("MODELS_DIR", str(self.data_dir / "models"))).resolve()
        self.db_path = self.data_dir / "index.sqlite3"

        for d in (self.data_dir, self.work_dir, self.thumb_dir, self.crops_dir, self.full_cache_dir,
                  self.backup_dir, self.models_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Image/text embedding model for text search: "clip" (OpenAI CLIP
        # ViT-B/32, the default) or "siglip2" (SigLIP 2 ViT-B/16, natively
        # multilingual and far more accurate, ~3x the CPU per photo). Each
        # model keeps its own vectors: after a switch the indexer re-embeds
        # every thumbnail in the background and search moves over once that
        # is done. Falls back to "clip" when the SigLIP 2 files are missing.
        self.search_model = os.environ.get("SEARCH_MODEL", "clip").strip().lower() or "clip"
        if self.search_model not in ("clip", "siglip2"):
            logging.getLogger("config").warning("SEARCH_MODEL=%r is unknown; using clip", self.search_model)
            self.search_model = "clip"
        if self.search_model == "siglip2" and not all(
            (self.models_dir / "siglip2" / f).is_file() for f in ("visual.onnx", "textual.onnx", "tokenizer.json")
        ):
            logging.getLogger("config").warning("SEARCH_MODEL=siglip2 but %s is incomplete; using clip",
                                                self.models_dir / "siglip2")
            self.search_model = "clip"

        # Read the text written in photos (signs, tickets, screenshots) so that
        # search finds it. The indexer reads thumbnails in the background.
        self.ocr_enabled = _env_bool("OCR_ENABLED", False)

    # Thread-safety knobs
    @property
    def thumbnails_batch(self) -> int:
        # The Proton API batches at most 30 thumbnail IDs per request.
        return 30


settings = Settings()
