"""Local multi-user authentication.

Proton does not publish an OAuth/OIDC provider for third-party services, so
this app implements its own (small) identity layer: family-member accounts
(username + bcrypt password) stored in the same SQLite index as the photos.
The Proton credentials stay where they always were — inside the bridge
container — and the single Proton session still drives the library. This
module just makes sure the web UI is gated to the humans allowed to use it.

Tokens are opaque random strings stored in ``auth_tokens`` and presented by
the client as ``Authorization: Bearer <token>``. Access tokens live ~8 h,
refresh tokens ~30 d. On restart nothing is lost — both kinds survive in
SQLite.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

import bcrypt
import pyotp
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import Depends, HTTPException, Request, status

import store
from config import settings

log = logging.getLogger("auth")


# Role ordering: read ⊂ write ⊂ admin. Higher roles inherit all lower-role
# permissions; a `write` user can do everything a `read` user can, plus
# editing metadata. Anything below the requested rank returns 403.
ROLE_RANK = {"read": 1, "write": 2, "admin": 3}


@dataclass
class CurrentUser:
    """The authenticated user, attached to the request via ``request.state.user``."""
    id: int
    username: str
    display_name: str
    role: str

    def has_role(self, min_role: str) -> bool:
        return ROLE_RANK.get(self.role, 0) >= ROLE_RANK.get(min_role, 0)


# --- TTL config (env-overridable, default 8h access / 30d refresh) ---------

def access_ttl() -> int:
    return int(os.environ.get("AUTH_ACCESS_TTL", "28800"))     # 8 hours


def refresh_ttl() -> int:
    return int(os.environ.get("AUTH_REFRESH_TTL", "2592000"))  # 30 days


# --- password helpers ------------------------------------------------------

# bcrypt truncates (pre-5.0) or rejects (5.0+, ValueError) any input beyond
# 72 bytes — a limit of the underlying Blowfish cipher, not a tunable. We
# reject overlong passwords at the API boundary with a clean 400 instead of
# letting bcrypt.hashpw raise ValueError and surface as a 500.
MAX_PASSWORD_BYTES = 72


def password_too_long(plain: str) -> bool:
    """True when ``plain`` exceeds bcrypt's 72-byte input limit."""
    return len(plain.encode("utf-8")) > MAX_PASSWORD_BYTES


def hash_password(plain: str) -> str:
    """Bcrypt cost 12 (~250 ms on a modern CPU — slow enough to deter brute force)."""
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("ascii")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("ascii"))
    except (ValueError, TypeError):
        return False


# Precomputed bcrypt cost-12 hash of a dummy password. The unknown-username
# login path verifies against this so it performs the same ~250 ms bcrypt work
# as a real failed attempt — a cheaper dummy (e.g. rounds=4) leaks whether a
# username exists via measurable wall-time (username enumeration).
_DUMMY_PASSWORD_HASH = "$2b$12$tZrnftPg/8ElL8NnFYB1ZuDhHAgEZNfArIC70mLxQgX9qY8MnnaAG"


# --- TOTP 2FA --------------------------------------------------------------
# Optional app-based 2FA (RFC 6238). The TOTP secret is encrypted at rest with
# AES-GCM using a key derived from SIGNING_SECRET, so a DB/backup disclosure
# does not yield usable secrets. The key derivation is deterministic (HKDF
# with a fixed info string) so all uvicorn workers and restarts agree on it.

_2FA_KEY_INFO = b"proton-faces:totp-secret:v1"
_2FA_NONCE_BYTES = 12
_2FA_TOTP_ISSUER = "proton-faces"


def _totp_root_secret() -> bytes:
    """Root material for the TOTP-secret key.

    ``TOTP_ENCRYPTION_KEY`` when set, else ``SIGNING_SECRET`` for backward
    compatibility. Keep them separate in new deployments: the signing secret
    is a URL-signing key an operator may rotate freely, but rotating the
    TOTP root makes every stored 2FA secret undecryptable — every enrolled
    user, admins included, is locked out until ``--disable-2fa``.
    """
    s = os.environ.get("TOTP_ENCRYPTION_KEY", "").strip()
    if s:
        return s.encode("utf-8")
    return _signing_secret()


def _2fa_secret_key() -> bytes:
    """AES-256 key for TOTP secrets, derived via HKDF from the TOTP root."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=_2FA_KEY_INFO,
    )
    return hkdf.derive(_totp_root_secret())


def encrypt_totp_secret(secret_b32: str) -> str:
    """AES-GCM-encrypt a base32 TOTP secret. Returns ``nonce|ciphertext`` hex."""
    nonce = os.urandom(_2FA_NONCE_BYTES)
    ct = AESGCM(_2fa_secret_key()).encrypt(nonce, secret_b32.encode("ascii"), None)
    return (nonce + ct).hex()


def decrypt_totp_secret(secret_enc: str) -> str:
    """Decrypt a value produced by ``encrypt_totp_secret``. Raises on tamper."""
    raw = bytes.fromhex(secret_enc)
    nonce, ct = raw[:_2FA_NONCE_BYTES], raw[_2FA_NONCE_BYTES:]
    return AESGCM(_2fa_secret_key()).decrypt(nonce, ct, None).decode("ascii")


def generate_totp_secret() -> str:
    """Fresh random base32 TOTP secret (160 bits)."""
    return pyotp.random_base32()


def totp_uri(secret_b32: str, username: str) -> str:
    """otpauth:// URI for the authenticator app QR code."""
    return pyotp.TOTP(secret_b32).provisioning_uri(name=username, issuer_name=_2FA_TOTP_ISSUER)


