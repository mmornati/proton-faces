"""HTTP client for the proton-bridge container.

When `DEMO_MODE=1` is set, `get_bridge()` returns a `DemoBridge` instance
instead — see `demo.py` for the details. The switch is transparent to callers:
the real bridge and the demo expose the same method surface.
"""
from __future__ import annotations

import json
import logging
import os
import re

import httpx

from config import settings

log = logging.getLogger("bridge_client")


class BridgeError(Exception):
    pass


# Mirror of the bridge's isValidUid: uids are opaque base64url-ish
# identifiers. Rejecting anything else before it lands in a URL path keeps
# the Python side consistent with the bridge's own validation (fix #37).
# Real Proton uids are ~177 chars ({shareId}==~--{linkId}==); the cap is a
# generous abuse ceiling, not an exact length.
_UID_RE = re.compile(r"^[A-Za-z0-9_=~-]{1,512}$")


def is_valid_uid(uid: str) -> bool:
    """Validate a uid matches the expected charset and length."""
    # fullmatch: `$` + match() would accept a trailing newline.
    return isinstance(uid, str) and bool(_UID_RE.fullmatch(uid))


def uid_invalid_reason(uid: str) -> str | None:
    """Return a human-readable reason a uid is rejected, or None if valid.

    Keeps the "why" of a rejected uid close to the regex so a future regex
    change is easier to debug (e.g. a too-long uid silently 404ing a photo).
    """
    if not isinstance(uid, str) or not uid:
        return "empty or non-string uid"
    if len(uid) > 512:
        return f"uid length {len(uid)} exceeds the {512}-char cap"
    if not re.fullmatch(r"[A-Za-z0-9_=~-]+", uid):
        bad = next((c for c in uid if not re.match(r"[A-Za-z0-9_=~-]", c)), None)
        return f"uid contains disallowed character {bad!r}"
    return None


_is_valid_uid = is_valid_uid  # alias for internal use


_THUMBNAILS_TIMEOUT_SEC = 330.0


class BridgeTransientError(BridgeError):
    """Raised when the bridge returned a transient error (429/502/503/etc.)
    that the caller should retry after a backoff rather than treating as a
    permanent failure.

    `retry_after_sec` is the wait time suggested by the upstream
    `Retry-After` header (clamped to [0, 600] seconds). 0 if the server
    didn't include a header.
    """

    def __init__(self, status_code: int, message: str, retry_after_sec: float = 0):
        super().__init__(f"{status_code} {message} (retry_after={retry_after_sec}s)")
        self.status_code = status_code
        self.retry_after_sec = retry_after_sec


def _parse_retry_after(value: str | None) -> float:
    """Parse an HTTP Retry-After header value. Returns seconds (clamped 0-600).

    Supports both delta-seconds ("120") and HTTP-date formats; the date form
    is rare in practice for Proton Drive but we handle it for completeness.
    """
    if not value:
        return 0
    try:
        sec = float(value)
    except ValueError:
        # HTTP-date form: "Wed, 21 Oct 2026 07:28:00 GMT"
        try:
            from email.utils import parsedate_to_datetime
            target = parsedate_to_datetime(value)
            if target is None:
                return 0
            import datetime as _dt
            now = _dt.datetime.now(target.tzinfo)
            sec = (target - now).total_seconds()
        except Exception:
            return 0
    return max(0.0, min(600.0, sec))


