"""Entry point: serves the FastAPI app (and optionally the indexer threads).

Phase 1 of issue #4: by default this process only serves uvicorn. The
indexing pipeline now runs in a separate `indexer` container (see
`indexer_main.py`) so the API event loop isn't preempted by face detection.

Set `RUN_INDEXER=1` to keep the legacy in-process indexer behaviour — useful
as a fallback while the new container is being rolled out, and for local
single-process dev setups.

Also handles one-shot admin commands used at first-time setup:
  --create-admin  : create the first user (role=admin) interactively
  --reset-password: reset an existing user's password (admin recovery)
"""
from __future__ import annotations

import argparse
import getpass
import logging
import os
import sqlite3
import sys

import uvicorn

import store
from api import app  # noqa: F401  (registers FastAPI routes; also runs init)
from auth import MAX_PASSWORD_BYTES, hash_password, password_too_long

_PROBE_PATHS = frozenset({"/api/status", "/api/health", "/healthz"})


class QuietProbeFilter(logging.Filter):
    """Drop uvicorn access lines for successful health/status probes.

    The compose healthcheck and the UI footer hit /api/status every few
    seconds; on a live install they were most of the app's log volume and
    buried the requests worth reading. Failures are still logged.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple) or len(args) < 5:
            return True
        _client, method, path, _version, status = args[:5]
        return not (
            method in ("GET", "HEAD")
            and str(path).split("?", 1)[0] in _PROBE_PATHS
            and isinstance(status, int)
            and status < 400
        )


logging.getLogger("uvicorn.access").addFilter(QuietProbeFilter())


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)


def _env_bool(key: str, default: bool) -> bool:
    return os.environ.get(key, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _ensure_schema() -> None:
    """Create the tables this version adds: the app may start before the upgraded indexer does."""
    try:
        store.init_db()
    except sqlite3.OperationalError as exc:
        logging.getLogger(__name__).warning("schema check skipped, the indexer will do it: %s", exc)


def _uvicorn_workers() -> int:
    """Number of uvicorn workers to run.

    In-process indexer mode (RUN_INDEXER=1) is always single-process so its
    threads and the server share one process. Otherwise the count comes from
    UVICORN_WORKERS (default 2) — kept low because each worker lazily loads
    its own CLIP session (~838 MB RSS).
    """
    if _env_bool("RUN_INDEXER", False):
        return 1
    return int(os.environ.get("UVICORN_WORKERS", "2"))


def _create_admin(username: str, display_name: str | None) -> int:
    store.init_db()
    if store.get_user_by_username(username) is not None:
        print(f"user '{username}' already exists", file=sys.stderr)
        return 2
    pw = os.environ.get("ADMIN_PASSWORD") or getpass.getpass("password: ")
    if len(pw) < 8:
        print("password must be at least 8 characters", file=sys.stderr)
        return 2
    if password_too_long(pw):
        print(f"password must be at most {MAX_PASSWORD_BYTES} bytes", file=sys.stderr)
        return 2
    user_id = store.create_user(
        username=username,
        password_hash=hash_password(pw),
        role="admin",
        display_name=display_name or username,
    )
    # One-time: copy any pre-existing photos.favorited=1 rows into the new
    # admin's per-user favorites so no stars are lost on upgrade.
    backfilled = store.backfill_legacy_favorites(user_id)
    print(f"admin user '{username}' created (id={user_id})")
    if backfilled:
        print(f"backfilled {backfilled} legacy favorite(s) into this user's favorites")
    return 0


def _reset_password(username: str) -> int:
    store.init_db()
    row = store.get_user_by_username(username)
    if row is None:
        print(f"user '{username}' not found", file=sys.stderr)
        return 2
    pw = os.environ.get("ADMIN_PASSWORD") or getpass.getpass("new password: ")
    if len(pw) < 8:
        print("password must be at least 8 characters", file=sys.stderr)
        return 2
    if password_too_long(pw):
        print(f"password must be at most {MAX_PASSWORD_BYTES} bytes", file=sys.stderr)
        return 2
    store.update_user(row["id"], password_hash=hash_password(pw))
    n = store.revoke_all_tokens(row["id"])
    print(f"password reset for '{username}'; {n} active session(s) revoked")
    return 0


def _disable_2fa(username: str) -> int:
    """One-shot recovery: strip 2FA from a user so they can log in again.

    Use when the authenticator app is lost and the user (or the only admin)
    is locked out. Mirrors the admin API force-disable path: clears the TOTP
    secret, flips totp_enabled off, and revokes any half-finished pending
    2FA login tokens.
    """
    store.init_db()
    row = store.get_user_by_username(username)
    if row is None:
        print(f"user '{username}' not found", file=sys.stderr)
        return 2
    store.set_totp_secret(row["id"], None)
    store.set_totp_enabled(row["id"], False)
    n = store.revoke_pending_2fa_for_user(row["id"])
    print(f"2FA disabled for '{username}'; {n} pending login(s) revoked")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="proton-faces")
    parser.add_argument(
        "--backfill-gps",
        action="store_true",
        help="One-shot: attach GPS/place data from a legacy local Takeout export (PHOTOS_DIR), then exit.",
    )
    parser.add_argument(
        "--backfill-gps-exif",
        action="store_true",
        help="One-shot: re-download photos without GPS and read coordinates from their EXIF, then exit.",
    )
    parser.add_argument(
        "--gps-media-type",
        default=None,
        metavar="PREFIX",
        help="With --backfill-gps-exif: only sweep media types with this prefix (e.g. image/heic).",
    )
    parser.add_argument(
        "--gps-limit",
        type=int,
        default=0,
        help="With --backfill-gps-exif: cap the number of photos processed (0 = unlimited).",
    )
    parser.add_argument(
        "--rebuild-cache",
        action="store_true",
        help="With --backfill-gps: ignore the sha1->GPS cache and rehash the local Takeout export.",
    )
    parser.add_argument(
        "--create-admin",
        nargs="?",
        const="__prompt__",
        default=None,
        metavar="USERNAME",
        help="One-shot: create an admin user (prompts for username/password).",
    )
    parser.add_argument(
        "--display-name",
        default=None,
        help="With --create-admin: set the user's display name (defaults to username).",
    )
    parser.add_argument(
        "--reset-password",
        default=None,
        metavar="USERNAME",
        help="One-shot: reset an existing user's password.",
    )
    parser.add_argument(
        "--disable-2fa",
        default=None,
        metavar="USERNAME",
        help="One-shot: strip 2FA from a user (recovery when the authenticator is lost).",
    )
    args = parser.parse_args()

    if args.create_admin is not None:
        username = args.create_admin
        if username == "__prompt__":
            username = input("username: ").strip()
        sys.exit(_create_admin(username, args.display_name))

    if args.reset_password is not None:
        sys.exit(_reset_password(args.reset_password))

    if args.disable_2fa is not None:
        sys.exit(_disable_2fa(args.disable_2fa))

    if args.backfill_gps:
        from indexer import backfill_gps, enrich_places
        matched = backfill_gps(rebuild_cache=args.rebuild_cache)
        logging.getLogger(__name__).info("GPS backfill done: %d photos matched", matched)
        enriched = enrich_places()
        logging.getLogger(__name__).info("GPS place enrichment done: %d photos", enriched)
        return

    if args.backfill_gps_exif:
        from indexer import backfill_gps_exif, enrich_places
        matched = backfill_gps_exif(media_type=args.gps_media_type, limit=args.gps_limit)
        logging.getLogger(__name__).info("GPS EXIF backfill done: %d photos matched", matched)
        enriched = enrich_places()
        logging.getLogger(__name__).info("GPS place enrichment done: %d photos", enriched)
        return

    # Fail closed before spawning workers: signed binary URLs need an explicit
    # SIGNING_SECRET outside DEMO_MODE. Raising here beats a fleet of workers
    # serving intermittent 401/500s on /thumb /full /cover /crop.
    _share_demo_signing_secret()
    from auth import require_signing_secret
    require_signing_secret()

    _ensure_schema()

    # DEMO_MODE: auto-create a default `demo` admin on first run so the login
    # screen is reachable without any one-shot script.
    if _env_bool("DEMO_MODE", False):
        try:
            from demo import ensure_default_admin

            ensure_default_admin()
        except Exception as exc:  # pragma: no cover
            logging.getLogger(__name__).warning("DEMO_MODE admin bootstrap failed: %s", exc)

    if _env_bool("RUN_INDEXER", False):
        logging.getLogger(__name__).info(
            "RUN_INDEXER=1: starting in-process indexer alongside uvicorn"
        )
        import telemetry
        from indexer import start
        # workers is forced to 1 here, so the lifespan's setup() finds this provider.
        telemetry.setup(telemetry.APP_SERVICE)
        start()
    else:
        logging.getLogger(__name__).info(
            "RUN_INDEXER unset: serving API only; indexer runs in its own container"
        )

    # Start the admin's auto-backup daemon (schedule read from admin_config.json).
    from admin import start_backup_worker
    from config import settings
    start_backup_worker()
    # Pre-generate people cover crops so the People page serves plain files
    # instead of on-demand PIL encodes (runs in the parent process only).
    from api import start_crop_prewarm_worker
    start_crop_prewarm_worker()
    # Janitor: purge expired auth tokens every hour so the SQLite index
    # doesn't bloat with stale rows. store.purge_expired_tokens exists but
    # was never called on a schedule (issue #N — pre-fix, revoked + expired
    # tokens accumulated forever).
    _start_token_janitor()
    # Run several uvicorn workers so a slow request (e.g. similar_faces,
    # cover-crop generation, /api/status) no longer blocks every other
    # page navigation. The legacy in-process indexer mode stays single-
    # process to keep its threads and the server in the same process.
    # Worker count is env-configurable (UVICORN_WORKERS, default 2): each
    # worker lazily loads its own CLIP session (~838 MB RSS) plus a matrix
    # cache, so the count is the dominant term in the `app` container's
    # memory footprint (see config.Settings.uvicorn_workers).
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=settings.port,
        log_level="info",
        workers=_uvicorn_workers(),
        # Never advertise the server software; nothing depends on it.
        server_header=False,
        **_proxy_kwargs(settings.trusted_proxy_ips),
    )


def _proxy_kwargs(trusted: str) -> dict:
    """uvicorn proxy-header settings derived from TRUSTED_PROXY_IPS.

    Unset → uvicorn's default (trust loopback only). Set → trust the listed
    IPs/CIDRs so `request.client.host` is the real client behind the proxy
    and the login rate limiter keys on it instead of on the proxy.
    """
    if not trusted:
        return {}
    return {"proxy_headers": True, "forwarded_allow_ips": trusted}


def _share_demo_signing_secret() -> None:
    """DEMO_MODE without SIGNING_SECRET: mint one per boot in the parent.

    uvicorn workers are separate processes; a per-process ephemeral secret
    (auth._signing_secret's fallback) would make signed URLs minted by one
    worker fail on another. Generating it here, before the workers fork,
    puts a single value in the environment they all inherit — so the demo
    compose no longer needs a hard-coded, public signing secret.
    """
    if os.environ.get("SIGNING_SECRET", "").strip() or not _env_bool("DEMO_MODE", False):
        return
    import secrets

    os.environ["SIGNING_SECRET"] = secrets.token_hex(32)
    logging.getLogger(__name__).warning(
        "SIGNING_SECRET not set; DEMO_MODE minted a per-boot secret shared by all workers"
    )


def _start_token_janitor() -> None:
    """Daemon thread that calls store.purge_expired_tokens() every hour."""
    import threading
    import time as _time

    def _loop() -> None:
        from store import purge_expired_tokens
        log = logging.getLogger("token-janitor")
        while True:
            try:
                removed = purge_expired_tokens()
                if removed:
                    log.info("purged %d expired auth tokens", removed)
            except Exception:
                log.exception("token janitor iteration failed")
            for _ in range(360):  # 1h = 3600s / 10s tick
                _time.sleep(10)

    t = threading.Thread(target=_loop, name="token-janitor", daemon=True)
    t.start()
    logging.getLogger(__name__).info("token janitor started (interval=1h)")


if __name__ == "__main__":
    main()