_TOTP_STEP_SEC = 30


def match_totp_code(secret_b32: str, code: str, *, last_counter: int | None = None) -> int | None:
    """Return the TOTP counter a 6-digit code matches (±1 step), else None.

    RFC 6238 §5.2: a code must not be accepted twice. Callers persist the
    returned counter and pass it back as ``last_counter``; any code whose
    counter is at or below it is rejected even though it is still inside
    the ±1 window. That closes the ~90 s replay window a shoulder-surfed or
    phished code would otherwise have.
    """
    if not code or not code.isdigit() or len(code) != 6:
        return None
    totp = pyotp.TOTP(secret_b32)
    now = int(time.time())
    base = now // _TOTP_STEP_SEC
    for offset in (0, -1, 1):
        counter = base + offset
        if totp.verify(code, for_time=counter * _TOTP_STEP_SEC, valid_window=0):
            if last_counter is not None and counter <= last_counter:
                return None
            return counter
    return None


def verify_totp_code(secret_b32: str, code: str) -> bool:
    """Boolean form of ``match_totp_code`` without replay tracking."""
    return match_totp_code(secret_b32, code) is not None


def _2fa_pending_ttl() -> int:
    """How long a pending 2FA token lives before it must be redeemed."""
    return int(os.environ.get("AUTH_2FA_PENDING_TTL", "300"))  # 5 minutes


# Brute-force budget for the 6-digit code: wrong codes count against the
# same per-(ip, username) login budget as wrong passwords (see
# check_login_rate_limit), so the 1e6 code space cannot be walked online.


# --- FastAPI dependencies --------------------------------------------------

def _extract_token(request: Request) -> str | None:
    auth = request.headers.get("Authorization", "")
    if not auth.lower().startswith("bearer "):
        return None
    token = auth.split(None, 1)[1].strip()
    return token or None


# --- signed URLs for binary endpoints -------------------------------------
# /thumb, /full, /cover, /crop are consumed by <img>/<video>/<source> tags
# that can't attach an Authorization header. Two release modes:
#
#   1. DEMO_ALLOW_PUBLIC_THUMBS=0 (default)
#      - the suffix endpoints require either a valid bearer token OR a
#        valid short-lived signed URL (?sig=...&exp=...). Front-end
#        must call /api/sign once per page load and append ?sig=&exp=
#        to every <img src=...> URL it renders.
#
#   2. DEMO_ALLOW_PUBLIC_THUMBS=1 (explicit opt-in, demo profile)
#      - the suffix endpoints stay world-readable so a static <img> tag
#        works without any JS round-trip.
#      - signed URLs are still issued and accepted (so a deployment can
#        flip back to signed-only at any time without breaking clients).