class BridgeClient:
    def __init__(self, base_url: str | None = None) -> None:
        self.base_url = (base_url or settings.bridge_url).rstrip("/")
        self._token = settings.bridge_token
        self._auth_headers: dict[str, str] = (
            {"Authorization": f"Bearer {self._token}"} if self._token else {}
        )
        self._client = httpx.Client(timeout=120.0)

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        h = dict(self._auth_headers)
        if extra:
            h.update(extra)
        return h

    def health(self) -> dict:
        # Short timeout: this backs unauthenticated status routes, and the
        # client default (120 s) would park a threadpool thread per caller
        # for as long as a stalled bridge stays silent.
        r = self._client.get(f"{self.base_url}/health", headers=self._headers(), timeout=3.0)
        r.raise_for_status()
        return r.json()

    def _ndjson_items(self, r: httpx.Response) -> list[dict]:
        items: list[dict] = []
        for line in r.iter_lines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            items.append(json.loads(line))
        return items

    def timeline(self, limit: int = 0) -> list[dict]:
        """Return the photo timeline as a list of photo nodes.

        limit > 0 restricts to the `limit` most recent photos (useful for
        incremental testing); 0 fetches everything.

        The bridge streams the response as newline-delimited JSON (one node per
        line); comment lines starting with '#' are progress/keep-alive markers
        and are skipped. We read the stream incrementally so the long fetch
        never times out on the client side either.
        """
        params = {"limit": limit} if limit > 0 else None
        with self._client.stream(
            "GET",
            f"{self.base_url}/timeline",
            params=params,
            headers=self._headers(),
            timeout=httpx.Timeout(3600.0, connect=30.0),
        ) as r:
            self._raise_transient(r)
            r.raise_for_status()
            items = self._ndjson_items(r)
        if not isinstance(items, list):
            raise BridgeError(f"timeline returned unexpected payload: {items!r}")
        return items

    def timeline_ids(self, limit: int = 0) -> list[dict]:
        """Return only {uid, captureTime} for every photo in the timeline.

        Cheap: no per-node metadata decryption, so it completes in seconds even
        on a large library. Used to diff against the local index without
        re-fetching (and re-decrypting) full metadata for every photo.

        ``limit > 0`` restricts to the `limit` most recent entries (the tip
        check); 0 fetches everything.

        The bridge appends a terminal `# done: <count>` line. We parse it and
        refuse to return the listing unless the number of uid rows matches, so
        a silently-truncated stream raises BridgeError instead of being
        mistaken for "no photos". If no `# done:` line is present (older
        bridge), verification is skipped for backward compatibility.
        """
        params = {"limit": limit} if limit > 0 else None
        items: list[dict] = []
        done_count: int | None = None
        with self._client.stream(
            "GET",
            f"{self.base_url}/timeline/ids",
            params=params,
            headers=self._headers(),
            timeout=httpx.Timeout(3600.0, connect=30.0),
        ) as r:
            self._raise_transient(r)
            r.raise_for_status()
            for line in r.iter_lines():
                line = line.strip()
                if not line:
                    continue
                if line.startswith("#"):
                    if line.startswith("# done:"):
                        try:
                            done_count = int(line.split(":", 1)[1].strip())
                        except ValueError:
                            done_count = None
                    continue
                items.append(json.loads(line))
        if done_count is not None and len(items) != done_count:
            raise BridgeError(
                f"timeline/ids truncated: got {len(items)} rows, "
                f"bridge sent done:{done_count}"
            )
        return items

    @staticmethod
    def _raise_transient(r: httpx.Response) -> None:
        """Turn a 429/502/503 into BridgeTransientError so callers back off
        instead of flagging photos as permanently failed."""
        if r.status_code in (429, 502, 503):
            retry_after = _parse_retry_after(r.headers.get("Retry-After") or r.headers.get("retry-after"))
            msg = r.headers.get("X-Error-Message", "")
            raise BridgeTransientError(r.status_code, msg or "upstream transient error", retry_after)

    def nodes(self, uids: list[str], timeout_sec: float = 3600.0) -> list[dict]:
        """Fetch full metadata for specific photo uids (NDJSON streamed).

        ``timeout_sec`` is the read deadline: the indexer's bulk sync keeps
        the hour-long default; request-path callers (photo meta) must pass a
        short one so a wedged bridge cannot pin API threads for an hour.
        """
        if not uids:
            return []
        with self._client.stream(
            "POST",
            f"{self.base_url}/nodes",
            json={"uids": uids},
            headers=self._headers(),
            timeout=httpx.Timeout(timeout_sec, connect=30.0),
        ) as r:
            self._raise_transient(r)
            r.raise_for_status()
            return self._ndjson_items(r)

    def events(self, since: str | None = None) -> dict:
        """Changes since a cursor: {eventId, refresh, changed, removed}; the current cursor when None."""
        r = self._client.get(
            f"{self.base_url}/events", params={"since": since} if since else None, headers=self._headers(),
            timeout=httpx.Timeout(300.0, connect=30.0),
        )
        self._raise_transient(r)
        r.raise_for_status()
        return r.json()

    def albums(self) -> dict:
        """Return all albums as {uid, name} pairs (plain JSON)."""
        r = self._client.get(
            f"{self.base_url}/albums",
            headers=self._headers(),
            timeout=httpx.Timeout(300.0, connect=30.0),
        )
        self._raise_transient(r)
        r.raise_for_status()
        return r.json()

    def thumbnails(self, uids: list[str]) -> dict:
        """Ask the bridge to download Type1 thumbnails into DATA_DIR/work/.

        The bridge is synchronous: by the time it responds, every `ok` uid has
        its WebP written on the shared volume.
        """
        # Longer than the bridge's own deadline (PROTON_BRIDGE_THUMBNAILS_TIMEOUT_MS,
        # 300 s by default). With the 120 s client default a slow batch raised
        # ReadTimeout here while the bridge was still working, and the whole
        # batch was marked as failed.
        r = self._client.post(
            f"{self.base_url}/thumbnails", json={"uids": uids}, headers=self._headers(),
            timeout=httpx.Timeout(_THUMBNAILS_TIMEOUT_SEC, connect=30.0),
        )
        self._raise_transient(r)
        r.raise_for_status()
        return r.json()

    def full_photo(self, uid: str, range_header: str | None = None,
                   timeout_ms: int | None = None) -> httpx.Response:
        """Stream a full-resolution photo (read-only, on demand).

        ``range_header`` (e.g. ``bytes=0-``) is forwarded so HTTP Range
        seeking works end-to-end for videos.

        ``timeout_ms`` bounds how long the bridge holds a download queue slot
        for this request. When the caller has its own hard timeout (the API's
        ``_FULL_TIMEOUT_SEC``), it should pass the same value so the bridge
        aborts its SDK download shortly after the client gives up, instead of
        pinning the slot until the bridge's own ceiling. ``None`` leaves the
        bridge's FULL_RES_TIMEOUT_MS in place (used by the indexer, which
        needs the whole file).

        For transient errors (429 / 502 / 503) we raise
        `BridgeTransientError` carrying the parsed Retry-After value so the
        caller can back off without flagging the photo as `error`. Other
        non-2xx statuses still raise `httpx.HTTPStatusError` via the caller's
        `resp.raise_for_status()` so behavior is preserved for permanent
        failures (e.g. 401, 404).

        Timeouts: 30s for the response headers (long enough for Proton's
        normal handshake, short enough that a hung bridge doesn't pile up
        open connections); no overall read timeout so the body can stream.
        """
        # Streaming: return the raw response so the caller can iterate the body
        # as it arrives (full-res downloads can be slow; don't buffer them).
        if not _is_valid_uid(uid):
            raise ValueError(f"invalid photo uid: {uid!r}")
        headers = self._headers({"Range": range_header} if range_header else {})
        if timeout_ms:
            headers["X-Timeout-Ms"] = str(timeout_ms)
        req = self._client.build_request(
            "GET",
            f"{self.base_url}/photo/{uid}/full",
            headers=headers,
            timeout=httpx.Timeout(30.0, connect=10.0, read=None, write=None),
        )
        resp = self._client.send(req, stream=True)
        # Eagerly check status so the caller doesn't have to drain the stream
        # before learning the bridge is rate-limiting them. We only re-raise
        # transient statuses; permanent ones are still surfaced via
        # resp.raise_for_status() in the caller.
        if resp.status_code in (429, 502, 503):
            retry_after = _parse_retry_after(resp.headers.get("Retry-After") or resp.headers.get("retry-after"))
            resp.close()
            msg = resp.headers.get("X-Error-Message", "")
            raise BridgeTransientError(resp.status_code, msg or "upstream transient error", retry_after)
        return resp

    async def full_photo_async(self, uid: str, range_header: str | None = None,
                                timeout_ms: int | None = None) -> httpx.Response:
        """Async version of ``full_photo`` — streams via ``httpx.AsyncClient``.

        Same semantics, timeouts, and transient-error handling as the sync
        version, but uses a module-level ``AsyncClient`` singleton so the
        caller can ``await`` without blocking a threadpool thread.

        The 30s header timeout is enforced via ``asyncio.wait_for`` so it
        doesn't consume a thread; the body read timeout is ``None`` (stream).
        """
        if not _is_valid_uid(uid):
            raise ValueError(f"invalid photo uid: {uid!r}")
        headers = self._headers({"Range": range_header} if range_header else {})
        if timeout_ms:
            headers["X-Timeout-Ms"] = str(timeout_ms)
        client = _get_async_client()
        req = client.build_request(
            "GET",
            f"{self.base_url}/photo/{uid}/full",
            headers=headers,
            timeout=httpx.Timeout(30.0, connect=10.0, read=None, write=None),
        )
        resp = await client.send(req, stream=True)
        if resp.status_code in (429, 502, 503):
            retry_after = _parse_retry_after(resp.headers.get("Retry-After") or resp.headers.get("retry-after"))
            await resp.aclose()
            msg = resp.headers.get("X-Error-Message", "")
            raise BridgeTransientError(resp.status_code, msg or "upstream transient error", retry_after)
        return resp

    def close(self) -> None:
        self._client.close()

    # ----- bridge SDK cache management (admin tooling) -----

    def cache_status(self) -> dict:
        """Ask the bridge for the on-disk SDK cache state.

        Returns `{"ok": True, "files": [{"name": "cache-crypto.sqlite", "size": N, "mtime": ts}, ...],
                   "uptimeSec": N}` so the admin "stale cache" check can flag
        a hung getFileDownloader without scraping bridge logs.

        Short timeout (5s) — this is called from the admin checks UI; we
        don't want it to hang the whole checks panel if the bridge is wedged.
        """
        r = self._client.get(f"{self.base_url}/cache", headers=self._headers(), timeout=httpx.Timeout(5.0, connect=5.0))
        r.raise_for_status()
        return r.json()

    def clear_cache(self) -> dict:
        """Tell the bridge to unlink its SDK caches and exit.

        compose's `restart: unless-stopped` policy respawns the bridge with
        a fresh cache, fixing the "stale cache after a Proton incident"
        hang (see docs/reference/troubleshooting.md).

        The response should arrive before the bridge exits, but we use a
        short read timeout in case the bridge is wedged at the moment of
        the call — we still want a clean error rather than an indefinite
        hang on the admin click.

        The bridge reports files that failed to unlink (EACCES/EIO, not
        ENOENT) in `failed`; we log those at error level so the operator
        can see the clear was incomplete, then return the full response
        unchanged — the bridge still restarts either way.
        """
        r = self._client.post(
            f"{self.base_url}/cache/clear",
            headers=self._headers(),
            timeout=httpx.Timeout(5.0, connect=5.0),
        )
        r.raise_for_status()
        out = r.json()
        failed = out.get("failed") or []
        if failed:
            log.error("bridge cache clear incomplete: %d file(s) failed to unlink: %s", len(failed), ", ".join(failed))
        return out


_bridge: BridgeClient | "DemoBridge" | None = None  # noqa: F821

# Module-level AsyncClient singleton for the async full_photo path.
# Uses the same timeouts as the sync client (120s default, overridden
# per-request in full_photo_async). Tests reset this to None.
_async_client: httpx.AsyncClient | None = None


def _get_async_client() -> httpx.AsyncClient:
    global _async_client
    if _async_client is None:
        _async_client = httpx.AsyncClient(timeout=120.0)
    return _async_client


def get_bridge():
    global _bridge
    if _bridge is None:
        if os.environ.get("DEMO_MODE", "").strip().lower() in ("1", "true", "yes", "on"):
            from demo import DemoBridge

            _bridge = DemoBridge()
        else:
            _bridge = BridgeClient()
    return _bridge