def _env_bool(key: str, default: bool = False) -> bool:
    return os.environ.get(key, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _hardening_overrides(key: str, demo_default: bool) -> bool:
    """Resolve a demo flag, with DEMO_HARDENING_MODE as the master switch.

    An explicitly-set environment variable always wins — operators opt-in
    to public thumbs / login logs with DEMO_ALLOW_PUBLIC_THUMBS=1 /
    DEMO_LOGIN_LOGS=1 even when DEMO_HARDENING_MODE=1. When the variable is
    unset, hardening mode falls back to the SAFE value; otherwise the flag's
    own default applies.
    """
    if key in os.environ:
        return _env_bool(key, demo_default)
    from config import demo_hardening_mode  # local import: avoid cycle
    if demo_hardening_mode():
        # When hardening mode is on, force these flags to their safe values.
        if key in (
            "DEMO_ALLOW_PUBLIC_THUMBS",
            "DEMO_LOGIN_LOGS",
        ):
            return False
        if key in (
            "DEMO_DISABLE_ADMIN_USER_MANAGEMENT",
            "DEMO_DISABLE_BACKUPS",
            "DEMO_DISABLE_ADMIN_AREA",
        ):
            return True
    return demo_default


def allow_public_thumbs() -> bool:
    """True when the suffix endpoints (/thumb,/full,/cover,/crop) are world-readable.

    Default OFF: binary endpoints require a bearer token or a short-lived
    signed URL. Public demos opt in with DEMO_ALLOW_PUBLIC_THUMBS=1.
    """
    return _hardening_overrides("DEMO_ALLOW_PUBLIC_THUMBS", False)


def demo_disable_admin_user_management() -> bool:
    """True to 404 every /api/admin/users* endpoint.

    Recommended ON for public demos, where the admin credentials are shared:
    otherwise anyone holding them can mint a persistent account.
    """
    return _hardening_overrides("DEMO_DISABLE_ADMIN_USER_MANAGEMENT", False)


def demo_disable_backups() -> bool:
    """True to 404 every /api/admin/backup* endpoint.

    Backups contain a full VACUUM INTO of the SQLite index, which includes
    every user, every face embedding, every photo UID. Disable in public
    demos where the threat model allows an admin compromise.
    """
    return _hardening_overrides("DEMO_DISABLE_BACKUPS", False)


def demo_disable_admin_area() -> bool:
    """True to 404 the admin area plus self-service account routes.

    Covers every /api/admin/* route except users and backups, which have
    their own flags (demo_disable_admin_user_management, demo_disable_backups).

    Public demos share one set of credentials, so anyone holding them can
    read operational state, change the shared password, or enroll 2FA on the
    shared account. Disable the whole admin area (and the self-service
    password / 2FA routes) so a shared-credential holder can't reconfigure
    or lock out the demo.
    """
    return _hardening_overrides("DEMO_DISABLE_ADMIN_AREA", False)


def demo_login_logs() -> bool:
    """True to log demo admin credentials at WARN on first boot.

    Default OFF. The WARN line is convenient for ops but leaks the admin
    password to anyone with `docker compose logs` access. Set
    DEMO_LOGIN_LOGS=1 to opt in.
    """
    return _hardening_overrides("DEMO_LOGIN_LOGS", False)


def demo_hardening_mode() -> bool:
    """Aggregate switch — see config.demo_hardening_mode()."""
    from config import demo_hardening_mode as _dhm
    return _dhm()


def demo_mode_enabled() -> bool:
    """True when DEMO_MODE is on — see config.is_demo_mode()."""
    from config import is_demo_mode as _idm
    return _idm()


def _signing_secret() -> bytes:
    """Process-local secret used to sign short-lived URLs for binary assets.

    Production (and any non-demo run) requires an explicit SIGNING_SECRET:
    a known default would let anyone forge ``sig``/``exp``, and a per-boot
    random secret would silently break signed URLs across uvicorn workers
    and restarts. Missing secret outside DEMO_MODE fails closed (raises) so
    a misconfigured deployment surfaces at startup instead of as 500s.

    Only DEMO_MODE may fall back to a per-boot random secret — demo content
    is public by design, so URL forgery is a non-issue and restart
    invalidation is a non-issue. We still log a warning so it is never silent.
    """
    s = os.environ.get("SIGNING_SECRET", "").strip()
    if s:
        return s.encode("utf-8")
    if not demo_mode_enabled():
        raise RuntimeError(
            "SIGNING_SECRET is not set. Set it in your environment (.env) before "
            "starting the app, e.g. `openssl rand -hex 32`. Refusing to start: "
            "without an explicit secret, signed URLs could be forged and would "
            "not survive multi-worker restarts."
        )
    if not hasattr(_signing_secret, "_ephemeral"):
        import secrets
        _signing_secret._ephemeral = secrets.token_bytes(32)  # type: ignore[attr-defined]
        log.warning(
            "SIGNING_SECRET not set; DEMO_MODE using a per-boot ephemeral secret. "
            "Set SIGNING_SECRET in a non-demo deployment so signed URLs survive "
            "restarts."
        )
    return _signing_secret._ephemeral  # type: ignore[attr-defined]


def require_signing_secret() -> None:
    """Fail fast at startup if the signing secret is unavailable.

    Raises ``RuntimeError`` unless ``SIGNING_SECRET`` is set, or DEMO_MODE is
    on (where an ephemeral per-boot secret is acceptable). Bound as a FastAPI
    startup hook and called from ``main.py`` so misconfiguration stops the
    process before it binds a socket.
    """
    _signing_secret()


def make_signed_token(path: str, ttl_seconds: int = 300) -> tuple[str, int]:
    """Return (sig, exp) for a path. Path is the URL path WITHOUT query string.

    ``exp`` is quantized UP to the next hour boundary (but never earlier than
    ``now + ttl_seconds``). Because the binary endpoints are cached with
    ``Cache-Control: private, max-age=31536000, immutable``, the old
    ``now + ttl`` formula produced a fresh ``?sig=&exp=`` pair on every page
    load and browsers re-downloaded every thumbnail. Hour-quantized expiry
    keeps the URL byte-identical for the rest of the current hour, so those
    immutable headers actually get used.

    Validity semantics: a URL minted right after an hour boundary lives until
    the next boundary (~1 h); one minted near the boundary lives ``ttl``
    seconds longer than it (the floor). Signed URLs are therefore shareable
    for up to ~1 h — same risk class as the old 5-minute TTL for a
    self-hosted app, and documented in SECURITY_HARDENING.md.
    """
    now = int(time.time())
    exp = max(now + ttl_seconds, (now // 3600 + 1) * 3600)
    sig = hmac.new(_signing_secret(), _signed_message(path, exp), hashlib.sha256).hexdigest()
    return sig, exp


def _signed_message(path: str, exp: int) -> bytes:
    """What a signed URL's MAC covers: the path, its expiry and the epoch.

    The epoch (``store.sign_epoch``) never appears in the URL. It lets the
    server revoke every outstanding signed URL when a user is disabled,
    deleted, changes password or has all sessions revoked — before this a
    signed link kept working until its hour ran out. Epoch 0 (never bumped)
    signs exactly the pre-epoch message, so URLs minted before an upgrade
    stay valid.
    """
    epoch = store.sign_epoch()
    return (f"{path}|{exp}|{epoch}" if epoch else f"{path}|{exp}").encode("utf-8")


def verify_signed_token(path: str, sig: str | None, exp: int | None) -> bool:
    """Constant-time check of a (sig, exp) pair against path."""
    if not sig or not exp:
        return False
    if exp < int(time.time()):
        return False
    try:
        message = _signed_message(path, exp)
    except store.SignEpochUnavailable:
        # Cannot tell whether this URL was revoked: refuse it. The caller
        # falls back to bearer auth.
        log.warning("signed URL refused: revocation epoch unavailable")
        return False
    expected = hmac.new(_signing_secret(), message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


# Paths that don't require authentication. Used by `require_user` to short-circuit
# before enforcing the bearer-token check, since FastAPI's route-level
# `dependencies=[]` doesn't override app-level ones.
_AUTH_FREE_PATHS = frozenset({
    "/api/auth/login",
    "/api/auth/refresh",
    "/api/auth/2fa/verify",
    "/api/auth/limits",
    "/api/health",
    "/api/status",
})

# Path-segment suffixes for routes that return binary responses (image/video
# bytes) consumed by <img>/<video>/<source> tags. Those browser primitives
# can't attach an Authorization header, so in demo mode (or when
# DEMO_ALLOW_PUBLIC_THUMBS=1 is explicitly set) the tail endpoints are
# world-readable. By default they require a bearer token or a short-lived
# signed URL issued by /api/sign.
_AUTH_FREE_BINARY_SUFFIXES = frozenset({
    "/thumb",
    "/full",
    "/cover",
    "/crop",
})


def _is_auth_free(path: str, method: str = "GET") -> bool:
    if path in _AUTH_FREE_PATHS:
        return True
    # The binary-suffix exemption is only for read methods — <img>/<video>
    # tags (GET/HEAD) can't attach an Authorization header. Mutating requests
    # (POST/PUT/PATCH/DELETE) that happen to share a suffix (e.g.
    # POST /api/people/{id}/cover) must always authenticate.
    if method not in ("GET", "HEAD"):
        return False
    if not allow_public_thumbs():
        # In prod mode, the binary endpoints are NOT auth-free; they require
        # either a bearer token (handled by the route) or a valid signed URL
        # (validated by the route via verify_signed_token).
        return False
    # Demo mode (or explicitly opted-in): the binary endpoints stay world-readable
    # so static <img> tags work without JS.
    return any(path.endswith(s) for s in _AUTH_FREE_BINARY_SUFFIXES)


def signed_or_token(request: Request) -> CurrentUser | None:
    """Allow access to a binary endpoint if EITHER a valid bearer token OR a
    valid signed URL (?sig=&exp=) is presented.

    Used by the /thumb /full /cover /crop routes so they can be locked down in
    prod (DEMO_ALLOW_PUBLIC_THUMBS=0) while staying consumable by <img> tags via
    short-lived signed URLs issued by /api/sign.
    """
    sig = request.query_params.get("sig")
    exp_raw = request.query_params.get("exp")
    exp = int(exp_raw) if exp_raw and exp_raw.isdigit() else None
    if sig and verify_signed_token(request.url.path, sig, exp):
        return None  # Auth-free access via signed URL.
    # Fall back to bearer-token auth.
    return require_user(request)


def require_user(request: Request) -> CurrentUser | None:
    """Resolve the bearer token to a CurrentUser; raise 401 otherwise.

    Auth-free paths (`/api/auth/*`, `/api/health`, `/api/status`, plus the
    binary `/thumb`, `/full`, `/cover`, `/crop` tail endpoints when public
    thumbs are enabled, DEMO_ALLOW_PUBLIC_THUMBS=1) short-circuit and return
    None — those routes don't need a user. All other routes receive a
    fully-populated CurrentUser or raise 401.

    In prod mode (DEMO_ALLOW_PUBLIC_THUMBS=0), the binary endpoints are NOT
    auth-free: the global dep runs the bearer check here, but a valid signed
    URL (?sig=&exp=) lets `signed_or_token` short-circuit per-route. To make
    the bearer check here not 401 spuriously when only a signed URL is
    presented, we treat the binary endpoints as still "soft auth-free" at this
    layer — the per-route dependency enforces either signed URL or bearer.
    """
    if _is_auth_free(request.url.path, request.method):
        return None
    # In prod mode the binary endpoints also need a guard: either a valid
    # signed URL OR a bearer token. Short-circuit here when a valid signed
    # URL is presented; otherwise fall through to the bearer-token check.
    if request.method in ("GET", "HEAD") and not allow_public_thumbs() and any(
        request.url.path.endswith(s) for s in _AUTH_FREE_BINARY_SUFFIXES
    ):
        sig = request.query_params.get("sig")
        exp_raw = request.query_params.get("exp")
        exp = int(exp_raw) if exp_raw and exp_raw.isdigit() else None
        if sig and verify_signed_token(request.url.path, sig, exp):
            return None
    token = _extract_token(request)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    row = store.lookup_token(token)
    if row is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token")
    if row["disabled"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="user disabled")
    if row["expires_at"] < __import__("time").time():
        store.revoke_token(token)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="token expired")
    if row["kind"] != "access":
        # Refresh tokens are not accepted on regular API routes — they only
        # work at /api/auth/refresh.
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="access token required")
    user = CurrentUser(
        id=row["user_id"],
        username=row["username"],
        display_name=row["display_name"] or row["username"],
        role=row["role"],
    )
    request.state.user = user
    return user


def require_role(min_role: str):
    """Build a dependency that enforces ``min_role`` (read|write|admin)."""
    if min_role not in ROLE_RANK:
        raise ValueError(f"unknown role: {min_role}")

    def _dep(user: CurrentUser | None = Depends(require_user)) -> CurrentUser:
        if user is None:
            # Public endpoint — should never reach here (only auth-free
            # paths skip the check), but keep the error clean if a future
            # refactor moves things around.
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="authentication required")
        if not user.has_role(min_role):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"requires role >= {min_role}",
            )
        return user

    _dep.__name__ = f"require_role_{min_role}"
    return _dep


# --- login / refresh / logout (called from api.py) ------------------------

@dataclass
class _LoginAttempt:
    failures: int = 0
    lockout_count: int = 0
    locked_until: float = 0.0
    first_failure_at: float = 0.0


@dataclass
class _IpBudget:
    failures: int = 0
    window_start: float = 0.0


# In-memory per-worker login rate limiter (issue #33). Two layers:
#
#   1. (ip, username) — 5 failures lock that pair with exponential backoff.
#      Stops online guessing of one account's password.
#   2. ip alone — _IP_MAX_FAILURES failures inside _IP_WINDOW_SEC 429 every
#      login from that source regardless of username. Layer 1 alone let an
#      attacker rotate usernames for an unlimited number of free bcrypt-12
#      evaluations (~250 ms CPU each) — a no-credential CPU exhaustion.
#
# The dicts are a per-worker cache; every change is written through to the
# login_limits table, and checks re-read it, so all workers share one budget
# and a restart does not wipe a lockout. If the table is unavailable (e.g. a
# database that predates it) the limiter keeps working per worker in memory.
# Note that behind a
# reverse proxy the ip is the proxy's unless TRUSTED_PROXY_IPS is set (see
# main.py) — layer 2 then throttles everyone behind that proxy together, so
# its budget is deliberately generous.
_LOGIN_MAX_FAILURES = 5
_LOGIN_LOCKOUT_SEC = 900
# Ceiling on the exponential lockout. Uncapped, five requests per round kept
# doubling a victim's lock (15 min, 30 min, ... days) for free.
_LOGIN_LOCKOUT_MAX_SEC = 3600
_LOGIN_FAILURE_WINDOW_SEC = 900
_LOGIN_MAX_ENTRIES = 10_000
_IP_MAX_FAILURES = 30
_IP_WINDOW_SEC = 900
_login_attempts: dict[tuple[str, str], _LoginAttempt] = {}
_ip_attempts: dict[str, _IpBudget] = {}

# Bound how many bcrypt verifications run at once per worker. Sync routes
# run on Starlette's threadpool (40 threads by default), so without a gate a
# burst of logins pins every core for the duration of the burst and starves
# every other request. Excess callers wait briefly, then get a 503 with
# Retry-After instead of queueing indefinitely.
_BCRYPT_MAX_CONCURRENT = max(1, int(os.environ.get("AUTH_MAX_CONCURRENT_LOGINS", "4")))
_BCRYPT_WAIT_SEC = 10.0
_bcrypt_gate = threading.BoundedSemaphore(_BCRYPT_MAX_CONCURRENT)


@contextmanager
def _password_check_gate():
    if not _bcrypt_gate.acquire(timeout=_BCRYPT_WAIT_SEC):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="login temporarily unavailable, retry shortly",
            headers={"Retry-After": "5"},
        )
    try:
        yield
    finally:
        _bcrypt_gate.release()


def _login_key(ip: str | None, username: str) -> tuple[str, str]:
    return (ip or "unknown", username)


def _prune_login_attempts() -> None:
    """Bound the maps without erasing live failure counters.

    Only entries that are neither locked nor inside their failure window are
    dropped. Evicting every not-yet-locked entry (the previous behaviour)
    let an attacker reset a target's 4-of-5 counter by flooding the map
    with junk usernames. If the map is still oversized after that (every
    entry is live), the oldest entries go — a bounded map beats an
    unbounded one even at the cost of a few reset counters.
    """
    now = time.time()
    if len(_login_attempts) > _LOGIN_MAX_ENTRIES:
        for key in [
            k for k, v in _login_attempts.items()
            if v.locked_until <= now and v.first_failure_at + _LOGIN_FAILURE_WINDOW_SEC <= now
        ]:
            _login_attempts.pop(key, None)
        if len(_login_attempts) > _LOGIN_MAX_ENTRIES:
            # Evict the least-progressed entries first (fewest failures,
            # then oldest): a junk-username flood consists of 1-failure
            # entries, so a real target's 4-of-5 counter survives it.
            for key, _ in sorted(
                _login_attempts.items(), key=lambda kv: (kv[1].failures, kv[1].first_failure_at)
            )[: len(_login_attempts) - _LOGIN_MAX_ENTRIES]:
                _login_attempts.pop(key, None)
    if len(_ip_attempts) > _LOGIN_MAX_ENTRIES:
        for key in [k for k, v in _ip_attempts.items() if v.window_start + _IP_WINDOW_SEC <= now]:
            _ip_attempts.pop(key, None)


def _pair_db_key(ip: str | None, username: str) -> str:
    return f"{ip or 'unknown'}\n{username}"


_SHARED_DOWN = object()
_SHARED_PRUNE_EVERY_SEC = 60
_shared_pruned_at = 0.0


def _shared_call(fn, *args):
    try:
        return fn(*args)
    except sqlite3.Error as exc:
        log.debug("login limiter: shared state unavailable (%s); using memory", exc)
        return _SHARED_DOWN


def _load_shared(ip: str | None, username: str) -> None:
    """Refresh this worker's view of the (ip, username) and ip entries."""
    row = _shared_call(store.login_limit_get, "pair", _pair_db_key(ip, username))
    if row is None:  # another worker reset it (successful login) or it never existed
        _login_attempts.pop(_login_key(ip, username), None)
    elif row is not _SHARED_DOWN:
        _login_attempts[_login_key(ip, username)] = _LoginAttempt(
            failures=row["failures"], lockout_count=row["lockout_count"],
            locked_until=row["locked_until"], first_failure_at=row["first_at"],
        )
    row = _shared_call(store.login_limit_get, "ip", ip or "unknown")
    if row is None:
        _ip_attempts.pop(ip or "unknown", None)
    elif row is not _SHARED_DOWN:
        _ip_attempts[ip or "unknown"] = _IpBudget(failures=row["failures"], window_start=row["first_at"])


def _save_shared(ip: str | None, username: str) -> None:
    attempt = _login_attempts.get(_login_key(ip, username))
    if attempt is not None:
        _shared_call(store.login_limit_put, "pair", _pair_db_key(ip, username), attempt.failures,
                     attempt.lockout_count, attempt.locked_until, attempt.first_failure_at)
    budget = _ip_attempts.get(ip or "unknown")
    if budget is not None:
        _shared_call(store.login_limit_put, "ip", ip or "unknown", budget.failures, 0, 0.0, budget.window_start)
    global _shared_pruned_at
    now = time.time()
    if now - _shared_pruned_at >= _SHARED_PRUNE_EVERY_SEC:
        _shared_pruned_at = now
        _shared_call(store.login_limit_prune, now, max(_LOGIN_FAILURE_WINDOW_SEC, _IP_WINDOW_SEC))


def _too_many_attempts(retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="too many failed login attempts",
        headers={"Retry-After": str(max(1, retry_after))},
    )


def check_login_rate_limit(ip: str | None, username: str) -> None:
    """Raise 429 if (ip, username) is locked out or the ip's budget is spent.

    The response body is deliberately neutral — it must not reveal whether
    the IP or the username triggered the lockout.
    """
    _prune_login_attempts()
    now = time.time()
    _load_shared(ip, username)
    attempt = _login_attempts.get(_login_key(ip, username))
    if attempt is not None and attempt.locked_until > now:
        raise _too_many_attempts(int(attempt.locked_until - now) + 1)
    budget = _ip_attempts.get(ip or "unknown")
    if budget is not None:
        if budget.window_start + _IP_WINDOW_SEC <= now:
            _ip_attempts.pop(ip or "unknown", None)
            _shared_call(store.login_limit_delete, "ip", ip or "unknown")
        elif budget.failures >= _IP_MAX_FAILURES:
            raise _too_many_attempts(int(budget.window_start + _IP_WINDOW_SEC - now) + 1)


def record_login_failure(ip: str | None, username: str) -> None:
    """Increment the failure counters; lock out once a budget is exhausted."""
    now = time.time()
    key = _login_key(ip, username)
    _load_shared(ip, username)
    attempt = _login_attempts.get(key)
    if attempt is None:
        if len(_login_attempts) >= _LOGIN_MAX_ENTRIES:
            _prune_login_attempts()
        attempt = _login_attempts.setdefault(key, _LoginAttempt())
    if attempt.failures == 0:
        attempt.first_failure_at = now
    attempt.failures += 1
    if attempt.failures >= _LOGIN_MAX_FAILURES:
        backoff = min(_LOGIN_LOCKOUT_MAX_SEC, _LOGIN_LOCKOUT_SEC * (2 ** min(attempt.lockout_count, 8)))
        attempt.locked_until = now + backoff
        attempt.lockout_count += 1
        attempt.failures = 0
        if demo_login_logs():
            log.warning("login lockout for user=%r ip=%r for %ds", username, ip, backoff)
    budget = _ip_attempts.get(ip or "unknown")
    if budget is None or budget.window_start + _IP_WINDOW_SEC <= now:
        budget = _IpBudget(window_start=now)
        _ip_attempts[ip or "unknown"] = budget
    budget.failures += 1
    _save_shared(ip, username)


# Re-authentication inside a session (password change, 2FA enable/disable).
# Keyed by user id: the caller already holds a token, so the question is how
# many guesses that token buys. Without a budget a stolen 8-hour access token
# could walk the password or the 6-digit TOTP space online.
_REAUTH_MAX_FAILURES = 5
_REAUTH_WINDOW_SEC = 900
_reauth_attempts: dict[int, _IpBudget] = {}


def check_reauth_allowed(user_id: int) -> None:
    """Raise 429 once a user has spent their re-authentication budget."""
    now = time.time()
    budget = _reauth_attempts.get(user_id)
    if budget is None:
        return
    if budget.window_start + _REAUTH_WINDOW_SEC <= now:
        _reauth_attempts.pop(user_id, None)
    elif budget.failures >= _REAUTH_MAX_FAILURES:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="too many failed attempts",
            headers={"Retry-After": str(int(budget.window_start + _REAUTH_WINDOW_SEC - now) + 1)},
        )


def record_reauth_failure(user_id: int) -> None:
    now = time.time()
    budget = _reauth_attempts.get(user_id)
    if budget is None or budget.window_start + _REAUTH_WINDOW_SEC <= now:
        budget = _IpBudget(window_start=now)
        _reauth_attempts[user_id] = budget
    budget.failures += 1


def reauth_password_ok(user_id: int, username: str, password: object) -> bool:
    """Check the current password for a signed-in user, throttled and gated."""
    check_reauth_allowed(user_id)
    if not isinstance(password, str) or not password:
        return False
    row = store.get_user_by_username(username)
    with _password_check_gate():
        ok = row is not None and verify_password(password, row["password_hash"])
    if not ok:
        record_reauth_failure(user_id)
    return ok


def _is_trusted_proxy(host: str | None) -> bool:
    """Whether *host* falls inside TRUSTED_PROXY_IPS (IPs, CIDRs or ``*``)."""
    trusted = settings.trusted_proxy_ips
    if not trusted or not host:
        return False
    entries = [e.strip() for e in trusted.split(",")]
    if "*" in entries:
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    for entry in entries:
        try:
            if addr in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


def client_ip(request) -> str | None:
    """The address the login limiter keys on.

    The peer uvicorn reports (which honours ``TRUSTED_PROXY_IPS``), unless
    ``CLIENT_IP_HEADER`` is set AND that peer is itself a trusted proxy: then
    the header (e.g. ``CF-Connecting-IP``) names the real client. A request
    that did not come through a trusted hop cannot pick its own limiter key
    by sending the header.
    """
    peer = request.client.host if request.client else None
    header = settings.client_ip_header
    if header and _is_trusted_proxy(peer):
        value = (request.headers.get(header) or "").strip()
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            pass
    return peer


def record_login_success(ip: str | None, username: str) -> None:
    """Successful logins don't count toward the budget; reset the entry."""
    _login_attempts.pop(_login_key(ip, username), None)
    _shared_call(store.login_limit_delete, "pair", _pair_db_key(ip, username))


def login(username: str, password: str, *, user_agent: str | None = None,
           ip: str | None = None) -> tuple[str | None, str | None, CurrentUser, bool, str | None]:
    """Verify credentials; return (access, refresh, user, needs_2fa, pending_token).

    When the user has 2FA enabled, ``access``/``refresh`` are None and a
    short-lived ``pending_token`` is returned instead — the caller must then
    call ``verify_2fa`` with the 6-digit code to obtain the real token pair.

    On bad credentials: raises 401 (caller decides the response shape).
    On lockout: raises 429 with a Retry-After header.
    """
    check_login_rate_limit(ip, username)
    row = store.get_user_by_username(username)
    with _password_check_gate():
        ok = row is not None and not row["disabled"] and verify_password(password, row["password_hash"])
        # Same cost-12 bcrypt work as a real failed attempt, so unknown-username
        # logins can't be told apart from wrong-password logins by wall-time.
        if row is None:
            verify_password("probe", _DUMMY_PASSWORD_HASH)
    if not ok:
        record_login_failure(ip, username)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid credentials")
    if row["totp_enabled"]:
        # The login is NOT complete yet — the 2FA code is still to come. Do
        # not reset the failure counter here: a wrong code in verify_2fa must
        # accumulate against the same budget as a wrong password, and a fresh
        # pending token (from re-login) must not wipe prior 2FA failures.
        pending = store.create_pending_2fa(row["id"], _2fa_pending_ttl())
        return None, None, _user_from_row(row), True, pending
    record_login_success(ip, username)
    family = store.new_token_family()
    access = store.issue_token(row["id"], "access", access_ttl(),
                                user_agent=user_agent, ip=ip, family=family)
    refresh = store.issue_token(row["id"], "refresh", refresh_ttl(),
                                 user_agent=user_agent, ip=ip, family=family)
    store.touch_last_login(row["id"])
    return access, refresh, _user_from_row(row), False, None


def _user_from_row(row) -> CurrentUser:
    return CurrentUser(id=row["id"], username=row["username"],
                       display_name=row["display_name"] or row["username"],
                       role=row["role"])


def verify_2fa(pending_token: str, code: str, *, user_agent: str | None = None,
               ip: str | None = None) -> tuple[str, str, CurrentUser]:
    """Redeem a pending 2FA token + TOTP code for a real (access, refresh) pair.

    The pending token is single-use: it is consumed on the first attempt,
    whether the code is right or wrong, so a stolen token can't be replayed.
    Wrong codes count against the same per-(ip, username) login budget as the
    password step.
    """
    row = store.consume_pending_2fa(pending_token)
    if row is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid or expired 2FA session")
    if row["expires_at"] < time.time():
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="2FA session expired")
    user_row = store.get_user_by_id(row["user_id"])
    if user_row is None or user_row["disabled"]:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid or expired 2FA session")
    username = user_row["username"]
    check_login_rate_limit(ip, username)
    secret_enc = store.get_totp_secret(user_row["id"])
    if not user_row["totp_enabled"] or not secret_enc:
        # 2FA was disabled between the two steps — treat as a fresh login.
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="2FA not enabled")
    try:
        secret_b32 = decrypt_totp_secret(secret_enc)
    except Exception:
        # Tampered ciphertext (e.g. SIGNING_SECRET changed) — fail closed.
        log.error("failed to decrypt TOTP secret for user_id=%r", user_row["id"])
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid or expired 2FA session")
    counter = match_totp_code(secret_b32, code, last_counter=store.get_totp_last_counter(user_row["id"]))
    if counter is None:
        record_login_failure(ip, username)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid 2FA code")
    store.set_totp_last_counter(user_row["id"], counter)
    record_login_success(ip, username)
    family = store.new_token_family()
    access = store.issue_token(user_row["id"], "access", access_ttl(),
                                user_agent=user_agent, ip=ip, family=family)
    refresh = store.issue_token(user_row["id"], "refresh", refresh_ttl(),
                                 user_agent=user_agent, ip=ip, family=family)
    store.touch_last_login(user_row["id"])
    return access, refresh, _user_from_row(user_row)


_REFRESH_REUSE_GRACE_SEC = 10


def refresh(refresh_token: str, *, user_agent: str | None = None,
            ip: str | None = None) -> tuple[str, str, CurrentUser]:
    """Mint a new (access, refresh) pair, **rotating** the refresh token.

    Security rationale (P-02 from the live pen test, 2026-09-01):
    the previous implementation let the same refresh token mint new
    access tokens indefinitely until expiry. That meant a stolen
    refresh token worked for the full 30-day TTL. With rotation, every
    successful /api/auth/refresh call revokes the old refresh token and
    mints a new one. If a stolen refresh token is used by the attacker,
    the legitimate user's next refresh call sees "invalid refresh token"
    and is forced to re-login — surfacing the theft.

    Reuse detection: a rotated token is flagged, not deleted. Presenting it
    again is always refused, and outside a short grace window it also revokes
    every token of that login (its "family"), so a thief's rotated-forward
    session dies instead of living on. The grace window only keeps two tabs
    that refresh at the same moment from ending each other's login.
    """
    row = store.lookup_token(refresh_token)
    if row is None or row["kind"] != "refresh" or row["disabled"]:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid refresh token")
    now = time.time()
    if row["expires_at"] < now:
        store.revoke_token(refresh_token)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="refresh expired")
    family = row["family"]
    if row["rotated_at"] is not None:
        # This token was already exchanged once. It never works again (F-11).
        if now - row["rotated_at"] > _REFRESH_REUSE_GRACE_SEC:
            # Replay of a retired token: either the holder of a stolen copy,
            # or the real user after a thief rotated it. The two cannot be
            # told apart, so the whole login is ended.
            revoked = store.revoke_token_family(family, refresh_token)
            log.warning("refresh token reuse for user_id=%s: revoked %d token(s) of that login",
                        row["user_id"], revoked)
        # Inside the grace window it is most likely two tabs sharing the
        # cookie that refreshed at the same moment: refuse this one, but do
        # not log the other tab out.
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid refresh token")
    if not family:
        # Token issued before families existed: start one now. It is also
        # stamped on the retired row, so a replay of this token later
        # revokes everything minted from it.
        family = store.new_token_family()
    # ROTATE: retire the old refresh token (kept, flagged) before minting a
    # new pair in the same family. The update is the atomic claim: when two
    # requests race with the same token, only one gets to mint.
    if not store.mark_token_rotated(refresh_token, family):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid refresh token")
    access = store.issue_token(row["user_id"], "access", access_ttl(),
                                user_agent=user_agent, ip=ip, family=family)
    new_refresh = store.issue_token(row["user_id"], "refresh", refresh_ttl(),
                                     user_agent=user_agent, ip=ip, family=family)
    user = CurrentUser(id=row["user_id"], username=row["username"],
                       display_name=row["display_name"] or row["username"],
                       role=row["role"])
    return access, new_refresh, user
