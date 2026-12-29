"""TestClient coverage of the FastAPI app in app/src/api.py.

The app has no factory: `api.app` is built at import time with a global
`require_user` dependency. We exercise it through a real TestClient against
a tmp sqlite DB, with `bridge_client._bridge` swapped for a fake bridge and
module-level ML functions (embed_text / embed_query_face) monkeypatched.
"""

import asyncio
import os
import threading
import time
from collections import OrderedDict

import httpx
import numpy as np
import pyotp
import pytest
from fastapi.testclient import TestClient

import admin
import api
import auth
import bridge_client
import config
import store


def _emb(index: int, value: float = 1.0) -> np.ndarray:
    v = np.zeros(512, dtype=np.float32)
    v[index] = value
    return v / (np.linalg.norm(v) + 1e-12)


class FakeResp:
    status_code = 200

    def __init__(self, data: bytes, content_type: str = "image/jpeg",
                 headers: dict | None = None):
        self._data = data
        self._headers = {
            "content-type": content_type,
            "content-length": str(len(data)),
        }
        if headers:
            self._headers.update(headers)

    @property
    def headers(self) -> dict:
        return self._headers

    def iter_bytes(self, chunk_size: int = 65536):
        for i in range(0, len(self._data), chunk_size):
            yield self._data[i:i + chunk_size]

    async def aiter_bytes(self, chunk_size: int = 65536):
        for i in range(0, len(self._data), chunk_size):
            yield self._data[i:i + chunk_size]

    async def aread(self, max_bytes: int = -1) -> bytes:
        return self._data[:max_bytes]

    def close(self) -> None:
        pass

    async def aclose(self) -> None:
        pass


class FakeBridge:
    """Minimal in-repo fake for the Proton bridge HTTP surface."""

    def __init__(self):
        self._nodes = {}
        self._albums = []
        self._full_data = b"\xff\xd8\xfffake-jpeg"
        self._albums_calls = 0

    def add_node(self, uid: str, **kw):
        node = {"uid": uid, "name": f"{uid}.jpg", "mediaType": "image/jpeg",
                "size": 1000, "tags": [], "creationTime": "2024-01-01T00:00:00Z"}
        node.update(kw)
        self._nodes[uid] = node

    def add_album(self, uid: str, name: str):
        self._albums.append({"uid": uid, "name": name})

    def health(self):
        return {"ok": True, "loggedIn": True}

    def nodes(self, uids, **kw):
        return [self._nodes[u] for u in uids if u in self._nodes]

    def albums(self):
        self._albums_calls += 1
        return {"albums": self._albums}

    def full_photo(self, uid, range_header=None, timeout_ms=None):
        return FakeResp(self._full_data)

    async def full_photo_async(self, uid, range_header=None, timeout_ms=None):
        return FakeResp(self._full_data)

    def cache_status(self):
        return {"ok": True, "files": [], "uptimeSec": 0}

    def clear_cache(self):
        return {"ok": True, "removed": [], "uptimeSec": 0}


class FailingFullBridge(FakeBridge):
    def __init__(self, exc):
        super().__init__()
        self._exc = exc

    def full_photo(self, uid, range_header=None, timeout_ms=None):
        raise self._exc

    async def full_photo_async(self, uid, range_header=None, timeout_ms=None):
        raise self._exc


class SlowFullBridge(FakeBridge):
    """Sleeps past the (monkeypatched, tiny) fullres timeout on every call."""

    def __init__(self, delay: float):
        super().__init__()
        self._delay = delay

    async def full_photo_async(self, uid, range_header=None, timeout_ms=None):
        import asyncio
        await asyncio.sleep(self._delay)
        return FakeResp(self._full_data)


class CustomFullBridge(FakeBridge):
    """Returns a caller-supplied FakeResp instead of the default fixture."""

    def __init__(self, resp):
        super().__init__()
        self._resp = resp

    def full_photo(self, uid, range_header=None, timeout_ms=None):
        return self._resp

    async def full_photo_async(self, uid, range_header=None, timeout_ms=None):
        return self._resp


@pytest.fixture(scope="session")
def password_hash():
    return auth.hash_password("password123")


@pytest.fixture
def client(tmp_db, monkeypatch):
    monkeypatch.setattr(bridge_client, "_bridge", FakeBridge())
    with TestClient(api.app) as c:
        yield c


def test_app_startup_refuses_without_signing_secret(monkeypatch):
    monkeypatch.delenv("SIGNING_SECRET", raising=False)
    monkeypatch.delenv("DEMO_MODE", raising=False)
    with pytest.raises(RuntimeError, match="SIGNING_SECRET"):
        with TestClient(api.app):
            pass


def test_app_startup_ok_with_signing_secret(monkeypatch):
    monkeypatch.setattr(bridge_client, "_bridge", FakeBridge())
    with TestClient(api.app) as c:
        assert c.get("/api/health").status_code == 200


class TestWarmModels:
    """The WARM_MODELS lifecycle coordinator (issue #97)."""

    def test_disabled_when_warm_models_off(self, monkeypatch):
        monkeypatch.setattr(api.settings, "warm_models", False)
        called = []
        monkeypatch.setattr(api.clip, "warm_up_text", lambda *_a: called.append("clip"))
        monkeypatch.setattr(api.faces, "warm_up", lambda: called.append("faces"))
        api.warm_models()
        assert called == []

    def test_calls_both_when_enabled(self, monkeypatch):
        monkeypatch.setattr(api.settings, "warm_models", True)
        called = []
        monkeypatch.setattr(api.clip, "warm_up_text", lambda *_a: called.append("clip"))
        monkeypatch.setattr(api.faces, "warm_up", lambda: called.append("faces"))
        api.warm_models()
        assert called == ["clip", "faces"]

    def test_failure_is_swallowed(self, monkeypatch):
        monkeypatch.setattr(api.settings, "warm_models", True)

        def _boom(*_a):
            raise RuntimeError("no model")

        monkeypatch.setattr(api.clip, "warm_up_text", _boom)
        monkeypatch.setattr(api.faces, "warm_up", lambda: None)
        api.warm_models()  # must not raise; lazy path remains the fallback


def _seed_user(username="admin", role="admin", password_hash=None):
    return store.create_user(
        username=username,
        password_hash=password_hash,
        role=role,
        display_name=username.title(),
    )


def _bearer(client, username="admin", password="password123"):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _fresh_code(secret, username="admin"):
    """A TOTP code the replay guard will accept.

    Tests enroll, log in and disable with one secret inside a single 30 s
    step; RFC 6238 replay protection (auth.match_totp_code) rejects the
    second use of a code, so clear the user's last-accepted counter first.
    The guard itself is covered in tests/test_auth.py::TestTotpReplay.
    """
    row = store.get_user_by_username(username)
    if row is not None:
        store.set_totp_last_counter(row["id"], None)
    return pyotp.TOTP(secret).now()


def _bearer_2fa(client, secret, username="admin", password="password123"):
    """Login as a 2FA-enabled user and complete the second step."""
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    pending = r.json()["pending_token"]
    r = client.post(
        "/api/auth/2fa/verify",
        json={"pending_token": pending, "code": _fresh_code(secret, username)},
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _seed_done_photo(uid, *, thumb=True, thumb_bytes=None,
                     capture_time=1700000000, tags=None, place=None, gps=None,
                     archived=0, hidden=0, favorited=0, media_type="image/jpeg",
                     albums=None, sha1=None, name=None):
    row = {
        "uid": uid,
        "name": name or f"{uid}.jpg",
        "media_type": media_type,
        "capture_time": capture_time,
        "sha1": sha1 or f"sha-{uid}",
        "albums": albums or [],
        "size": 1000,
        "duration_sec": None,
    }
    store.upsert_photos([row])
    store.set_photo_done(uid, f"{uid}.webp", gps, place)
    if tags is not None:
        store.set_tags(uid, tags)
    if archived:
        store.set_archived(uid, True)
    if hidden:
        store.set_hidden(uid, True)
    if thumb:
        p = config.settings.thumb_dir / f"{uid}.webp"
        if thumb_bytes is not None:
            p.write_bytes(thumb_bytes)
        else:
            from PIL import Image
            img = Image.new("RGB", (64, 64), (120, 60, 200))
            img.save(p, format="WEBP")


def _jpeg_bytes() -> bytes:
    import io

    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (10, 200, 10)).save(buf, format="JPEG")
    return buf.getvalue()


def _seed_face(photo_uid, *, person_id=None, confidence=0.99, bbox=(0.1, 0.1, 0.4, 0.4),
               emb=None):
    return store.insert_face(
        photo_uid=photo_uid,
        person_id=person_id,
        confidence=confidence,
        bbox=bbox,
        embedding=(emb if emb is not None else _emb(1)).tobytes(),
    )


# --- auth / public endpoints ---------------------------------------------


class TestAuthEndpoints:
    def test_login_success(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        r = client.post("/api/auth/login", json={"username": "admin", "password": "password123"})
        assert r.status_code == 200
        body = r.json()
        assert body["token_type"] == "Bearer"
        assert body["user"]["role"] == "admin"
        assert body["expires_in"] > 0
        assert body["access_token"]
        assert body["refresh_token"]

    def test_login_missing_fields(self, client):
        assert client.post("/api/auth/login", json={}).status_code == 400
        assert client.post("/api/auth/login", json={"username": "a"}).status_code == 400
        assert client.post("/api/auth/login", json={"password": "p"}).status_code == 400

    def test_login_bad_credentials(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        r = client.post("/api/auth/login", json={"username": "admin", "password": "wrongpass"})
        assert r.status_code == 401

    def test_login_unknown_user(self, client):
        r = client.post("/api/auth/login", json={"username": "nobody", "password": "password123"})
        assert r.status_code == 401

    def test_login_lockout_429(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        for _ in range(5):
            assert client.post(
                "/api/auth/login", json={"username": "admin", "password": "wrong"}
            ).status_code == 401
        r = client.post("/api/auth/login", json={"username": "admin", "password": "password123"})
        assert r.status_code == 429
        assert "Retry-After" in r.headers
        assert "ip" not in r.text.lower()
        assert "username" not in r.text.lower()

    def test_limits_public(self, client):
        r = client.get("/api/auth/limits")
        assert r.status_code == 200
        assert r.json() == {"min_username": 2, "min_password": 8, "max_password": 72}

    def test_me(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        r = client.get("/api/auth/me", headers=headers)
        assert r.status_code == 200
        assert r.json()["username"] == "admin"

    def test_me_requires_auth(self, client):
        assert client.get("/api/auth/me").status_code == 401

    def test_change_password(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        r = client.post("/api/auth/password", headers=headers,
                        json={"current_password": "password123", "new_password": "NewPass123!"})
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True
        # Old password no longer works; new one does.
        assert client.post("/api/auth/login", json={"username": "admin", "password": "password123"}).status_code == 401
        r = client.post("/api/auth/login", json={"username": "admin", "password": "NewPass123!"})
        assert r.status_code == 200, r.text

    def test_change_password_wrong_current(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        r = client.post("/api/auth/password", headers=headers,
                        json={"current_password": "wrong-password", "new_password": "NewPass123!"})
        assert r.status_code == 401

    def test_change_password_short_new(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        r = client.post("/api/auth/password", headers=headers,
                        json={"current_password": "password123", "new_password": "short"})
        assert r.status_code == 400

    def test_change_password_over_72_bytes_rejected_cleanly(self, client, password_hash):
        # bcrypt 5.0+ raises ValueError past 72 bytes; the route must catch
        # this at the boundary as a 400, not let it surface as a 500 (#197).
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        r = client.post("/api/auth/password", headers=headers,
                        json={"current_password": "password123", "new_password": "a" * 73})
        assert r.status_code == 400

    def test_change_password_requires_auth(self, client):
        r = client.post("/api/auth/password",
                        json={"current_password": "x", "new_password": "NewPass123!"})
        assert r.status_code == 401

    def test_change_password_revokes_other_sessions(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        other = _bearer(client)
        r = client.post("/api/auth/password", headers=headers,
                        json={"current_password": "password123", "new_password": "NewPass123!"})
        assert r.status_code == 200, r.text
        # The other session is revoked; the one that changed the password survives.
        assert client.get("/api/auth/me", headers=other).status_code == 401
        assert client.get("/api/auth/me", headers=headers).status_code == 200

    def test_logout_revokes_token(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        assert client.post("/api/auth/logout", headers=headers).status_code == 200
        assert client.get("/api/auth/me", headers=headers).status_code == 401

    def test_refresh_rotates(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        r = client.post("/api/auth/login", json={"username": "admin", "password": "password123"})
        old_refresh = r.json()["refresh_token"]
        # the refresh token rides in the HttpOnly cookie (FP-1); no body needed
        r2 = client.post("/api/auth/refresh", json={})
        assert r2.status_code == 200
        new_refresh = r2.json()["refresh_token"]
        assert new_refresh != old_refresh
        # the rotated token is re-set as the cookie
        assert "pf_refresh=" in r2.headers.get("set-cookie", "")
        # old refresh token is now revoked (drop the cookie so the body is used)
        client.cookies.clear()
        assert client.post("/api/auth/refresh", json={"refresh_token": old_refresh}).status_code == 401

    def test_refresh_requires_token(self, client):
        # no cookie and no body token -> 400
        assert client.post("/api/auth/refresh", json={}).status_code == 400

    def test_login_sets_http_only_cookie(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        r = client.post("/api/auth/login", json={"username": "admin", "password": "password123"})
        assert r.status_code == 200
        set_cookie = r.headers.get("set-cookie", "")
        assert "pf_refresh=" in set_cookie
        assert "HttpOnly" in set_cookie
        # starlette serializes attribute names/value lowercase
        assert "samesite=strict" in set_cookie.lower()
        assert "Path=/" in set_cookie
        assert r.json()["refresh_token"]

    def test_login_cookie_secure_when_flag_on(self, client, password_hash, monkeypatch):
        _seed_user(password_hash=password_hash)
        monkeypatch.setattr(api.settings, "auth_cookie_secure", True)
        r = client.post("/api/auth/login", json={"username": "admin", "password": "password123"})
        assert r.status_code == 200
        assert "Secure" in r.headers.get("set-cookie", "")

    def test_login_cookie_not_secure_by_default(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        r = client.post("/api/auth/login", json={"username": "admin", "password": "password123"})
        assert r.status_code == 200
        assert "Secure" not in r.headers.get("set-cookie", "")

    def test_logout_clears_cookie_and_revokes_refresh(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        r = client.post("/api/auth/login", json={"username": "admin", "password": "password123"})
        assert r.status_code == 200
        # _bearer re-logs in, which rotates the refresh cookie; capture the
        # token that is live in the cookie jar at logout time
        headers = _bearer(client)
        live_refresh = client.cookies.get("pf_refresh")
        r = client.post("/api/auth/logout", headers=headers)
        assert r.status_code == 200
        # the cookie is cleared -> refresh without a cookie/body fails
        assert client.post("/api/auth/refresh", json={}).status_code == 400
        # and the refresh token that was live at logout is revoked
        assert client.post("/api/auth/refresh", json={"refresh_token": live_refresh}).status_code == 401

    def test_sign_returns_verifiable_urls(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        r = client.post("/api/sign", json={"paths": ["/api/photos/abc/thumb"]}, headers=headers)
        assert r.status_code == 200
        url = r.json()["urls"][0]
        assert auth.verify_signed_token(url["path"], url["sig"], url["exp"])

    def test_sign_rejects_invalid(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        assert client.post("/api/sign", json={"paths": []}, headers=headers).status_code == 400
        assert client.post("/api/sign", json={"paths": ["/etc/passwd"]}, headers=headers).status_code == 400
        assert client.post("/api/sign", json={"paths": ["/api/photos/x/full"], "ttl": 999999},
                           headers=headers).status_code == 200  # ttl clamped


class Test2FAEndpoints:
    def _enroll_via_api(self, client, password_hash, username="admin"):
        """Full self-service enrollment: setup → confirm. Returns the secret."""
        _seed_user(username=username, password_hash=password_hash)
        headers = _bearer(client, username=username)
        r = client.post("/api/auth/2fa/setup", json={"password": "password123"}, headers=headers)
        assert r.status_code == 200, r.text
        secret = r.json()["secret"]
        assert r.json()["otpauth_uri"].startswith("otpauth://totp/")
        code = _fresh_code(secret)
        r = client.post("/api/auth/2fa/confirm", json={"code": code}, headers=headers)
        assert r.status_code == 200, r.text
        return secret

    def test_login_requires_2fa_when_enabled(self, client, password_hash):
        self._enroll_via_api(client, password_hash)
        r = client.post("/api/auth/login", json={"username": "admin", "password": "password123"})
        assert r.status_code == 200
        body = r.json()
        assert body["2fa_required"] is True
        assert body["pending_token"]
        assert "access_token" not in body

    def test_2fa_verify_completes_login(self, client, password_hash):
        secret = self._enroll_via_api(client, password_hash)
        r = client.post("/api/auth/login", json={"username": "admin", "password": "password123"})
        pending = r.json()["pending_token"]
        r = client.post("/api/auth/2fa/verify", json={"pending_token": pending, "code": _fresh_code(secret)})
        assert r.status_code == 200
        body = r.json()
        assert body["access_token"]
        assert body["refresh_token"]
        assert body["user"]["username"] == "admin"

    def test_2fa_verify_wrong_code(self, client, password_hash):
        self._enroll_via_api(client, password_hash)
        r = client.post("/api/auth/login", json={"username": "admin", "password": "password123"})
        pending = r.json()["pending_token"]
        r = client.post("/api/auth/2fa/verify", json={"pending_token": pending, "code": "000000"})
        assert r.status_code == 401

    def test_2fa_verify_missing_fields(self, client, password_hash):
        self._enroll_via_api(client, password_hash)
        r = client.post("/api/auth/login", json={"username": "admin", "password": "password123"})
        pending = r.json()["pending_token"]
        assert client.post("/api/auth/2fa/verify", json={}).status_code == 400
        assert client.post("/api/auth/2fa/verify", json={"pending_token": pending}).status_code == 400
        assert client.post("/api/auth/2fa/verify", json={"code": "123456"}).status_code == 400

    def test_setup_requires_auth(self, client):
        assert client.post("/api/auth/2fa/setup").status_code == 401
        assert client.post("/api/auth/2fa/confirm", json={"code": "123456"}).status_code == 401
        assert client.post("/api/auth/2fa/disable", json={}).status_code == 401

    def test_setup_requires_current_password(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        assert client.post("/api/auth/2fa/setup", headers=headers).status_code == 400
        r = client.post("/api/auth/2fa/setup", json={"password": "wrong-password"}, headers=headers)
        assert r.status_code == 400
        assert store.get_totp_secret(store.get_user_by_username("admin")["id"]) is None

    def test_setup_refused_while_2fa_enabled(self, client, password_hash):
        # An access token alone must not be able to swap the authenticator.
        self._enroll_via_api(client, password_hash)
        user_id = store.get_user_by_username("admin")["id"]
        before = store.get_totp_secret(user_id)
        headers = {"Authorization": f"Bearer {store.issue_token(user_id, 'access', 600)}"}
        r = client.post("/api/auth/2fa/setup", json={"password": "password123"}, headers=headers)
        assert r.status_code == 409
        assert store.get_totp_secret(user_id) == before
        assert store.get_user_by_id(user_id)["totp_enabled"]

    def test_reauth_budget_locks_password_guessing(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        for _ in range(5):
            r = client.post("/api/auth/password", headers=headers,
                            json={"current_password": "nope-nope", "new_password": "another-pass-1"})
            assert r.status_code == 401
        r = client.post("/api/auth/password", headers=headers,
                        json={"current_password": "password123", "new_password": "another-pass-1"})
        assert r.status_code == 429
        assert "Retry-After" in r.headers

    def test_disable_code_guessing_is_throttled(self, client, password_hash):
        self._enroll_via_api(client, password_hash)
        user_id = store.get_user_by_username("admin")["id"]
        headers = {"Authorization": f"Bearer {store.issue_token(user_id, 'access', 600)}"}
        for _ in range(5):
            assert client.post("/api/auth/2fa/disable", json={"code": "000000"}, headers=headers).status_code == 400
        assert client.post("/api/auth/2fa/disable", json={"code": "000000"}, headers=headers).status_code == 429
        assert store.get_user_by_id(user_id)["totp_enabled"]

    def test_confirm_wrong_code_does_not_enable(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        r = client.post("/api/auth/2fa/setup", json={"password": "password123"}, headers=headers)
        secret = r.json()["secret"]
        r = client.post("/api/auth/2fa/confirm", json={"code": "000000"}, headers=headers)
        assert r.status_code == 400
        # 2FA is still off — login works without a code.
        r = client.post("/api/auth/login", json={"username": "admin", "password": "password123"})
        assert r.json().get("2fa_required") is not True
        # And the right code still works (setup state is preserved).
        r = client.post("/api/auth/2fa/confirm", json={"code": _fresh_code(secret)}, headers=headers)
        assert r.status_code == 200

    def test_confirm_without_setup(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        r = client.post("/api/auth/2fa/confirm", json={"code": "123456"}, headers=headers)
        assert r.status_code == 400

    def test_disable_with_code(self, client, password_hash):
        secret = self._enroll_via_api(client, password_hash)
        headers = _bearer_2fa(client, secret)
        r = client.post("/api/auth/2fa/disable", json={"code": "000000"}, headers=headers)
        assert r.status_code == 400  # wrong code rejected
        code = _fresh_code(secret)
        r = client.post("/api/auth/2fa/disable", json={"code": code}, headers=headers)
        assert r.status_code == 200
        assert r.json()["totp_enabled"] is False
        # Login no longer requires 2FA.
        r = client.post("/api/auth/login", json={"username": "admin", "password": "password123"})
        assert r.json().get("2fa_required") is not True

    def test_disable_with_password(self, client, password_hash):
        secret = self._enroll_via_api(client, password_hash)
        headers = _bearer_2fa(client, secret)
        r = client.post("/api/auth/2fa/disable", json={"password": "password123"}, headers=headers)
        assert r.status_code == 200
        assert r.json()["totp_enabled"] is False

    def test_disable_requires_proof(self, client, password_hash):
        secret = self._enroll_via_api(client, password_hash)
        headers = _bearer_2fa(client, secret)
        r = client.post("/api/auth/2fa/disable", json={}, headers=headers)
        assert r.status_code == 400

    def test_user_row_exposes_totp_enabled(self, client, password_hash):
        secret = self._enroll_via_api(client, password_hash)
        headers = _bearer_2fa(client, secret)
        r = client.get("/api/admin/users", headers=headers)
        assert r.status_code == 200
        users = r.json()["users"]
        assert users[0]["totp_enabled"] is True

    def test_admin_can_disable_user_2fa(self, client, password_hash):
        secret = self._enroll_via_api(client, password_hash)
        uid = store.get_user_by_username("admin")["id"]
        headers = _bearer_2fa(client, secret)
        r = client.post(f"/api/admin/users/{uid}/2fa/disable", headers=headers)
        assert r.status_code == 200
        assert r.json()["totp_enabled"] is False
        # Login no longer requires 2FA.
        r = client.post("/api/auth/login", json={"username": "admin", "password": "password123"})
        assert r.json().get("2fa_required") is not True

    def test_admin_disable_unknown_user(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        r = client.post("/api/admin/users/99999/2fa/disable", headers=headers)
        assert r.status_code == 404

    def test_admin_disable_requires_admin(self, client, password_hash):
        _seed_user(username="reader", role="read", password_hash=password_hash)
        headers = _bearer(client, username="reader")
        r = client.post("/api/admin/users/1/2fa/disable", headers=headers)
        assert r.status_code == 403


class TestPublicEndpoints:
    def test_health(self, client):
        r = client.get("/api/health")
        assert r.status_code == 200
        assert r.json() == {"ok": True, "bridge": {"reachable": True, "loggedIn": True}}

    def test_health_bridge_down(self, client, monkeypatch):
        class Down:
            def health(self):
                raise RuntimeError("nope")
        monkeypatch.setattr(bridge_client, "_bridge", Down())
        r = client.get("/api/health")
        assert r.status_code == 200
        assert r.json()["bridge"] == {"reachable": False, "loggedIn": False}

    def test_status_anonymous_is_reachability_only(self, client):
        r = client.get("/api/status")
        assert r.status_code == 200
        assert set(r.json()) == {"now", "bridge"}

    def test_status_invalid_bearer_is_reachability_only(self, client):
        r = client.get("/api/status", headers={"Authorization": "Bearer nope"})
        assert r.status_code == 200
        assert set(r.json()) == {"now", "bridge"}

    def test_status_with_bearer_shows_library(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        body = client.get("/api/status", headers=_bearer(client)).json()
        assert "stats" in body and "indexer" in body and "disk" in body and "config" in body

    def test_status_with_bearer_shows_config(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        r = client.get("/api/status", headers=headers)
        assert r.status_code == 200
        assert r.json()["config"]["face_sim_threshold"] == 0.45

    def test_status_token_shows_library_but_not_config(self, client, monkeypatch):
        monkeypatch.setattr(config.settings, "status_token", "s" * 32)
        body = client.get("/api/status", headers={"Authorization": "Bearer " + "s" * 32}).json()
        assert "stats" in body and "indexer" in body and "disk" in body
        assert "config" not in body

    @pytest.mark.parametrize("sent", ["s" * 31, "s" * 33, "\u00e9" * 32])
    def test_status_wrong_status_token_is_reachability_only(self, client, monkeypatch, sent):
        monkeypatch.setattr(config.settings, "status_token", "s" * 32)
        r = client.get("/api/status", headers={"Authorization": f"Bearer {sent}".encode("utf-8")})
        assert r.status_code == 200
        assert set(r.json()) == {"now", "bridge"}

    @pytest.mark.parametrize("method,path", [
        ("GET", "/api/stats"), ("GET", "/api/photos"), ("GET", "/api/people"), ("GET", "/api/auth/me"),
        ("GET", "/api/admin/overview"), ("POST", "/api/admin/sync/trigger"), ("GET", "/api/photos/p1/thumb"),
    ])
    def test_status_token_is_not_a_login(self, client, monkeypatch, method, path):
        monkeypatch.setattr(config.settings, "status_token", "s" * 32)
        r = client.request(method, path, headers={"Authorization": "Bearer " + "s" * 32})
        assert r.status_code == 401

    @pytest.mark.parametrize("value,kept", [("", ""), ("short", ""), (" " + "s" * 32 + " ", "s" * 32)])
    def test_status_token_from_env(self, monkeypatch, value, kept):
        monkeypatch.setenv("STATUS_TOKEN", value)
        assert config.Settings().status_token == kept


class TestSecurityHeaders:
    """Issue #47: every response carries CSP, nosniff, frame and referrer headers."""

    _EXPECTED = {
        "content-security-policy",
        "x-content-type-options",
        "x-frame-options",
        "referrer-policy",
    }

    def test_headers_on_html(self, client):
        r = client.get("/")
        assert r.status_code == 200
        assert self._EXPECTED <= set(r.headers)

    def test_headers_on_json(self, client):
        r = client.get("/api/health")
        assert r.status_code == 200
        assert self._EXPECTED <= set(r.headers)

    def test_headers_on_binary(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        r = client.get("/api/photos/p1/thumb", headers=_bearer(client))
        assert r.status_code == 200
        assert self._EXPECTED <= set(r.headers)

    def test_csp_values(self, client):
        r = client.get("/")
        csp = r.headers["content-security-policy"]
        assert "default-src 'self'" in csp
        assert "script-src 'self';" in csp
        assert "'unsafe-inline'" not in csp.split("script-src", 1)[1].split(";", 1)[0]
        assert "frame-ancestors 'none'" in csp
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "DENY"
        assert r.headers["referrer-policy"] == "no-referrer"
        for directive in ("connect-src 'self'", "object-src 'none'", "base-uri 'self'", "form-action 'self'"):
            assert directive in csp
        assert "jsdelivr" not in csp
        assert "permissions-policy" in r.headers
        assert "strict-transport-security" not in r.headers

    def test_hsts_when_cookie_secure(self, client, monkeypatch):
        monkeypatch.setattr(config.settings, "auth_cookie_secure", True)
        r = client.get("/api/health")
        assert r.headers["strict-transport-security"].startswith("max-age=31536000")

    def test_headers_on_404(self, client):
        r = client.get("/no-such-route")
        assert r.status_code == 404
        assert self._EXPECTED <= set(r.headers)


class TestStaticPwaAssets:
    """The SPA, PWA manifest, service worker and icons are served from the static mount."""

    def test_spa_root(self, client):
        r = client.get("/")
        assert r.status_code == 200
        assert "text/html" in r.headers["content-type"]
        assert b"manifest.json" in r.content

    def test_manifest(self, client):
        r = client.get("/manifest.json")
        assert r.status_code == 200
        body = r.json()
        assert body["display"] == "standalone"
        assert body["start_url"] == "/"
        assert body["theme_color"]
        assert any("maskable" in (i.get("purpose") or "") for i in body["icons"])

    def test_service_worker(self, client):
        r = client.get("/sw.js")
        assert r.status_code == 200
        assert "javascript" in r.headers["content-type"]

    def test_service_worker_never_intercepts_api_or_binary_endpoints(self, client):
        r = client.get("/sw.js")
        text = r.text
        # The fetch handler must short-circuit (network-only) for API routes…
        assert 'url.pathname.startsWith("/api/")' in text
        # …and for every binary endpoint.
        assert '"/thumb"' in text and '"/full"' in text and '"/cover"' in text and '"/crop"' in text
        assert "url.pathname.endsWith(e)" in text
        # The SW only ever caches the explicit app-shell list.
        assert "cache.addAll(SHELL_ASSETS)" in text

    def test_icons(self, client):
        for icon in ("icons/icon-192.png", "icons/icon-512.png", "icons/apple-touch-icon.png"):
            r = client.get(f"/{icon}")
            assert r.status_code == 200, icon
            assert r.headers["content-type"] == "image/png"
            assert r.content[:8] == b"\x89PNG\r\n\x1a\n", icon


class TestStatusProxy:
    """Issue #93: the /api/status indexer proxy must be cheap to poll.

    - Fresh indexer proxied payloads carry `pending_db`, so the app must
      not run the local `stats()` queries on the happy path (the old code
      computed them on every proxy cache miss).
    - Degraded mode (indexer unreachable) computes `pending_db` through
      `_cached_stats()`, reusing the same computation as the `stats` block
      instead of firing a second `stats()`.
    - The proxied state is TTL-cached so a 60 s UI poll costs at most one
      round-trip to the indexer.
    """

    @pytest.fixture(autouse=True)
    def _authed_status(self, monkeypatch):
        # These tests are about the proxy; the stats/indexer blocks need a token.
        monkeypatch.setattr(api, "_bearer_is_valid", lambda request: True)


    @staticmethod
    def _proxy_client(handler) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler), timeout=httpx.Timeout(3.0))

    @staticmethod
    def _stub_payload(**overrides) -> dict:
        payload = {
            "started_at": 1000,
            "last_sync": 2000,
            "pending_in_queue": 2,
            "threads": {"sync": True},
            "remote": True,
            "pending_db": 7,
        }
        payload.update(overrides)
        return payload

    def test_fresh_proxy_payload_skips_local_stats(self, app_settings, client, monkeypatch):
        """Fresh proxy payload supplies pending_db; local stats() runs at most once.

        Local pending would be 1 (one 'new' photo) while the proxy reports 7.
        The response must use the proxy's count for `indexer.pending_db`, and the
        single local `stats()` call must come from the `stats` block only.
        """
        store.upsert_photos([{
            "uid": "p-new",
            "name": "p-new.jpg",
            "media_type": "image/jpeg",
            "capture_time": 1700000000,
            "sha1": "sha-p-new",
            "albums": [],
        }])
        api._stats_cache = None
        api._indexer_proxy_cache = None

        calls: list[None] = []
        real_stats = api.stats

        def spy_stats():
            calls.append(None)
            return real_stats()

        monkeypatch.setattr(api, "stats", spy_stats)
        monkeypatch.setattr(
            api, "_get_indexer_proxy_client",
            lambda: self._proxy_client(lambda req: httpx.Response(200, json=self._stub_payload())),
        )

        r = client.get("/api/status")
        assert r.status_code == 200
        body = r.json()
        # the durable count comes from the proxy payload, not local stats
        assert body["indexer"]["pending_db"] == 7
        assert body["indexer"]["proxy_ok"] is True
        # local stats really sees 1 pending photo...
        assert body["stats"]["photos"]["pending"] == 1
        # ...but it was computed exactly once — for the stats block — not again
        # for the proxy path (pre-fix this was 2 calls).
        assert len(calls) == 1

    def test_proxy_ttl_reuses_one_roundtrip_per_poll(self, app_settings, client, monkeypatch):
        """The 30 s TTL means N back-to-back polls cost exactly one proxy call."""
        hits: list[None] = []
        api._indexer_proxy_cache = None

        def handler(req):
            hits.append(None)
            return httpx.Response(200, json=self._stub_payload())

        monkeypatch.setattr(api, "_get_indexer_proxy_client", lambda: self._proxy_client(handler))

        for _ in range(3):
            r = client.get("/api/status")
            assert r.status_code == 200
        assert len(hits) == 1

    def test_degraded_proxy_uses_local_pending_db_once(self, app_settings, client, monkeypatch):
        """Indexer unreachable → stub with local pending_db, computed via _cached_stats."""
        store.upsert_photos([{
            "uid": "p-new",
            "name": "p-new.jpg",
            "media_type": "image/jpeg",
            "capture_time": 1700000000,
            "sha1": "sha-p-new",
            "albums": [],
        }])
        api._stats_cache = None
        api._indexer_proxy_cache = None

        calls: list[None] = []
        real_stats = api.stats

        def spy_stats():
            calls.append(None)
            return real_stats()

        def handler(req):
            raise httpx.ConnectError("indexer unreachable", request=req)

        monkeypatch.setattr(api, "stats", spy_stats)
        monkeypatch.setattr(api, "_get_indexer_proxy_client", lambda: self._proxy_client(handler))

        r = client.get("/api/status")
        assert r.status_code == 200
        body = r.json()
        assert body["indexer"]["proxy_ok"] is False
        assert body["indexer"]["proxy_error"] == "ConnectError"
        assert body["indexer"]["pending_db"] == 1
        # the stub's pending_db shares the stats-block computation (1 call total,
        # not the pre-fix 1 direct + 1 cached).
        assert len(calls) == 1

    def test_proxy_disk_block_used_without_local_walk(self, app_settings, client, monkeypatch):
        """Issue #103: a fresh proxy payload carries `disk`, so the app must
        not run its own dir-size walk (the whole point of the fix)."""
        import disk_usage

        api._indexer_proxy_cache = None
        walks: list[None] = []
        real_cached = disk_usage.cached_dir_size

        def spy_cached(path):
            walks.append(None)
            return real_cached(path)

        monkeypatch.setattr(disk_usage, "cached_dir_size", spy_cached)
        monkeypatch.setattr(
            api, "_get_indexer_proxy_client",
            lambda: self._proxy_client(
                lambda req: httpx.Response(
                    200,
                    json=self._stub_payload(disk={
                        "thumb_dir_bytes": 111,
                        "db_bytes": 222,
                        "data_dir_bytes": 333,
                    }),
                )
            ),
        )

        r = client.get("/api/status")
        assert r.status_code == 200
        body = r.json()
        assert body["disk"]["thumb_dir_bytes"] == 111
        assert body["disk"]["db_bytes"] == 222
        # the indexer supplied the values — no local walk happened
        assert walks == []

    def test_proxy_without_disk_falls_back_to_local_cache(self, app_settings, client, monkeypatch):
        """Issue #103: an older indexer payload (no `disk` key) falls back to
        the shared 1 h cache instead of failing."""
        import disk_usage

        api._indexer_proxy_cache = None
        disk_usage._dirsize_cache = {}
        monkeypatch.setattr(
            api, "_get_indexer_proxy_client",
            lambda: self._proxy_client(lambda req: httpx.Response(200, json=self._stub_payload())),
        )

        r = client.get("/api/status")
        assert r.status_code == 200
        body = r.json()
        assert body["disk"]["thumb_dir_bytes"] >= 0
        assert body["disk"]["db_bytes"] >= 0

    def test_indexer_proxy_json_pooled_client(self, app_settings, monkeypatch):
        """Admin sync-control proxy uses the pooled client and 502s on failure."""
        monkeypatch.setattr(
            api, "_get_indexer_proxy_client",
            lambda: self._proxy_client(
                lambda req: httpx.Response(200, json={"sync_interval": 3600})
            ),
        )
        assert api._indexer_proxy_json("GET", "/sync-config") == {"sync_interval": 3600}

        def handler(req):
            raise httpx.ConnectError("down", request=req)

        monkeypatch.setattr(api, "_get_indexer_proxy_client", lambda: self._proxy_client(handler))
        with pytest.raises(Exception) as excinfo:
            api._indexer_proxy_json("GET", "/sync-config")
        assert excinfo.value.status_code == 502


# --- photos ---------------------------------------------------------------


class TestPhotos:
    def test_photo_list(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", capture_time=1000)
        _seed_done_photo("p2", capture_time=2000, tags=["dog"])
        headers = _bearer(client)
        r = client.get("/api/photos", headers=headers)
        assert r.status_code == 200
        photos = r.json()["photos"]
        assert [p["uid"] for p in photos] == ["p2", "p1"]  # capture_time desc

    def test_photo_list_requires_auth(self, client):
        assert client.get("/api/photos").status_code == 401

    def test_photo_list_filter_tag(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", tags=["dog"])
        _seed_done_photo("p2", tags=["cat"])
        headers = _bearer(client)
        r = client.get("/api/photos", params={"tag": "dog"}, headers=headers)
        assert [p["uid"] for p in r.json()["photos"]] == ["p1"]

    def test_photo_list_filter_place(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", place="Paris, France")
        _seed_done_photo("p2", place="Berlin, Germany")
        headers = _bearer(client)
        r = client.get("/api/photos", params={"place": "paris"}, headers=headers)
        assert [p["uid"] for p in r.json()["photos"]] == ["p1"]

    def test_photo_list_only_favorites(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        uid = _seed_user("reader", "read", password_hash)
        _seed_done_photo("p1")
        _seed_done_photo("p2")
        store.favorite_photo(uid, "p1")
        headers = _bearer(client, "reader")
        r = client.get("/api/photos", params={"only_favorites": True}, headers=headers)
        assert [p["uid"] for p in r.json()["photos"]] == ["p1"]
        assert r.json()["photos"][0]["favorited_by_me"] is True

    def test_photo_detail(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", place="Paris, France")
        headers = _bearer(client)
        r = client.get("/api/photos/p1", headers=headers)
        assert r.status_code == 200
        assert r.json()["uid"] == "p1"
        assert r.json()["kind"] == "image"
        assert r.json()["place"] == "Paris, France"
        assert r.json()["face_count"] == 0

    def test_photo_list_face_count(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        _seed_done_photo("p2")
        _seed_done_photo("p3")
        _seed_face("p1")
        _seed_face("p1")
        _seed_face("p3")
        headers = _bearer(client)
        r = client.get("/api/photos", headers=headers)
        assert r.status_code == 200
        by_uid = {p["uid"]: p["face_count"] for p in r.json()["photos"]}
        assert by_uid == {"p1": 2, "p3": 1, "p2": 0}

    def test_photo_detail_face_count(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        _seed_face("p1")
        headers = _bearer(client)
        r = client.get("/api/photos/p1", headers=headers)
        assert r.status_code == 200
        assert r.json()["face_count"] == 1

    def test_photo_detail_404(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        assert client.get("/api/photos/missing", headers=headers).status_code == 404

    def test_photo_archived(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        _seed_done_photo("p2", archived=1)
        headers = _bearer(client)
        r = client.get("/api/photos/archived", headers=headers)
        assert [p["uid"] for p in r.json()["photos"]] == ["p2"]

    def test_photo_grid_hides_archived_by_default(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        _seed_done_photo("p2", archived=1)
        headers = _bearer(client)
        r = client.get("/api/photos", headers=headers)
        assert [p["uid"] for p in r.json()["photos"]] == ["p1"]
        r = client.get("/api/photos", params={"include_archived": True}, headers=headers)
        assert {p["uid"] for p in r.json()["photos"]} == {"p1", "p2"}

    def test_photo_grid_cursor_pagination(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        for i in range(5):
            _seed_done_photo(f"g{i}", capture_time=1000 + i)
        headers = _bearer(client)
        seen, cursor = [], None
        while True:
            params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
            body = client.get("/api/photos", params=params, headers=headers).json()
            seen += [p["uid"] for p in body["photos"]]
            cursor = body["next_cursor"]
            if not cursor:
                break
        assert seen == ["g4", "g3", "g2", "g1", "g0"]
        assert client.get("/api/photos", params={"cursor": "nope"}, headers=headers).status_code == 400
        # The date-jump "newer" path keeps its offset paging and has no cursor.
        assert "next_cursor" not in client.get("/api/photos", params={"after": 1000}, headers=headers).json()

    def _seed_filter_library(self):
        a = store.create_person("Anna", None)
        b = store.create_person("Bruno", None)
        _seed_done_photo("both", capture_time=1_700_000_000, place="Lille, FR", tags=["mer"])
        _seed_done_photo("anna", capture_time=1_600_000_000, place="Paris, FR")
        _seed_done_photo("bruno", capture_time=1_650_000_000, place="Lille, FR", tags=["mer"])
        _seed_done_photo("arch", capture_time=1_700_000_100, archived=1)
        for uid, pids in (("both", (a, b)), ("anna", (a,)), ("bruno", (b,)), ("arch", (a, b))):
            for pid in pids:
                _seed_face(uid, person_id=pid)
        return a, b

    def test_filters_people_together(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        a, b = self._seed_filter_library()
        headers = _bearer(client)
        r = client.get("/api/photos", params=[("person", a), ("person", b)], headers=headers)
        assert [p["uid"] for p in r.json()["photos"]] == ["both"]
        r = client.get("/api/photos", params={"person": a}, headers=headers)
        assert [p["uid"] for p in r.json()["photos"]] == ["both", "anna"]

    def test_filters_combine_place_tag_dates(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        self._seed_filter_library()
        headers = _bearer(client)
        r = client.get("/api/photos", params={"place": "lille", "tag": "MER"}, headers=headers)
        assert [p["uid"] for p in r.json()["photos"]] == ["both", "bruno"]
        r = client.get("/api/photos", params={"place": "lille", "date_from": 1_680_000_000}, headers=headers)
        assert [p["uid"] for p in r.json()["photos"]] == ["both"]
        r = client.get("/api/photos", params={"date_to": 1_620_000_000}, headers=headers)
        assert [p["uid"] for p in r.json()["photos"]] == ["anna"]

    def test_search_within_filters(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        a, b = self._seed_filter_library()
        for uid in ("both", "anna", "bruno", "arch"):
            store.insert_clip(uid, _emb(5).tobytes())
        monkeypatch.setattr(api, "embed_text", lambda text, *_a: _emb(5))
        headers = _bearer(client)
        r = client.get("/api/search", params=[("q", "x"), ("person", b)], headers=headers)
        assert {p["uid"] for p in r.json()["results"]} == {"both", "bruno"}
        r = client.get("/api/search", params={"q": "x", "place": "nowhere"}, headers=headers)
        assert r.json()["results"] == []

    def test_bulk_favorite_archive_and_tags(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        for uid in ("a", "b", "c"):
            _seed_done_photo(uid, tags=["old"])
        headers = _bearer(client)
        r = client.post("/api/photos/bulk", json={
            "uids": ["a", "b", "nope", "a"], "favorited": True, "archived": True,
            "add_tags": ["Mer"], "remove_tags": ["old"],
        }, headers=headers)
        assert r.status_code == 200
        assert r.json() == {"updated": 2, "missing": 1}
        uid = store.get_user_by_username("admin")["id"]
        assert store.is_favorite(uid, "a") and store.is_favorite(uid, "b")
        assert not store.is_favorite(uid, "c")
        assert store.get_tags("a") == ["mer"] and store.get_tags("c") == ["old"]
        assert {p["uid"] for p in client.get("/api/photos/archived", headers=headers).json()["photos"]} == {"a", "b"}

    def test_bulk_validation_and_role(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_user("reader", "read", password_hash)
        headers = _bearer(client)
        assert client.post("/api/photos/bulk", json={"uids": []}, headers=headers).status_code == 400
        assert client.post("/api/photos/bulk", json={"uids": ["a"]}, headers=headers).status_code == 400
        too_many = {"uids": [f"u{i}" for i in range(501)], "archived": True}
        assert client.post("/api/photos/bulk", json=too_many, headers=headers).status_code == 400
        reader = _bearer(client, "reader")
        assert client.post("/api/photos/bulk", json={"uids": ["a"], "archived": True},
                           headers=reader).status_code == 403

    def test_patch_photo_favorite_archive(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        headers = _bearer(client)
        r = client.patch("/api/photos/p1", json={"favorited": True, "archived": True}, headers=headers)
        assert r.status_code == 200
        assert client.get("/api/photos/p1", headers=headers).json()["archived"] is True
        assert store.is_favorite(store.get_user_by_username("admin")["id"], "p1")

    def test_patch_photo_read_role_forbidden(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_user("reader", "read", password_hash)
        _seed_done_photo("p1")
        headers = _bearer(client, "reader")
        assert client.patch("/api/photos/p1", json={"archived": True}, headers=headers).status_code == 403

    def test_tags_roundtrip(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", tags=["Dog"])
        headers = _bearer(client)
        r = client.put("/api/photos/p1/tags", json={"tags": ["Dog", "BEACH", "dog"]}, headers=headers)
        assert r.status_code == 200
        assert r.json()["tags"] == ["dog", "beach"]
        assert client.get("/api/photos/p1/tags", headers=headers).json()["tags"] == ["dog", "beach"]

    def test_all_tags_endpoint(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", tags=["dog"])
        _seed_done_photo("p2", tags=["dog", "cat"])
        headers = _bearer(client)
        r = client.get("/api/tags", headers=headers)
        assert r.status_code == 200
        tags = r.json()["tags"]
        assert tags[0] == {"name": "dog", "count": 2}
        assert {"name": "cat", "count": 1} in tags

    def test_memories(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        import datetime as _dt
        today = _dt.datetime.utcnow()
        last_year = today.replace(year=today.year - 1)
        _seed_done_photo("p1", capture_time=last_year.timestamp())
        headers = _bearer(client)
        r = client.get("/api/memories", headers=headers)
        assert r.status_code == 200
        assert r.json()["photos"][0]["uid"] == "p1"
        assert r.json()["photos"][0]["age_years"] >= 1

    def test_duplicates(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", sha1="same-hash")
        _seed_done_photo("p2", sha1="same-hash")
        headers = _bearer(client)
        r = client.get("/api/duplicates", headers=headers)
        group = r.json()["groups"][0]
        assert sorted(g["uid"] for g in group["photos"]) == ["p1", "p2"]

    def test_duplicates_favorited_by_me(self, client, password_hash):
        user_id = _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", sha1="same-hash")
        _seed_done_photo("p2", sha1="same-hash")
        store.favorite_photo(user_id, "p2")
        r = client.get("/api/duplicates", headers=_bearer(client))
        group = r.json()["groups"][0]
        by_uid = {p["uid"]: p["favorited_by_me"] for p in group["photos"]}
        assert by_uid == {"p1": False, "p2": True}

    def test_anchors(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", capture_time=1700000000)
        headers = _bearer(client)
        r = client.get("/api/photos/anchors", headers=headers)
        assert r.status_code == 200
        assert r.json()["anchors"][0]["ym"] == "2023-11"
        assert r.json()["anchors"][0]["n"] == 1

    def test_photos_after(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", capture_time=1000)
        _seed_done_photo("p2", capture_time=2000)
        _seed_done_photo("p3", capture_time=3000)
        r = client.get("/api/photos?after=1000&limit=1", headers=_bearer(client))
        assert r.status_code == 200
        assert [p["uid"] for p in r.json()["photos"]] == ["p2"]

    def test_thumb(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        r = client.get("/api/photos/p1/thumb", headers=_bearer(client))
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/webp"

    def test_thumb_missing(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", thumb=False)
        assert client.get("/api/photos/p1/thumb", headers=_bearer(client)).status_code == 404

    def test_full_photo(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        r = client.get("/api/photos/p1/full", headers=_bearer(client))
        assert r.status_code == 200
        assert b"fake-jpeg" in r.content

    def test_full_photo_served_from_demo_bridge(self, client, monkeypatch, password_hash):
        # The demo bridge hands back its own response object, not an httpx
        # one: /full must be able to stream it.
        import demo
        demo_bridge = demo.DemoBridge()
        uid = demo_bridge.timeline()[0]["uid"]
        _seed_user(password_hash=password_hash)
        _seed_done_photo(uid)
        monkeypatch.setattr(bridge_client, "_bridge", demo_bridge)
        r = client.get(f"/api/photos/{uid}/full", headers=_bearer(client))
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/jpeg"
        assert r.content == b"".join(demo_bridge.full_photo(uid).iter_bytes())

    def test_full_photo_transient_error(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        monkeypatch.setattr(
            bridge_client, "_bridge",
            FailingFullBridge(bridge_client.BridgeTransientError(429, "rate limited", retry_after_sec=5)),
        )
        r = client.get("/api/photos/p1/full", headers=_bearer(client))
        assert r.status_code == 429
        assert r.headers.get("Retry-After") == "5"

    def test_full_photo_timeout(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        monkeypatch.setattr(api, "_FULL_TIMEOUT_SEC", 0.05)
        monkeypatch.setattr(bridge_client, "_bridge", SlowFullBridge(0.2))
        r = client.get("/api/photos/p1/full", headers=_bearer(client))
        assert r.status_code == 504

    def test_full_photo_generic_bridge_error(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        monkeypatch.setattr(bridge_client, "_bridge", FailingFullBridge(RuntimeError("boom")))
        r = client.get("/api/photos/p1/full", headers=_bearer(client))
        assert r.status_code == 502

    def test_full_photo_bad_status_code_is_passed_through(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        resp = FakeResp(b"")
        resp.status_code = 500
        monkeypatch.setattr(bridge_client, "_bridge", CustomFullBridge(resp))
        r = client.get("/api/photos/p1/full", headers=_bearer(client))
        assert r.status_code == 500

    def test_full_photo_octet_stream_is_sniffed(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        resp = FakeResp(b"\xff\xd8\xff" + b"fake-jpeg-bytes", content_type="application/octet-stream")
        monkeypatch.setattr(bridge_client, "_bridge", CustomFullBridge(resp))
        r = client.get("/api/photos/p1/full", headers=_bearer(client))
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/jpeg"

    def test_full_photo_download_sets_attachment_name(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", name='Été "plage".jpg')
        monkeypatch.setattr(bridge_client, "_bridge", CustomFullBridge(FakeResp(b"\xff\xd8\xff" + b"x" * 10)))
        headers = _bearer(client)
        r = client.get("/api/photos/p1/full", params={"download": 1}, headers=headers)
        assert r.status_code == 200
        cd = r.headers["content-disposition"]
        assert cd.startswith('attachment; filename="_t_ _plage_.jpg"')
        assert "filename*=UTF-8''%C3%89t%C3%A9%20_plage_.jpg" in cd
        r = client.get("/api/photos/p1/full", headers=headers)
        assert "content-disposition" not in r.headers

    def test_full_photo_cached_after_first_fetch(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        body = b"\xff\xd8\xff" + b"x" * 200_000
        monkeypatch.setattr(bridge_client, "_bridge", CustomFullBridge(FakeResp(body)))
        headers = _bearer(client)
        assert client.get("/api/photos/p1/full", headers=headers).content == body
        assert (config.settings.full_cache_dir / "p1.jpg").read_bytes() == body
        monkeypatch.setattr(bridge_client, "_bridge", FailingFullBridge(RuntimeError("bridge down")))
        r = client.get("/api/photos/p1/full", headers=headers)
        assert r.status_code == 200
        assert r.content == body
        assert r.headers["content-type"] == "image/jpeg"
        assert r.headers["cache-control"] == "no-store"

    def test_full_photo_cache_skips_video_and_ranges(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        monkeypatch.setattr(bridge_client, "_bridge", CustomFullBridge(FakeResp(b"vid", content_type="video/mp4")))
        headers = _bearer(client)
        client.get("/api/photos/p1/full", headers=headers)
        monkeypatch.setattr(bridge_client, "_bridge", CustomFullBridge(FakeResp(b"\xff\xd8\xffpart")))
        client.get("/api/photos/p1/full", headers={**headers, "Range": "bytes=0-10"})
        assert list(config.settings.full_cache_dir.iterdir()) == []

    def test_full_photo_cache_rejects_truncated_body(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        resp = FakeResp(b"\xff\xd8\xffshort", headers={"content-length": "999"})
        monkeypatch.setattr(bridge_client, "_bridge", CustomFullBridge(resp))
        client.get("/api/photos/p1/full", headers=_bearer(client))
        assert list(config.settings.full_cache_dir.iterdir()) == []

    def test_full_photo_cache_disabled(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        monkeypatch.setattr(config.settings, "full_cache_max_mb", 0)
        client.get("/api/photos/p1/full", headers=_bearer(client))
        assert list(config.settings.full_cache_dir.iterdir()) == []

    def test_full_photo_cache_not_served_for_deleted(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        (config.settings.full_cache_dir / "p1.jpg").write_bytes(b"\xff\xd8\xffstale")
        store.mark_deleted(["p1"])
        monkeypatch.setattr(bridge_client, "_bridge", FailingFullBridge(RuntimeError("gone")))
        assert client.get("/api/photos/p1/full", headers=_bearer(client)).status_code == 502

    def test_full_photo_404(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        assert client.get("/api/photos/missing/full", headers=_bearer(client)).status_code == 404

    def test_meta(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", albums=["al1"])
        # Album names come from the local albums table; the fixture seeds the
        # store the way the 10-minute `sync_albums` loop would.
        store.sync_albums([{"uid": "al1", "name": "Holiday"}])
        fake = FakeBridge()
        fake.add_node("p1", tags=["proton-tag"])
        monkeypatch.setattr(bridge_client, "_bridge", fake)
        r = client.get("/api/photos/p1/meta", headers=_bearer(client))
        assert r.status_code == 200
        assert r.json()["proton_tags"] == ["proton-tag"]
        assert r.json()["albums_detail"] == [{"uid": "al1", "name": "Holiday"}]
        # The endpoint must resolve album names locally and never enumerate
        # the full album list from the bridge (issue #92).
        assert fake._albums_calls == 0

    def test_meta_unknown_album_uid_falls_back(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        # Album not synced locally yet: the name must fall back to the uid
        # rather than triggering a bridge album enumeration.
        _seed_done_photo("p1", albums=["al9"])
        fake = FakeBridge()
        fake.add_node("p1")
        monkeypatch.setattr(bridge_client, "_bridge", fake)
        r = client.get("/api/photos/p1/meta", headers=_bearer(client))
        assert r.status_code == 200
        assert r.json()["albums_detail"] == [{"uid": "al9", "name": "al9"}]
        assert fake._albums_calls == 0

    def test_albums(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", albums=["al1"])
        _seed_done_photo("p2", albums=["al1"])
        store.sync_albums([{"uid": "al1", "name": "Holiday"}])
        headers = _bearer(client)
        r = client.get("/api/albums", headers=headers)
        assert r.json()["albums"][0]["photo_count"] == 2
        r2 = client.get("/api/albums/al1/photos", headers=headers)
        assert len(r2.json()["photos"]) == 2

    def test_places(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", place="Paris, France", gps=(48.8584, 2.2945))
        headers = _bearer(client)
        r = client.get("/api/places", headers=headers)
        assert r.json()["places"][0]["city"] == "Paris"

    def test_map(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", place="Paris, France", gps=(48.8584, 2.2945))
        headers = _bearer(client)
        r = client.get("/api/map", headers=headers)
        marker = r.json()["markers"][0]
        assert marker["lat"] == 48.8584
        assert marker["thumb_url"].split("?")[0] == "/api/photos/p1/thumb"
        assert "sig=" in marker["thumb_url"]  # signed by default when public thumbs are off

    def test_albums_q_filter(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", albums=["al1"])
        _seed_done_photo("p2", albums=["al2"])
        store.sync_albums(
            [
                {"uid": "al1", "name": "Holiday Trip"},
                {"uid": "al2", "name": "Work Notes"},
            ]
        )
        headers = _bearer(client)
        r = client.get("/api/albums?q=hol", headers=headers)
        body = r.json()
        assert [a["uid"] for a in body["albums"]] == ["al1"]
        assert body["total"] == 2
        # substring in the middle of the album name matches too.
        r1b = client.get("/api/albums?q=Trip", headers=headers)
        assert [a["uid"] for a in r1b.json()["albums"]] == ["al1"]
        r2 = client.get("/api/albums?q=nope", headers=headers)
        assert r2.json()["albums"] == []
        assert r2.json()["total"] == 2
        r3 = client.get("/api/albums", headers=headers)
        assert len(r3.json()["albums"]) == 2

    def test_places_q_filter(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", place="Paris, France", gps=(48.8584, 2.2945))
        _seed_done_photo("p2", place="Milano", gps=(45.4, 9.2))
        headers = _bearer(client)
        r = client.get("/api/places?q=mila", headers=headers)
        body = r.json()
        assert [p["place"] for p in body["places"]] == ["Milano"]
        assert body["total"] == 2
        # substring in the middle of the place name matches too.
        r1b = client.get("/api/places?q=rance", headers=headers)
        assert [p["place"] for p in r1b.json()["places"]] == ["Paris, France"]
        r2 = client.get("/api/places?q=nope", headers=headers)
        assert r2.json()["places"] == []
        assert r2.json()["total"] == 2

    def test_map_q_filter(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", place="Paris, France", gps=(48.8584, 2.2945))
        _seed_done_photo("p2", place="Milano", gps=(45.4, 9.2))
        headers = _bearer(client)
        r = client.get("/api/map?q=mila", headers=headers)
        assert [m["place"] for m in r.json()["markers"]] == ["Milano"]
        # substring in the middle of the place name matches too.
        r1b = client.get("/api/map?q=rance", headers=headers)
        assert [m["place"] for m in r1b.json()["markers"]] == ["Paris, France"]
        r2 = client.get("/api/map?q=nope", headers=headers)
        assert r2.json()["markers"] == []

    def test_thumb_url_stable_within_hour(self, client, password_hash):
        # Regression for signed-URL `exp` churn: two page loads within the same
        # hour must return byte-identical thumb URLs, otherwise the
        # `Cache-Control: immutable` headers on the binary endpoints are
        # defeated and every session re-downloads every thumbnail.
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1", place="Paris, France", gps=(48.8584, 2.2945))
        headers = _bearer(client)
        url1 = client.get("/api/map", headers=headers).json()["markers"][0]["thumb_url"]
        url2 = client.get("/api/map", headers=headers).json()["markers"][0]["thumb_url"]
        assert url1 == url2
        assert "sig=" in url1 and "exp=" in url1


# --- faces / people -------------------------------------------------------


class TestFacesAndPeople:
    def test_people_list(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        face_id = _seed_face("p1")
        pid = store.create_person(name="Alice", cover_uid="p1", cover_face_id=face_id)
        store.assign_face_person(face_id, pid)
        headers = _bearer(client)
        r = client.get("/api/people", headers=headers)
        assert r.status_code == 200
        people = r.json()["people"]
        assert people[0]["name"] == "Alice"
        assert people[0]["face_count"] == 1
        assert people[0]["cover_url"].split("?")[0] == "/api/people/1/cover"
        assert "sig=" in people[0]["cover_url"]  # signed by default when public thumbs are off

    def test_people_filtered(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        face_id = _seed_face("p1")
        pid = store.create_person(name="Alice", cover_uid="p1", cover_face_id=face_id)
        store.assign_face_person(face_id, pid)
        headers = _bearer(client)
        r = client.get("/api/people", params={"q": "alic"}, headers=headers)
        assert r.json()["total"] == 1
        # substring in the middle of the name matches too.
        r2 = client.get("/api/people", params={"q": "lic"}, headers=headers)
        assert r2.json()["total"] == 1
        r3 = client.get("/api/people", params={"q": "zzz"}, headers=headers)
        assert r3.json()["total"] == 0

    def test_person_cover_thumb_fallback(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        store.create_person(name="Alice", cover_uid="p1", cover_face_id=None)
        r = client.get("/api/people/1/cover", headers=_bearer(client))
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/webp"

    def test_person_cover_404(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        assert client.get("/api/people/999/cover", headers=_bearer(client)).status_code == 404

    def test_person_faces(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        face_id = _seed_face("p1")
        pid = store.create_person(name="Alice", cover_uid="p1", cover_face_id=face_id)
        store.assign_face_person(face_id, pid)
        headers = _bearer(client)
        r = client.get(f"/api/people/{pid}/faces", headers=headers)
        assert r.status_code == 200
        body = r.json()
        face = body["faces"][0]
        assert face["id"] == face_id
        # Regression: the cover picker reads `crop_url`/`is_cover` directly
        # off each face — a raw db row is missing both (issue #108).
        assert face["crop_url"]
        assert face["is_cover"] is True
        assert body["cover_face_id"] == face_id

    def test_person_faces_pagination(self, client, password_hash):
        # Regression: faces_for_person has no store-level offset, so the
        # route must over-fetch and slice locally rather than slicing an
        # already-`limit`-sized page (issue #108 code review).
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        _seed_done_photo("p2")
        fa = _seed_face("p1")
        fb = _seed_face("p2")
        pid = store.create_person(name="Alice", cover_uid="p1", cover_face_id=fa)
        store.assign_face_person(fa, pid)
        store.assign_face_person(fb, pid)
        headers = _bearer(client)
        full = client.get(f"/api/people/{pid}/faces", params={"limit": 10},
                           headers=headers).json()["faces"]
        assert len(full) == 2
        page2 = client.get(f"/api/people/{pid}/faces", params={"limit": 1, "offset": 1},
                            headers=headers).json()["faces"]
        assert page2 == full[1:2]

    def test_person_set_cover(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        face_id = _seed_face("p1")
        other = store.insert_face(photo_uid="p1", person_id=None, confidence=0.99,
                                  bbox=(0.2, 0.2, 0.3, 0.3), embedding=_emb(2).tobytes())
        pid = store.create_person(name="Alice", cover_uid="p1", cover_face_id=None)
        store.assign_face_person(face_id, pid)
        headers = _bearer(client)
        # The endpoint shares its /cover suffix with an auth-free binary route —
        # a valid bearer token must still be honored and a write role enforced.
        r = client.post(f"/api/people/{pid}/cover", json={"face_id": face_id}, headers=headers)
        assert r.status_code == 200, r.text
        assert r.json()["cover_face_id"] == face_id
        assert store.get_person(pid)["cover_face_id"] == face_id
        # A face belonging to another person is rejected.
        assert client.post(f"/api/people/{pid}/cover", json={"face_id": other}, headers=headers).status_code == 400
        # Anonymous writes still fail closed with 401.
        assert client.post(f"/api/people/{pid}/cover", json={"face_id": face_id}).status_code == 401

    def test_person_photos(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        face_id = _seed_face("p1")
        pid = store.create_person(name="Alice", cover_uid="p1", cover_face_id=face_id)
        store.assign_face_person(face_id, pid)
        headers = _bearer(client)
        r = client.get(f"/api/people/{pid}/photos", headers=headers)
        assert [p["uid"] for p in r.json()["photos"]] == ["p1"]

    def test_unassigned_faces(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        face_id = _seed_face("p1")
        headers = _bearer(client)
        r = client.get("/api/faces/unassigned", headers=headers)
        face = r.json()["faces"][0]
        assert face["id"] == face_id
        # Regression: the unassigned queue reads `crop_url`/`thumb_url`
        # directly off each face — a raw db row is missing both (issue #108).
        assert face["crop_url"]
        assert face["thumb_url"]

    def test_unassigned_faces_pagination(self, client, password_hash):
        # Regression: unassigned_faces has no store-level offset, so the
        # route must over-fetch and slice locally rather than slicing an
        # already-`limit`-sized page (issue #108 code review).
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        _seed_done_photo("p2")
        _seed_face("p1")
        _seed_face("p2")
        headers = _bearer(client)
        full = client.get("/api/faces/unassigned", params={"limit": 10},
                           headers=headers).json()["faces"]
        assert len(full) == 2
        page2 = client.get("/api/faces/unassigned", params={"limit": 1, "offset": 1},
                            headers=headers).json()["faces"]
        assert page2 == full[1:2]

    def test_photo_faces(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        face_id = _seed_face("p1", bbox=(0.1, 0.2, 0.3, 0.4))
        pid = store.create_person(name="Alice", cover_uid="p1", cover_face_id=face_id)
        store.assign_face_person(face_id, pid)
        headers = _bearer(client)
        r = client.get("/api/photos/p1/faces", headers=headers)
        faces = r.json()["faces"]
        assert len(faces) == 1
        # Regression: the overlay in the photo viewer destructures
        # `bbox` as a 4-number array and reads `person_name` directly —
        # a raw JSON string or a missing name renders nothing (issue #108).
        assert faces[0]["bbox"] == [0.1, 0.2, 0.3, 0.4]
        assert faces[0]["person_name"] == "Alice"
        assert faces[0]["person_id"] == pid

    def test_face_crop(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        face_id = _seed_face("p1", bbox=(0.2, 0.2, 0.4, 0.4))
        r = client.get(f"/api/faces/{face_id}/crop", headers=_bearer(client))
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/jpeg"


class TestBinaryEndpointAuth:
    """Binary endpoints (/thumb /full /cover /crop) are secure by default."""

    def test_thumb_requires_auth_by_default(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        r = client.get("/api/photos/p1/thumb")
        assert r.status_code == 401

    def test_full_requires_auth_by_default(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        r = client.get("/api/photos/p1/full")
        assert r.status_code == 401

    def test_thumb_public_when_opt_in(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        monkeypatch.setenv("DEMO_ALLOW_PUBLIC_THUMBS", "1")
        r = client.get("/api/photos/p1/thumb")
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/webp"

    def test_thumb_ok_with_bearer(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        r = client.get("/api/photos/p1/thumb", headers=_bearer(client))
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/webp"

    def test_thumb_ok_with_signed_url(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        sig, exp = auth.make_signed_token("/api/photos/p1/thumb", ttl_seconds=300)
        r = client.get(f"/api/photos/p1/thumb?sig={sig}&exp={exp}")
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/webp"

    def test_thumb_ok_with_signed_url_when_opt_in(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        monkeypatch.setenv("DEMO_ALLOW_PUBLIC_THUMBS", "1")
        sig, exp = auth.make_signed_token("/api/photos/p1/thumb", ttl_seconds=300)
        r = client.get(f"/api/photos/p1/thumb?sig={sig}&exp={exp}")
        assert r.status_code == 200

    def test_signed_url_via_api_sign_endpoint(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        r = client.post(
            "/api/sign",
            json={"paths": ["/api/photos/p1/thumb"]},
            headers=_bearer(client),
        )
        assert r.status_code == 200, r.text
        url = r.json()["urls"][0]
        signed = f"/api/photos/p1/thumb?sig={url['sig']}&exp={url['exp']}"
        assert client.get(signed).status_code == 200

    def test_face_assign_to_person(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        face_id = _seed_face("p1")
        pid = store.create_person(name="Alice", cover_uid="p1", cover_face_id=None)
        headers = _bearer(client)
        r = client.post(f"/api/faces/{face_id}/person", json={"person_id": pid}, headers=headers)
        assert r.status_code == 200
        assert r.json()["person_id"] == pid
        assert store.get_person(pid)["face_count"] == 1

    def test_face_assign_by_name(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        face_id = _seed_face("p1")
        headers = _bearer(client)
        r = client.post(f"/api/faces/{face_id}/person", json={"name": "Bob"}, headers=headers)
        assert r.status_code == 200
        assert r.json()["merged"] is False
        pid = r.json()["person_id"]
        assert store.get_person(pid)["name"] == "Bob"

    def test_face_assign_requires_body(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        face_id = _seed_face("p1")
        headers = _bearer(client)
        assert client.post(f"/api/faces/{face_id}/person", json={}, headers=headers).status_code == 400

    def test_face_assign_keeps_existing_cover(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        cover_face = _seed_face("p1", bbox=(0.1, 0.1, 0.4, 0.4), emb=_emb(1))
        new_face = _seed_face("p1", bbox=(0.5, 0.5, 0.8, 0.8), emb=_emb(2))
        pid = store.create_person(name="Alice", cover_uid="p1", cover_face_id=cover_face)
        store.assign_face_person(cover_face, pid)
        headers = _bearer(client)
        r = client.post(f"/api/faces/{new_face}/person", json={"person_id": pid}, headers=headers)
        assert r.status_code == 200
        assert store.get_person(pid)["cover_face_id"] == cover_face

    def test_face_assign_sets_cover_when_unset(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        face_id = _seed_face("p1")
        pid = store.create_person(name="Alice", cover_uid="p1", cover_face_id=None)
        headers = _bearer(client)
        r = client.post(f"/api/faces/{face_id}/person", json={"person_id": pid}, headers=headers)
        assert r.status_code == 200
        assert store.get_person(pid)["cover_face_id"] == face_id

    def test_face_assign_by_name_keeps_existing_cover(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        cover_face = _seed_face("p1", bbox=(0.1, 0.1, 0.4, 0.4), emb=_emb(1))
        new_face = _seed_face("p1", bbox=(0.5, 0.5, 0.8, 0.8), emb=_emb(2))
        pid = store.create_person(name="Alice", cover_uid="p1", cover_face_id=cover_face)
        store.assign_face_person(cover_face, pid)
        headers = _bearer(client)
        r = client.post(f"/api/faces/{new_face}/person", json={"name": "Alice"}, headers=headers)
        assert r.status_code == 200
        assert r.json()["merged"] is True
        assert store.get_person(pid)["cover_face_id"] == cover_face

    def test_face_unassign(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        face_id = _seed_face("p1")
        pid = store.create_person(name="Alice", cover_uid="p1", cover_face_id=face_id)
        store.assign_face_person(face_id, pid)
        headers = _bearer(client)
        r = client.post(f"/api/faces/{face_id}/unassign", headers=headers)
        assert r.status_code == 200
        assert store.get_person(pid)["face_count"] == 0

    def test_rename_person(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        face_id = _seed_face("p1")
        pid = store.create_person(name="Alice", cover_uid="p1", cover_face_id=face_id)
        store.assign_face_person(face_id, pid)
        headers = _bearer(client)
        r = client.post(f"/api/people/{pid}/name", json={"name": "Alicia"}, headers=headers)
        assert r.status_code == 200
        assert r.json()["merged"] is False
        assert store.get_person(pid)["name"] == "Alicia"

    def test_rename_merges_existing(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        _seed_done_photo("p2")
        fa = _seed_face("p1")
        fb = _seed_face("p2")
        pa = store.create_person(name="Alice", cover_uid="p1", cover_face_id=fa)
        pb = store.create_person(name="Alicia", cover_uid="p2", cover_face_id=fb)
        store.assign_face_person(fa, pa)
        store.assign_face_person(fb, pb)
        headers = _bearer(client)
        r = client.post(f"/api/people/{pa}/name", json={"name": "Alicia"}, headers=headers)
        assert r.status_code == 200
        assert r.json()["merged"] is True
        assert r.json()["target_id"] == pb
        assert store.get_person(pa) is None
        assert store.get_person(pb)["face_count"] == 2

    def test_merge_person(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        _seed_done_photo("p2")
        fa = _seed_face("p1")
        fb = _seed_face("p2")
        pa = store.create_person(name="Alice", cover_uid="p1", cover_face_id=fa)
        pb = store.create_person(name="Bob", cover_uid="p2", cover_face_id=fb)
        store.assign_face_person(fa, pa)
        store.assign_face_person(fb, pb)
        headers = _bearer(client)
        r = client.post(f"/api/people/{pa}/merge", json={"target_id": pb}, headers=headers)
        assert r.status_code == 200
        assert store.get_person(pa) is None
        assert store.get_person(pb)["face_count"] == 2

    def test_merge_can_be_undone(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        for uid in ("p1", "p2", "p3"):
            _seed_done_photo(uid)
        fa1, fa2 = _seed_face("p1"), _seed_face("p2")
        fb = _seed_face("p3")
        pa = store.create_person(name="Alice", cover_uid="p1", cover_face_id=fa1)
        pb = store.create_person(name=None, cover_uid=None, cover_face_id=None)
        for f in (fa1, fa2):
            store.assign_face_person(f, pa)
        store.assign_face_person(fb, pb)
        headers = _bearer(client)
        r = client.post(f"/api/people/{pa}/merge", json={"target_id": pb}, headers=headers)
        undo_id = r.json()["undo_id"]
        assert store.get_person(pb)["name"] == "Alice"
        merges = client.get("/api/people/merges", headers=headers).json()["merges"]
        assert merges[0]["id"] == undo_id and merges[0]["source_names"] == ["Alice"]
        assert merges[0]["face_count"] == 2

        r = client.post(f"/api/people/merges/{undo_id}/undo", headers=headers)
        assert r.status_code == 200 and r.json()["restored"] == [pa]
        restored = store.get_person(pa)
        assert restored["name"] == "Alice" and restored["face_count"] == 2
        target = store.get_person(pb)
        assert target["face_count"] == 1 and target["name"] is None and target["cover_face_id"] is None
        assert client.post(f"/api/people/merges/{undo_id}/undo", headers=headers).status_code == 409
        assert client.get("/api/people/merges", headers=headers).json()["merges"] == []

    def test_undo_merge_all_reverts_propagated_faces(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        for uid in ("p1", "p2", "p3", "p4"):
            _seed_done_photo(uid)
        f1, f2, f3, loose = (_seed_face(u) for u in ("p1", "p2", "p3", "p4"))
        t = store.create_person(name="T", cover_uid="p1", cover_face_id=f1)
        a = store.create_person(name=None, cover_uid=None)
        b = store.create_person(name=None, cover_uid=None)
        store.assign_face_person(f1, t)
        store.assign_face_person(f2, a)
        store.assign_face_person(f3, b)

        def fake_propagate(target_id):
            store.assign_face_person(loose, target_id)
            return 1

        monkeypatch.setattr(api, "_merge_propagate", fake_propagate)
        headers = _bearer(client)
        r = client.post(f"/api/people/{t}/merge_all", json={"source_ids": [a, b]}, headers=headers)
        undo_id = r.json()["undo_id"]
        assert store.get_person(t)["face_count"] == 4
        assert client.post(f"/api/people/merges/{undo_id}/undo", headers=headers).status_code == 200
        assert store.get_person(t)["face_count"] == 1
        assert store.get_person(a)["face_count"] == 1 and store.get_person(b)["face_count"] == 1
        with store.get_conn() as c:
            assert c.execute("SELECT person_id FROM faces WHERE id=?", (loose,)).fetchone()[0] is None

    def test_split_person(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_user("reader", "read", password_hash)
        for uid in ("p1", "p2", "p3"):
            _seed_done_photo(uid)
        f1, f2, f3 = (_seed_face(u) for u in ("p1", "p2", "p3"))
        p = store.create_person(name="Mix", cover_uid="p2", cover_face_id=f2)
        other = store.create_person(name="Other", cover_uid=None)
        for f in (f1, f2):
            store.assign_face_person(f, p)
        store.assign_face_person(f3, other)
        headers = _bearer(client)
        r = client.post(f"/api/people/{p}/split", json={"face_ids": [f2, f3], "name": "Zoé"}, headers=headers)
        assert r.status_code == 200 and r.json()["moved"] == 1
        new = store.get_person(r.json()["new_person_id"])
        assert new["name"] == "Zoé" and new["face_count"] == 1 and new["cover_face_id"] == f2
        src = store.get_person(p)
        assert src["face_count"] == 1 and src["cover_face_id"] is None
        assert store.get_person(other)["face_count"] == 1
        assert client.post(f"/api/people/{p}/split", json={"face_ids": [f3]}, headers=headers).status_code == 400
        assert client.post(f"/api/people/{p}/split", json={"face_ids": "x"}, headers=headers).status_code == 400
        assert client.post("/api/people/99999/split", json={"face_ids": [f1]}, headers=headers).status_code == 404
        assert client.post(f"/api/people/{p}/split", json={"face_ids": [f1]},
                           headers=_bearer(client, "reader")).status_code == 403

    def test_merge_person_self(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        fa = _seed_face("p1")
        pa = store.create_person(name="Alice", cover_uid="p1", cover_face_id=fa)
        headers = _bearer(client)
        assert client.post(f"/api/people/{pa}/merge", json={"target_id": pa}, headers=headers).status_code == 400

    def test_people_duplicates(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        fa = _seed_face("p1", emb=_emb(10))
        pa = store.create_person(name="Alice", cover_uid="p1", cover_face_id=fa)
        store.assign_face_person(fa, pa)
        headers = _bearer(client)
        r = client.get("/api/people/duplicates", headers=headers)
        assert r.status_code == 200
        assert "duplicates" in r.json()

    def test_person_similar(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        fa = _seed_face("p1", emb=_emb(10))
        pa = store.create_person(name="Alice", cover_uid="p1", cover_face_id=fa)
        store.assign_face_person(fa, pa)
        headers = _bearer(client)
        r = client.get(f"/api/people/{pa}/similar", headers=headers)
        assert r.status_code == 200
        assert r.json()["similar"] == []

    def test_merge_all(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        _seed_done_photo("p2")
        fa = _seed_face("p1")
        fb = _seed_face("p2")
        pa = store.create_person(name="Alice", cover_uid="p1", cover_face_id=fa)
        pb = store.create_person(name="Bob", cover_uid="p2", cover_face_id=fb)
        store.assign_face_person(fa, pa)
        store.assign_face_person(fb, pb)
        headers = _bearer(client)
        r = client.post(f"/api/people/{pa}/merge_all", json={"source_ids": [pb]}, headers=headers)
        assert r.status_code == 200
        assert r.json()["merged_count"] == 1
        assert store.get_person(pb) is None

    def test_merge_all_skips_stale_duplicates_and_target(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        _seed_done_photo("p2")
        _seed_done_photo("p3")
        fa = _seed_face("p1")
        fb = _seed_face("p2")
        fc = _seed_face("p3")
        pa = store.create_person(name="Alice", cover_uid="p1", cover_face_id=fa)
        pb = store.create_person(name="Bob", cover_uid="p2", cover_face_id=fb)
        pc = store.create_person(name="Carol", cover_uid="p3", cover_face_id=fc)
        store.assign_face_person(fa, pa)
        store.assign_face_person(fb, pb)
        store.assign_face_person(fc, pc)
        headers = _bearer(client)
        # pb listed twice, pa (the target) listed, and 99999 is stale/unknown.
        r = client.post(f"/api/people/{pa}/merge_all",
                        json={"source_ids": [pb, pb, pa, 99999, "not-an-int"]},
                        headers=headers)
        assert r.status_code == 200
        body = r.json()
        assert body["merged_count"] == 1
        assert store.get_person(pb) is None
        assert store.get_person(pc) is not None
        assert store.get_person(pa)["face_count"] == 2

    def test_merge_all_all_stale(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        fa = _seed_face("p1")
        pa = store.create_person(name="Alice", cover_uid="p1", cover_face_id=fa)
        store.assign_face_person(fa, pa)
        headers = _bearer(client)
        r = client.post(f"/api/people/{pa}/merge_all",
                        json={"source_ids": [99999, 88888]}, headers=headers)
        assert r.status_code == 200
        body = r.json()
        assert body["merged_count"] == 0
        assert body["assigned_similar"] == 0
        assert store.get_person(pa) is not None

    def test_merge_all_similar(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        # target + 3 look-alikes sharing identical embeddings (cosine == 1.0),
        # so one call should merge all of them above any reasonable threshold.
        for i in range(4):
            _seed_done_photo(f"p{i}")
        fa = _seed_face("p0", emb=_emb(10))
        pa = store.create_person(name="Alice", cover_uid="p0", cover_face_id=fa)
        store.assign_face_person(fa, pa)
        source_ids = []
        for i in range(1, 4):
            f = _seed_face(f"p{i}", emb=_emb(10))
            pid = store.create_person(name=None, cover_uid=f"p{i}", cover_face_id=f)
            store.assign_face_person(f, pid)
            source_ids.append(pid)
        headers = _bearer(client)
        r = client.post(f"/api/people/{pa}/merge_all_similar",
                        json={"threshold": 0.40}, headers=headers)
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["target_id"] == pa
        assert body["merged_count"] == 3
        assert body["face_count"] == 4
        for pid in source_ids:
            assert store.get_person(pid) is None

    def test_merge_all_similar_none(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        fa = _seed_face("p1", emb=_emb(10))
        pa = store.create_person(name="Alice", cover_uid="p1", cover_face_id=fa)
        store.assign_face_person(fa, pa)
        headers = _bearer(client)
        r = client.post(f"/api/people/{pa}/merge_all_similar",
                        json={"threshold": 0.99}, headers=headers)
        assert r.status_code == 200
        assert r.json()["merged_count"] == 0

    def test_people_duplicates_multiple(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        # 4 identical people should be reported as duplicate pairs.
        for i in range(4):
            _seed_done_photo(f"p{i}")
            f = _seed_face(f"p{i}", emb=_emb(10))
            pid = store.create_person(name=None, cover_uid=f"p{i}", cover_face_id=f)
            store.assign_face_person(f, pid)
        headers = _bearer(client)
        r = client.get("/api/people/duplicates", params={"threshold": 0.40}, headers=headers)
        assert r.status_code == 200
        dups = r.json()["duplicates"]
        assert len(dups) >= 3  # 4 identical people → C(4,2)=6 pairs, all above threshold
        assert all(d["similarity"] > 0.99 for d in dups)

    def test_person_similar_paginated(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        # Target named + 3 identical look-alikes: `/similar` must report the
        # total and page past 50 via offset.
        for i in range(4):
            _seed_done_photo(f"p{i}")
            f = _seed_face(f"p{i}", emb=_emb(10))
            pid = store.create_person(name="Alice" if i == 0 else None,
                                      cover_uid=f"p{i}", cover_face_id=f)
            store.assign_face_person(f, pid)
        headers = _bearer(client)
        r = client.get(f"/api/people/{pid}/similar", params={"threshold": 0.40}, headers=headers)
        assert r.status_code == 200
        assert r.json()["total"] == 3
        assert len(r.json()["similar"]) == 3
        # offset == total → empty page but total preserved
        r2 = client.get(f"/api/people/{pid}/similar",
                        params={"threshold": 0.40, "limit": 2, "offset": 2}, headers=headers)
        assert r2.json()["total"] == 3
        assert len(r2.json()["similar"]) == 1

    def test_person_similar_no_lookalikes(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        fa = _seed_face("p1", emb=_emb(10))
        pa = store.create_person(name="Alice", cover_uid="p1", cover_face_id=fa)
        store.assign_face_person(fa, pa)
        headers = _bearer(client)
        r = client.get(f"/api/people/{pa}/similar", params={"threshold": 0.99}, headers=headers)
        assert r.json()["total"] == 0
        assert r.json()["similar"] == []

    def test_person_similar_excludes_stale_deleted_ids(self, client, password_hash):
        """Ghosts from a stale cached matrix never render or count.

        Simulates the production bug: the cached person-mean matrix still
        references a person deleted by a merge (the sidecar rewrite lags on
        the indexer's debounced schedule). `/similar` must filter those ids
        against live `people` rows so the response never contains
        `person <id> · 0 photos` and `total` reflects only live people.
        """
        _seed_user(password_hash=password_hash)
        for i in range(3):
            _seed_done_photo(f"p{i}")
            f = _seed_face(f"p{i}", emb=_emb(10))
            pid = store.create_person(name="Alice" if i == 0 else None,
                                      cover_uid=f"p{i}", cover_face_id=f)
            store.assign_face_person(f, pid)
        headers = _bearer(client)
        # Warm the cache, then delete one look-alike directly (bypassing the
        # merge endpoints) and re-inject its id into the cached matrix to
        # mimic a stale sidecar that still references the deleted person.
        r = client.get(f"/api/people/{pid}/similar", params={"threshold": 0.40}, headers=headers)
        assert r.json()["total"] == 2
        with store.get_conn() as conn:
            conn.execute("DELETE FROM people WHERE id=?", (pid,))
        # Re-inject the deleted id into the cached matrix (stale sidecar).
        pids, M = store.person_mean_matrix_from_cache()
        store._person_means_matrix = (
            np.concatenate([pids, np.array([pid], dtype=np.int64)]),
            np.concatenate([M, M[:1]], axis=0),
        )
        r = client.get(f"/api/people/{pid}/similar", params={"threshold": 0.40}, headers=headers)
        body = r.json()
        assert body["total"] == 2
        assert all(s["person_id"] != pid for s in body["similar"])
        assert all(s["photo_count"] > 0 for s in body["similar"])

    def test_suggested_merges_named_first(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        # One named person + 4 identical anonymous clusters. The named person
        # has 4 look-alikes (candidate_count 4); every anonymous one has 5.
        # The named row must rank first, carry top_scores, and slicing must
        # paginate with a correct total + named count.
        for i in range(5):
            _seed_done_photo(f"p{i}")
            f = _seed_face(f"p{i}", emb=_emb(10))
            name = "Alice" if i == 0 else None
            pid = store.create_person(name=name, cover_uid=f"p{i}", cover_face_id=f)
            store.assign_face_person(f, pid)
        headers = _bearer(client)
        r = client.get("/api/people/suggested-merges", params={"threshold": 0.40}, headers=headers)
        assert r.status_code == 200
        body = r.json()
        assert body["total"] == 5
        assert body["named"] == 1
        assert body["people"][0]["name"] == "Alice"
        assert body["people"][0]["candidate_count"] == 4
        assert body["people"][0]["top_scores"][0] > 0.99
        # Pagination slices the cached ranking.
        r2 = client.get("/api/people/suggested-merges",
                        params={"threshold": 0.40, "limit": 2, "offset": 1}, headers=headers)
        body2 = r2.json()
        assert body2["total"] == 5
        assert len(body2["people"]) == 2

    def test_name_suggestions_confirm_and_reject(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        pids = []
        for i, name in enumerate(["Alice", None, None]):
            _seed_done_photo(f"p{i}")
            f = _seed_face(f"p{i}", emb=_emb(10))
            pids.append(store.create_person(name=name, cover_uid=f"p{i}", cover_face_id=f))
            store.assign_face_person(f, pids[-1])
        alice, yes, no = pids
        headers = _bearer(client)

        def clusters():
            body = client.get("/api/people/name-suggestions", headers=headers).json()
            return sorted(c["person_id"] for p in body["people"] for c in p["clusters"]), body["clusters"]

        assert clusters() == ([yes, no], 2)
        bad = client.post(f"/api/people/{alice}/reject", json={"source_ids": ["x"]}, headers=headers)
        assert bad.status_code == 400
        assert client.post("/api/people/9999/reject", json={"source_ids": [no]}, headers=headers).status_code == 404
        r = client.post(f"/api/people/{alice}/reject", json={"source_ids": [no, 9999]}, headers=headers)
        assert r.json()["rejected"] == 1
        assert clusters() == ([yes], 1)
        merged = client.post(f"/api/people/{alice}/merge_all", json={"source_ids": [yes]}, headers=headers).json()
        assert merged["merged_count"] == 1
        assert clusters() == ([], 0)
        assert client.get("/api/people/name-suggestions").status_code == 401

    def test_suggested_merges_cached(self, client, password_hash, monkeypatch):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        _seed_done_photo("p2")
        fa = _seed_face("p1", emb=_emb(10))
        _seed_face("p2", emb=_emb(10))
        pa = store.create_person(name="Alice", cover_uid="p1", cover_face_id=fa)
        store.assign_face_person(fa, pa)
        headers = _bearer(client)
        client.get("/api/people/suggested-merges", params={"threshold": 0.40}, headers=headers)
        assert 0.40 in api._suggested_cache
        # Mutations invalidate the per-threshold ranking.
        api._invalidate_dups_cache()
        assert api._suggested_cache == {}

    def test_face_suggest(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        _seed_done_photo("p2")
        fa = _seed_face("p1", emb=_emb(10))
        fb = _seed_face("p2", emb=_emb(10))
        pa = store.create_person(name="Alice", cover_uid="p1", cover_face_id=fa)
        store.assign_face_person(fa, pa)
        headers = _bearer(client)
        r = client.get(f"/api/faces/{fb}/suggest", headers=headers)
        assert r.status_code == 200
        assert r.json()["suggestions"][0]["person_id"] == pa

    def test_face_suggest_with_more_people_than_limit(self, client, password_hash):
        # Regression: indexing the full ranking with a top-N mask raised
        # IndexError (HTTP 500) as soon as people outnumbered `limit`.
        _seed_user(password_hash=password_hash)
        for i in range(8):
            uid = f"s{i}"
            _seed_done_photo(uid)
            face = _seed_face(uid, emb=_emb(20 + i))
            person = store.create_person(name=f"P{i}", cover_uid=uid, cover_face_id=face)
            store.assign_face_person(face, person)
        _seed_done_photo("probe")
        probe = _seed_face("probe", emb=_emb(23))
        r = client.get(f"/api/faces/{probe}/suggest", params={"limit": 5}, headers=_bearer(client))
        assert r.status_code == 200
        assert 1 <= len(r.json()["suggestions"]) <= 5

    def test_people_duplicates_cache_is_keyed_by_parameters(self, client, password_hash, monkeypatch):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        calls = []

        def payload(threshold, limit):
            calls.append((threshold, limit))
            return {"threshold": threshold, "limit": limit}

        monkeypatch.setattr(api, "_dups_payload", payload)
        api._dups_cache = None
        a = client.get("/api/people/duplicates", params={"threshold": 0.4}, headers=headers).json()
        b = client.get("/api/people/duplicates", params={"threshold": 0.7}, headers=headers).json()
        client.get("/api/people/duplicates", params={"threshold": 0.7}, headers=headers)
        assert (a["threshold"], b["threshold"]) == (0.4, 0.7)
        assert len(calls) == 2

    def test_suggested_merges_cache_is_bounded(self, client, password_hash, monkeypatch):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        monkeypatch.setattr(api, "_suggested_rows", lambda threshold: [])
        for i in range(40):
            client.get("/api/people/suggested-merges", params={"threshold": 0.3 + i * 0.0137}, headers=headers)
        assert len(api._suggested_cache) <= 8


class TestStaleCacheDoesNotStealFaces:
    def test_bulk_assign_skips_faces_already_assigned(self, tmp_db):
        store.upsert_photos([{"uid": "g1", "name": "g1", "media_type": "image/jpeg", "capture_time": 1}])
        taken = _seed_face("g1", emb=_emb(1))
        free = _seed_face("g1", emb=_emb(2))
        alice = store.create_person(name="Alice", cover_uid="g1", cover_face_id=taken)
        bob = store.create_person(name="Bob", cover_uid="g1", cover_face_id=free)
        store.assign_face_person(taken, alice)
        changed = store.assign_faces_person_bulk([taken, free], bob, only_unassigned=True)
        assert changed == 1
        with store.get_conn() as c:
            rows = dict(c.execute("SELECT id, person_id FROM faces").fetchall())
        assert rows[taken] == alice and rows[free] == bob

    def test_error_marks_consume_the_retry_budget(self, tmp_db):
        store.upsert_photos([{"uid": "e1", "name": "e1", "media_type": "image/jpeg", "capture_time": 1}])
        for _ in range(3):
            store.set_photo_error("e1", "boom")
        store.set_photos_error(["e1"], "boom")
        with store.get_conn() as c:
            assert c.execute("SELECT retry_count FROM photos WHERE uid='e1'").fetchone()[0] == 4


# --- search ---------------------------------------------------------------


class TestSearch:
    def test_search(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        store.insert_clip("p1", _emb(5).tobytes())
        monkeypatch.setattr(api, "embed_text", lambda text, *_a: _emb(5))
        headers = _bearer(client)
        r = client.get("/api/search", params={"q": "beach"}, headers=headers)
        assert r.status_code == 200
        results = r.json()["results"]
        assert results[0]["uid"] == "p1"
        assert results[0]["score"] > 0.9

    def test_search_skips_archived_and_hidden(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("keep")
        _seed_done_photo("arch", archived=1)
        _seed_done_photo("hid", hidden=1)
        for uid in ("keep", "arch", "hid"):
            store.insert_clip(uid, _emb(5).tobytes())
        monkeypatch.setattr(api, "embed_text", lambda text, *_a: _emb(5))
        headers = _bearer(client)
        r = client.get("/api/search", params={"q": "beach"}, headers=headers)
        assert [p["uid"] for p in r.json()["results"]] == ["keep"]

    def test_search_offset_pages_without_overlap(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        for i in range(7):
            _seed_done_photo(f"p{i}", archived=1 if i == 2 else 0)
            store.insert_clip(f"p{i}", _emb(i).tobytes())
        monkeypatch.setattr(api, "embed_text", lambda text, *_a: _emb(5))
        headers = _bearer(client)
        pages = [
            [p["uid"] for p in client.get("/api/search", params={"q": "x", "limit": 2, "offset": off},
                                          headers=headers).json()["results"]]
            for off in (0, 2, 4, 6)
        ]
        flat = [u for page in pages for u in page]
        assert len(flat) == 6 and len(set(flat)) == 6
        assert "p2" not in flat
        assert pages[-1] == []

    def test_search_empty_query(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        assert client.get("/api/search", params={"q": "  "}, headers=headers).status_code == 400

    def test_search_clip_failure(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        monkeypatch.setattr(api, "embed_text", lambda text, *_a: (_ for _ in ()).throw(RuntimeError("boom")))
        headers = _bearer(client)
        assert client.get("/api/search", params={"q": "beach"}, headers=headers).status_code == 503

    def test_search_empty_matrix(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        monkeypatch.setattr(api, "embed_text", lambda text, *_a: _emb(5))
        headers = _bearer(client)
        r = client.get("/api/search", params={"q": "beach"}, headers=headers)
        assert r.json() == {"results": [], "total": 0}

    def test_search_limit_clamped(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        for i in range(3):
            _seed_done_photo(f"p{i}")
            store.insert_clip(f"p{i}", _emb(i).tobytes())
        monkeypatch.setattr(api, "embed_text", lambda text, *_a: _emb(5))
        headers = _bearer(client)
        r = client.get("/api/search", params={"q": "beach", "limit": 10**6}, headers=headers)
        assert r.status_code == 200
        assert len(r.json()["results"]) == 3
        r = client.get("/api/search", params={"q": "beach", "limit": 0}, headers=headers)
        assert r.status_code == 200
        assert len(r.json()["results"]) == 1

    def test_search_face_limit_clamped(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        for i in range(3):
            _seed_done_photo(f"p{i}")
            _seed_face(f"p{i}", emb=_emb(i))
        monkeypatch.setattr(api, "embed_query_face", lambda bgr: _emb(5))
        headers = _bearer(client)
        r = client.post("/api/search/face", files={"file": ("face.jpg", _jpeg_bytes(), "image/jpeg")},
                        params={"limit": 10**6}, headers=headers)
        assert r.status_code == 200
        assert len(r.json()["results"]) == 3
        r = client.post("/api/search/face", files={"file": ("face.jpg", _jpeg_bytes(), "image/jpeg")},
                        params={"limit": 0}, headers=headers)
        assert r.status_code == 200
        assert len(r.json()["results"]) == 1

    def test_search_face(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        fa = _seed_face("p1", emb=_emb(10))
        pid = store.create_person(name="Alice", cover_uid="p1", cover_face_id=fa)
        store.assign_face_person(fa, pid)
        monkeypatch.setattr(api, "embed_query_face", lambda bgr: _emb(10))
        headers = _bearer(client)
        r = client.post("/api/search/face", files={"file": ("face.jpg", _jpeg_bytes(), "image/jpeg")},
                        headers=headers)
        assert r.status_code == 200
        results = r.json()["results"]
        assert results[0]["uid"] == "p1"

    def test_search_face_no_face(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        monkeypatch.setattr(api, "embed_query_face", lambda bgr: None)
        headers = _bearer(client)
        r = client.post("/api/search/face", files={"file": ("face.jpg", _jpeg_bytes(), "image/jpeg")},
                        headers=headers)
        assert r.status_code == 404

    def test_topk_window_matches_full_argsort(self):
        # _topk_indices must return the same survivors (sorted) as the full
        # np.argsort walk it replaces, across a range of k values.
        rng = np.random.default_rng(7)
        scores = (rng.permutation(20_000) + 1).astype(np.float32)
        for k in (1, 8, 200, 5_000, 20_000, 40_000):
            got = api._topk_indices(scores, k)
            want = np.argsort(-scores)[: min(k, scores.size)]
            assert got.tolist() == want.tolist()

    def test_topk_window_empty_and_oversized(self):
        scores = np.flip(np.arange(120, dtype=np.float32) + 1)
        assert api._topk_indices(scores, 5).tolist() == [0, 1, 2, 3, 4]
        assert api._topk_indices(scores, 10_000).tolist() == list(range(120))
        assert api._topk_indices(scores, 0).size == 0
        assert api._topk_indices(np.empty(0, dtype=np.float32), 5).size == 0

    def test_face_search_dedupes_beyond_topk_window(self, monkeypatch):
        # Photo p0 contributes 14 near-top faces; that alone exhausts the
        # top-(limit*slack) window, so the exact tail scan must supply the
        # remaining distinct photos. Results must equal the full-argsort walk.
        mat = np.zeros((18, 16), dtype=np.float32)
        uids = []
        row = 0
        for i in range(14):  # p0: 14 high-scoring faces
            mat[row, 15] = 0.90 - i * 0.01
            uids.append("p0")
            row += 1
        for i, score in enumerate((0.60, 0.50, 0.40, 0.30)):
            mat[row, 15] = score
            uids.append(f"p{i + 1}")
            row += 1
        monkeypatch.setattr(api, "_embedding_cache_data",
                            lambda: {"mat": mat, "photo_uids": uids})
        photos = {uid: {"uid": uid} for uid in ("p0", "p1", "p2", "p3", "p4")}
        monkeypatch.setattr(api, "get_photos_batch",
                            lambda u: {uid: photos[uid] for uid in u if uid in photos})
        monkeypatch.setattr(api, "favorite_uids", lambda user_id, uids_: set())
        monkeypatch.setattr(api, "face_counts_for_photos", lambda uids_: {})

        emb = np.zeros(16, dtype=np.float32)
        emb[15] = 1.0
        out = api._face_similarity(emb, limit=4, user_id=1)
        scores = mat @ emb
        ref = []
        seen = set()
        for i in np.argsort(-scores):
            uid = uids[i]
            if uid in seen:
                continue
            seen.add(uid)
            ref.append((uid, float(scores[i])))
            if len(ref) >= 4:
                break
        got = [(r["uid"], r["score"]) for r in out["results"]]
        assert got == ref
        assert [uid for uid, _ in got] == ["p0", "p1", "p2", "p3"]


# --- admin ----------------------------------------------------------------


class TestAdmin:
    def _seed_admin(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        return _bearer(client)

    def test_admin_users_list(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        r = client.get("/api/admin/users", headers=headers)
        assert r.status_code == 200
        assert r.json()["users"][0]["username"] == "admin"

    def test_admin_users_read_role_forbidden(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_user("reader", "read", password_hash)
        headers = _bearer(client, "reader")
        assert client.get("/api/admin/users", headers=headers).status_code == 403

    def test_admin_create_user(self, client, monkeypatch, password_hash):
        headers = self._seed_admin(client, password_hash)
        monkeypatch.setattr(api, "hash_password", lambda pw: f"h:{pw}")
        r = client.post("/api/admin/users", json={"username": "bob", "password": "password123",
                                                  "role": "write"}, headers=headers)
        assert r.status_code == 200
        assert r.json()["user"]["role"] == "write"

    def test_admin_create_user_validation(self, client, monkeypatch, password_hash):
        headers = self._seed_admin(client, password_hash)
        assert client.post("/api/admin/users", json={"username": "x", "password": "password123"},
                           headers=headers).status_code == 400
        assert client.post("/api/admin/users", json={"username": "bob", "password": "short"},
                           headers=headers).status_code == 400
        assert client.post("/api/admin/users", json={"username": "bob", "password": "password123",
                                                     "role": "superuser"}, headers=headers).status_code == 400
        # bcrypt 5.0+ raises ValueError past 72 bytes (#197) — must be a
        # clean 400, not an unhandled 500.
        assert client.post("/api/admin/users", json={"username": "bob", "password": "a" * 73},
                           headers=headers).status_code == 400

    def test_admin_update_user_password_over_72_bytes_rejected(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        uid = _seed_user("bob", "read", password_hash)
        r = client.patch(f"/api/admin/users/{uid}", json={"password": "a" * 73}, headers=headers)
        assert r.status_code == 400

    def test_admin_update_user(self, client, monkeypatch, password_hash):
        headers = self._seed_admin(client, password_hash)
        uid = _seed_user("bob", "read", password_hash)
        monkeypatch.setattr(api, "hash_password", lambda pw: f"h:{pw}")
        r = client.patch(f"/api/admin/users/{uid}", json={"role": "write", "disabled": True},
                         headers=headers)
        assert r.status_code == 200
        assert r.json()["user"]["disabled"] is True

    def test_admin_update_user_404(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        assert client.patch("/api/admin/users/999", json={"role": "write"}, headers=headers).status_code == 404

    def test_admin_delete_user(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        uid = _seed_user("bob", "read", password_hash)
        r = client.delete(f"/api/admin/users/{uid}", headers=headers)
        assert r.status_code == 200
        assert store.get_user_by_id(uid) is None

    def test_admin_cannot_delete_last_admin(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        admin_uid = store.get_user_by_username("admin")["id"]
        assert client.delete(f"/api/admin/users/{admin_uid}", headers=headers).status_code == 400

    def test_admin_revoke_user_tokens(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        uid = _seed_user("bob", "read", password_hash)
        token = store.issue_token(uid, "access", 3600, user_agent="t", ip="1.2.3.4")
        r = client.post(f"/api/admin/users/{uid}/logout", headers=headers)
        assert r.status_code == 200
        assert r.json()["revoked"] == 1
        assert store.lookup_token(token) is None

    def test_admin_overview(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        r = client.get("/api/admin/overview", headers=headers)
        assert r.status_code == 200
        assert "server" in r.json()

    def test_admin_backup(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        r = client.post("/api/admin/backup", headers=headers)
        assert r.status_code == 200
        assert r.json()["name"].startswith("index-")

    def test_admin_backups_list(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        admin.snapshot_backup()
        r = client.get("/api/admin/backups", headers=headers)
        assert r.status_code == 200
        assert len(r.json()) == 1

    def test_admin_backups_delete(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        res = admin.snapshot_backup()
        r = client.delete(f"/api/admin/backups/{res['name']}", headers=headers)
        assert r.status_code == 200
        assert client.get("/api/admin/backups", headers=headers).json() == []

    def test_admin_backups_prune(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        admin.snapshot_backup()
        r = client.post("/api/admin/backups/prune", json={"keep": 5}, headers=headers)
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_admin_schedule_get_set(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        r = client.put("/api/admin/schedule", json={"enabled": True, "hour": 3, "minute": 30, "keep": 7},
                       headers=headers)
        assert r.status_code == 200
        assert r.json()["enabled"] is True
        r2 = client.get("/api/admin/schedule", headers=headers)
        assert r2.json()["keep"] == 7

    def test_admin_schedule_rejects_invalid_fields(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        r = client.put("/api/admin/schedule", json={"hour": 99}, headers=headers)
        assert r.status_code == 400
        assert "hour" in r.json()["detail"]
        r2 = client.put("/api/admin/schedule", json={"hour": 99, "minute": -1, "keep": 0},
                        headers=headers)
        assert r2.status_code == 400
        assert r2.json()["detail"] == "invalid schedule fields: hour, minute, keep"
        # rejected write must not have changed the stored schedule
        assert client.get("/api/admin/schedule", headers=headers).json()["hour"] == 3

    def test_admin_sync(self, client, monkeypatch, password_hash):
        headers = self._seed_admin(client, password_hash)
        monkeypatch.setattr(
            api, "_indexer_proxy_json",
            lambda method, path, body=None: {"last_sync": 1, "threads": {}, "config": {}},
        )
        assert client.get("/api/admin/sync", headers=headers).status_code == 200
        assert client.post("/api/admin/sync/trigger", headers=headers).status_code == 200
        assert client.put("/api/admin/sync", json={"tip_size": 20}, headers=headers).status_code == 200

    def test_admin_checks(self, client, monkeypatch, password_hash):
        headers = self._seed_admin(client, password_hash)
        admin.snapshot_backup()
        monkeypatch.setattr(admin, "_bridge_reachability",
                            lambda: {"name": "Bridge reachable", "ok": True, "status": "ok", "detail": ""})
        monkeypatch.setattr(admin, "_bridge_cache_health",
                            lambda recent_full_res_failures=0: {"name": "Bridge cache", "ok": True,
                                                                "status": "ok", "detail": ""})
        r = client.post("/api/admin/checks", headers=headers)
        assert r.status_code == 200
        body = r.json()
        assert body["passed"] == body["total"]
        assert body["total"] == 8

    def test_admin_gc_empty_people(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        with store.get_conn() as conn:
            conn.execute("UPDATE people SET created=1000 WHERE id=?",
                         (store.create_person(None, None, None),))
        r = client.post("/api/admin/people/gc-empty", headers=headers)
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["deleted"] == 1
        # idempotent: nothing left to sweep
        assert client.post("/api/admin/people/gc-empty", headers=headers).json()["deleted"] == 0

    def test_admin_gc_empty_people_read_role_forbidden(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_user("reader", "read", password_hash)
        headers = _bearer(client, "reader")
        assert client.post("/api/admin/people/gc-empty", headers=headers).status_code == 403

    def test_admin_bridge_cache(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        assert client.get("/api/admin/bridge/cache", headers=headers).status_code == 200
        assert client.post("/api/admin/bridge/cache/clear", headers=headers).status_code == 200

    def test_admin_schedule_read_role_forbidden(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_user("reader", "read", password_hash)
        headers = _bearer(client, "reader")
        assert client.get("/api/admin/schedule", headers=headers).status_code == 403


class TestDemoDisableAdminUserManagement:
    """Mirrors the demo_disable_backups pattern: 404 every /api/admin/users*
    route when the flag is on, regardless of admin auth."""

    _ENDPOINTS = [
        ("GET",   "/api/admin/users",                None),
        ("POST",  "/api/admin/users",                {"username": "alice", "password": "password123"}),
        ("PATCH", "/api/admin/users/1",              {"role": "write"}),
        ("DELETE","/api/admin/users/1",              None),
        ("POST",  "/api/admin/users/1/logout",       None),
    ]

    def _seed_admin(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        return _bearer(client)

    def test_endpoints_work_when_flag_off(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        # Sanity: with the flag at its default, the routes work as before.
        assert client.get("/api/admin/users", headers=headers).status_code == 200

    def test_endpoints_404_when_flag_on(self, client, monkeypatch, password_hash):
        # Patch the symbol on api.py — that's the reference the route body
        # captures at import time.
        monkeypatch.setattr(api, "demo_disable_admin_user_management", lambda: True)
        headers = self._seed_admin(client, password_hash)
        for method, path, json_body in self._ENDPOINTS:
            method_fn = getattr(client, method.lower())
            kwargs = {"headers": headers}
            if json_body is not None:
                kwargs["json"] = json_body
            r = method_fn(path, **kwargs)
            assert r.status_code == 404, (method, path, r.status_code, r.text)

    def test_endpoints_404_under_hardening_mode(self, client, monkeypatch, password_hash):
        # When DEMO_HARDENING_MODE is on and the env var is unset, the
        # hardening override flips the flag to its safe value (True).
        monkeypatch.delenv("DEMO_DISABLE_ADMIN_USER_MANAGEMENT", raising=False)
        monkeypatch.setenv("DEMO_HARDENING_MODE", "1")
        headers = self._seed_admin(client, password_hash)
        r = client.get("/api/admin/users", headers=headers)
        assert r.status_code == 404

    def test_explicit_opt_out_wins_over_hardening_mode(self, client, monkeypatch, password_hash):
        # An explicit DEMO_DISABLE_ADMIN_USER_MANAGEMENT=0 keeps the routes
        # accessible even when hardening mode is on.
        monkeypatch.setenv("DEMO_HARDENING_MODE", "1")
        monkeypatch.setenv("DEMO_DISABLE_ADMIN_USER_MANAGEMENT", "0")
        headers = self._seed_admin(client, password_hash)
        r = client.get("/api/admin/users", headers=headers)
        assert r.status_code == 200

    def test_self_routes_still_work_when_flag_on(self, client, monkeypatch, password_hash):
        # The fix only gates *user management*. Self-service routes like
        # /api/auth/me and /api/auth/logout must still work so an admin
        # who's already logged in can inspect their own account and sign
        # out of their own devices.
        monkeypatch.setattr(api, "demo_disable_admin_user_management", lambda: True)
        headers = self._seed_admin(client, password_hash)
        assert client.get("/api/auth/me", headers=headers).status_code == 200
        assert client.post("/api/auth/logout", headers=headers).status_code == 200


class TestDemoDisableAdminArea:
    """DEMO_DISABLE_ADMIN_AREA 404s every /api/admin/* route plus the
    self-service password / 2FA routes, regardless of admin auth."""

    _ENDPOINTS = [
        ("GET",   "/api/admin/overview",              None),
        ("GET",   "/api/admin/schedule",              None),
        ("PUT",   "/api/admin/schedule",              {"enabled": True}),
        ("GET",   "/api/admin/sync",                  None),
        ("PUT",   "/api/admin/sync",                  {"enabled": True}),
        ("POST",  "/api/admin/sync/trigger",          None),
        ("POST",  "/api/admin/checks",                None),
        ("POST",  "/api/admin/people/gc-empty",       None),
        ("GET",   "/api/admin/bridge/cache",          None),
        ("POST",  "/api/admin/bridge/cache/clear",    None),
        ("POST",  "/api/auth/password",               {"current_password": "x", "new_password": "y" * 8}),
        ("POST",  "/api/auth/2fa/setup",              None),
        ("POST",  "/api/auth/2fa/confirm",            {"code": "123456"}),
        ("POST",  "/api/auth/2fa/disable",            {"code": "123456"}),
    ]

    def _seed_admin(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        return _bearer(client)

    def test_endpoints_work_when_flag_off(self, client, password_hash):
        headers = self._seed_admin(client, password_hash)
        # Sanity: with the flag at its default, the routes work as before.
        assert client.get("/api/admin/overview", headers=headers).status_code == 200

    def test_endpoints_404_when_flag_on(self, client, monkeypatch, password_hash):
        # Patch the symbol on api.py — that's the reference the route body
        # captures at import time.
        monkeypatch.setattr(api, "demo_disable_admin_area", lambda: True)
        headers = self._seed_admin(client, password_hash)
        for method, path, json_body in self._ENDPOINTS:
            method_fn = getattr(client, method.lower())
            kwargs = {"headers": headers}
            if json_body is not None:
                kwargs["json"] = json_body
            r = method_fn(path, **kwargs)
            assert r.status_code == 404, (method, path, r.status_code, r.text)

    def test_endpoints_404_under_hardening_mode(self, client, monkeypatch, password_hash):
        # When DEMO_HARDENING_MODE is on and the env var is unset, the
        # hardening override flips the flag to its safe value (True).
        monkeypatch.delenv("DEMO_DISABLE_ADMIN_AREA", raising=False)
        monkeypatch.setenv("DEMO_HARDENING_MODE", "1")
        headers = self._seed_admin(client, password_hash)
        r = client.get("/api/admin/overview", headers=headers)
        assert r.status_code == 404

    def test_explicit_opt_out_wins_over_hardening_mode(self, client, monkeypatch, password_hash):
        # An explicit DEMO_DISABLE_ADMIN_AREA=0 keeps the routes accessible
        # even when hardening mode is on.
        monkeypatch.setenv("DEMO_HARDENING_MODE", "1")
        monkeypatch.setenv("DEMO_DISABLE_ADMIN_AREA", "0")
        headers = self._seed_admin(client, password_hash)
        r = client.get("/api/admin/overview", headers=headers)
        assert r.status_code == 200

    def test_self_routes_still_work_when_flag_on(self, client, monkeypatch, password_hash):
        # The fix only gates the admin area + self-service account mutation.
        # Login, refresh, /api/auth/me, logout, and the public /api/status
        # must still work so the demo keeps functioning.
        monkeypatch.setattr(api, "demo_disable_admin_area", lambda: True)
        headers = self._seed_admin(client, password_hash)
        assert client.get("/api/auth/me", headers=headers).status_code == 200
        assert client.post("/api/auth/logout", headers=headers).status_code == 200
        assert client.get("/api/status").status_code == 200
        assert client.get("/api/status", headers=headers).status_code == 200


class TestCompression:
    """HTTP compression middleware: gzip JSON/UI responses, skip binary media."""

    def test_json_compressed(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        for i in range(5):
            _seed_done_photo(f"p{i}", capture_time=1700000000 + i)
        headers = _bearer(client)
        headers["Accept-Encoding"] = "gzip"
        r = client.get("/api/photos", headers=headers)
        assert r.status_code == 200
        assert r.headers.get("content-encoding") == "gzip"
        assert "accept-encoding" in r.headers.get("vary", "").lower()
        assert len(r.json()["photos"]) == 5

    def test_binary_not_compressed(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        headers = _bearer(client)
        headers["Accept-Encoding"] = "gzip"
        r = client.get("/api/photos/p1/thumb", headers=headers)
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/webp"
        assert "content-encoding" not in r.headers

    def test_small_json_passthrough(self, client):
        r = client.get("/api/auth/limits", headers={"Accept-Encoding": "gzip"})
        assert r.status_code == 200
        assert r.json() == {"min_username": 2, "min_password": 8, "max_password": 72}
        assert "content-encoding" not in r.headers

    def test_no_accept_encoding_no_compression(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        headers = _bearer(client)
        headers["Accept-Encoding"] = "identity"
        r = client.get("/api/photos", headers=headers)
        assert r.status_code == 200
        assert "content-encoding" not in r.headers

    def test_streaming_response_compressed(self):
        """Streaming JSON responses are gzipped chunk-by-chunk."""
        import asyncio

        from gzip_middleware import CompressionMiddleware

        async def app(scope, receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": b'{"a": ' + b"1" * 2000, "more_body": True})
            await send({"type": "http.response.body", "body": b"}", "more_body": False})

        messages = []

        async def send(message):
            messages.append(message)

        scope = {"type": "http", "headers": [(b"accept-encoding", b"gzip")]}
        asyncio.run(CompressionMiddleware(app, minimum_size=1)(scope, None, send))
        start = messages[0]
        headers = dict(start["headers"])
        assert headers[b"content-encoding"] == b"gzip"
        assert b"content-length" not in headers
        assert b"accept-encoding" in headers[b"vary"].lower()
        # Both body chunks were compressed.
        assert messages[1]["body"] != b'{"a": ' + b"1" * 2000
        assert messages[2]["body"] != b"}"

    def test_pathsend_passthrough(self):
        """pathsend responses are forwarded uncompressed."""
        import asyncio

        from gzip_middleware import CompressionMiddleware

        async def app(scope, receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.pathsend", "path": "/tmp/x"})

        messages = []

        async def send(message):
            messages.append(message)

        scope = {"type": "http", "headers": [(b"accept-encoding", b"gzip")]}
        asyncio.run(CompressionMiddleware(app, minimum_size=1)(scope, None, send))
        assert messages[0]["type"] == "http.response.start"
        assert messages[1]["type"] == "http.response.pathsend"
        assert b"content-encoding" not in dict(messages[0]["headers"])


class TestTTLCacheSingleFlight:
    """TTL caches use double-checked locking: when N threads hit an expired
    cache at once, exactly one of them runs the expensive compute."""

    @pytest.fixture(autouse=True)
    def _db(self, app_settings):
        store.init_db()

    def _run_concurrent(self, fn, n: int = 20) -> None:
        barrier = threading.Barrier(n)
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                barrier.wait(timeout=10)
                fn()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert errors == []

    def test_cached_stats_single_flight(self, monkeypatch):
        api._stats_cache = (time.time() - 1000, {})
        calls = 0

        def fake_stats() -> dict:
            nonlocal calls
            calls += 1
            time.sleep(0.05)
            return {"ok": True}

        monkeypatch.setattr(api, "stats", fake_stats)
        self._run_concurrent(api._cached_stats)
        assert calls == 1
        assert api._stats_cache[1] == {"ok": True}

    def test_cached_bridge_health_single_flight(self, monkeypatch):
        api._bridge_health_cache = (time.time() - 1000, (False, False))
        calls = 0

        class FakeBridge:
            def health(self):
                nonlocal calls
                calls += 1
                time.sleep(0.05)
                return {"ok": True, "loggedIn": True}

        monkeypatch.setattr(api, "get_bridge", lambda: FakeBridge())
        self._run_concurrent(api._cached_bridge_health)
        assert calls == 1
        assert api._bridge_health_cache[1] == (True, True)

    def test_people_all_cached_single_flight(self, monkeypatch):
        api._people_cache = OrderedDict([(None, (time.time() - 1000, []))])
        calls = 0

        def fake_all_people(q=None):
            nonlocal calls
            calls += 1
            time.sleep(0.05)
            return []

        monkeypatch.setattr(api, "all_people", fake_all_people)
        self._run_concurrent(api._people_all_cached)
        assert calls == 1
        assert api._people_cache.get(None) is not None

    def test_people_filtered_single_flight(self, monkeypatch):
        api._people_cache = OrderedDict([("foo", (time.time() - 1000, []))])
        calls = 0

        def fake_all_people(q=None):
            nonlocal calls
            calls += 1
            time.sleep(0.05)
            return []

        monkeypatch.setattr(api, "all_people", fake_all_people)
        self._run_concurrent(lambda: api.api_people(limit=10, offset=0, q="foo"))
        assert calls == 1
        assert api._people_cache.get("foo") is not None

    def test_duplicates_single_flight(self, monkeypatch):
        api._dups_cache = (time.time() - 1000, {})
        people = [
            {"id": 1, "name": "A", "cover_uid": "p1", "cover_face_id": None,
             "face_count": 1, "photo_count": 1, "cover_url": None},
            {"id": 2, "name": "B", "cover_uid": "p2", "cover_face_id": None,
             "face_count": 1, "photo_count": 1, "cover_url": None},
        ]
        calls = 0
        monkeypatch.setattr(api, "_people_all_cached", lambda: people)

        def fake_means():
            nonlocal calls
            calls += 1
            time.sleep(0.05)
            return {1: _emb(0), 2: np.zeros(512, dtype=np.float32)}

        monkeypatch.setattr(api, "person_mean_embeddings_from_cache", fake_means)
        self._run_concurrent(api.api_people_duplicates)
        assert calls == 1
        assert api._dups_cache[1] == {"duplicates": []}

    # Regression coverage for the #108-split cache-invalidation bug lives in
    # tests/test_api_state.py::TestInvalidateCachesMutateApiNamespace,
    # parametrized over every cache instead of ad hoc per-cache tests here.

    def test_photo_duplicates_single_flight(self, monkeypatch):
        api._photo_dups_cache = None
        calls = 0

        def fake_duplicate_groups(limit=500):
            nonlocal calls
            calls += 1
            time.sleep(0.05)
            return []

        monkeypatch.setattr(api, "duplicate_groups", fake_duplicate_groups)
        self._run_concurrent(lambda: api._duplicate_groups_cached(200))
        assert calls == 1
        assert list(api._photo_dups_cache[1]) == [200]
        # page sizes are keyed separately, so a new limit recomputes once and
        # later hits are served from the cache.
        assert api._duplicate_groups_cached(500) is api._photo_dups_cache[1][500]
        assert calls == 2
        assert api._duplicate_groups_cached(200) is api._photo_dups_cache[1][200]
        assert calls == 2

    def test_clip_matrix_single_flight(self, monkeypatch):
        api._clip_cache = (time.time() - 1000, 1, ["p1"], np.zeros((1, 512), dtype=np.float32))
        api._clip_cache_model = "clip"
        sidecar_calls = 0

        def fake_clip_count(*_a) -> int:
            return 2

        def fake_sidecar(*_a):
            nonlocal sidecar_calls
            sidecar_calls += 1
            time.sleep(0.05)
            return ["p1", "p2"], np.zeros((2, 512), dtype=np.float32)

        monkeypatch.setattr(api, "clip_count", fake_clip_count)
        monkeypatch.setattr(api, "read_clip_sidecar", fake_sidecar)
        self._run_concurrent(api._get_clip_matrix)
        assert sidecar_calls == 1

    def test_clip_matrix_warm_hit_skips_count(self, monkeypatch):
        # A fresh cache hit must not open a clip_count() connection at all.
        api._clip_cache = (time.time(), 1, ["p1"], np.zeros((1, 512), dtype=np.float32))
        api._clip_cache_model = "clip"
        count_calls = 0

        def fake_clip_count(*_a) -> int:
            nonlocal count_calls
            count_calls += 1
            return 1

        monkeypatch.setattr(api, "clip_count", fake_clip_count)
        uids, X = api._get_clip_matrix()
        assert count_calls == 0
        assert uids == ["p1"]
        assert X.shape == (1, 512)


class TestPeopleCacheLru:
    """The /api/people q-cache is an LRU: distinct prefixes coexist, warm
    entries are reused without re-computing, stale entries re-compute, and
    capacity evicts the least-recently-used prefix."""

    _person = {"id": 1, "name": "Alice", "cover_uid": "p1", "cover_face_id": None,
               "face_count": 1, "photo_count": 1, "cover_url": None}

    @pytest.fixture(autouse=True)
    def _db(self, app_settings):
        store.init_db()

    def test_warm_prefix_reuses_cache(self, monkeypatch):
        calls = 0

        def fake_all_people(q=None):
            nonlocal calls
            calls += 1
            return [self._person]

        monkeypatch.setattr(api, "all_people", fake_all_people)
        r1 = api.api_people(limit=10, offset=0, q="al")
        r2 = api.api_people(limit=10, offset=0, q="al")
        assert calls == 1
        assert r1["people"] == r2["people"]
        assert r1["total"] == 1

    def test_distinct_prefixes_evict_lru(self, monkeypatch):
        api._people_cache = OrderedDict()
        seen: list[str | None] = []

        def fake_all_people(q=None):
            seen.append(q)
            return [{**self._person, "name": str(q)}]

        monkeypatch.setattr(api, "all_people", fake_all_people)
        for i in range(api._PEOPLE_CACHE_MAX + 5):
            q = f"prefix-{i}"
            api.api_people(limit=10, offset=0, q=q)
        assert len(api._people_cache) == api._PEOPLE_CACHE_MAX
        # the five oldest prefixes were evicted and will re-compute on touch
        for i in range(5):
            api.api_people(limit=10, offset=0, q=f"prefix-{i}")
        assert seen.count("prefix-0") == 2  # cold again after eviction

    def test_expired_entry_recomputes(self, monkeypatch):
        api._people_cache = OrderedDict([("al", (time.time() - 1000, [self._person]))])
        calls = 0

        def fake_all_people(q=None):
            nonlocal calls
            calls += 1
            return [self._person]

        monkeypatch.setattr(api, "all_people", fake_all_people)
        api.api_people(limit=10, offset=0, q="al")
        assert calls == 1

    def test_distinct_prefixes_do_not_invalidate_each_other(self, monkeypatch):
        calls: list[str] = []

        def fake_all_people(q=None):
            calls.append(q)
            return [{**self._person, "name": str(q)}]

        monkeypatch.setattr(api, "all_people", fake_all_people)
        api.api_people(limit=10, offset=0, q="a")
        api.api_people(limit=10, offset=0, q="al")
        api.api_people(limit=10, offset=0, q="a")
        api.api_people(limit=10, offset=0, q="al")
        assert calls == ["a", "al"]  # each prefix computed exactly once

    def test_invalidate_clears_all_prefixes(self, monkeypatch):
        calls: list[str] = []

        def fake_all_people(q=None):
            calls.append(q)
            return [{**self._person, "name": str(q)}]

        monkeypatch.setattr(api, "all_people", fake_all_people)
        api.api_people(limit=10, offset=0, q="al")
        api._invalidate_people_cache()
        api.api_people(limit=10, offset=0, q="al")
        assert calls == ["al", "al"]




class TestSecurityRegressions:
    """Guards for the invariants that regressed in the api.py split (audit 2026-09)."""

    def test_face_search_upload_cap_413(self, client, monkeypatch, password_hash):
        # F-09: the cap must be enforced without buffering the whole body.
        _seed_user(password_hash=password_hash)
        monkeypatch.setattr(api, "FACE_SEARCH_MAX_UPLOAD_BYTES", 64)
        monkeypatch.setattr(api, "embed_query_face", lambda bgr: _emb(1))
        headers = _bearer(client)
        r = client.post("/api/search/face", files={"file": ("face.jpg", b"x" * 1024, "image/jpeg")},
                        headers=headers)
        assert r.status_code == 413

    def test_huge_offset_is_clamped_not_500(self, tmp_db, monkeypatch, password_hash):
        # A-05: an offset past 64 bits used to reach SQLite and raise OverflowError.
        monkeypatch.setattr(bridge_client, "_bridge", FakeBridge())
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        pid = store.create_person("Ann", "p1")
        _seed_face("p1", person_id=pid)
        huge = 10**30
        with TestClient(api.app, raise_server_exceptions=False) as c:
            headers = _bearer(c)
            for path in ("/api/photos", "/api/people", "/api/faces/unassigned", f"/api/people/{pid}/faces",
                         f"/api/people/{pid}/photos", "/api/photos/archived", "/api/people/suggested-merges",
                         f"/api/people/{pid}/similar"):
                r = c.get(f"{path}?offset={huge}&limit={huge}", headers=headers)
                assert r.status_code < 500, (path, r.status_code, r.text[:200])

    def test_clamp_offset_bounds(self):
        assert api._clamp_offset(-5) == 0
        assert api._clamp_offset(None) == 0
        assert api._clamp_offset(10**30) == api.LIST_MAX_OFFSET
        assert api._clamp_offset(10**30, api.OVERFETCH_MAX_OFFSET) == api.OVERFETCH_MAX_OFFSET

    def test_out_of_range_integer_is_400(self, tmp_db, monkeypatch, password_hash):
        monkeypatch.setattr(bridge_client, "_bridge", FakeBridge())
        _seed_user(password_hash=password_hash)
        huge = 10**30
        with TestClient(api.app, raise_server_exceptions=False) as c:
            headers = _bearer(c)
            for path in (f"/api/people/{huge}/photos", f"/api/people/{huge}/faces", f"/api/faces/{huge}/suggest",
                         f"/api/photos?before={huge}", f"/api/people/{huge}/map"):
                r = c.get(path, headers=headers)
                assert r.status_code < 500, (path, r.status_code, r.text[:200])
            r = c.delete(f"/api/admin/users/{huge}", headers=headers)
            assert r.status_code < 500

    def test_merge_all_caps_source_ids(self, client, password_hash):
        # A-05: an explicit id list is capped like merge_all_similar.
        import api_routes_people
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        target = store.create_person("Ann", "p1")
        headers = _bearer(client)
        too_many = list(range(1000, 1000 + api_routes_people.MERGE_ALL_MAX_SOURCES + 1))
        r = client.post(f"/api/people/{target}/merge_all", json={"source_ids": too_many}, headers=headers)
        assert r.status_code == 400
        assert "at most" in r.json()["detail"]

    def test_merge_all_ignores_boolean_ids(self, client, password_hash):
        # True == 1 in Python: a boolean must not select person 1.
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        first = store.create_person("Ann", "p1")
        _seed_face("p1", person_id=first)
        target = store.create_person("Bob", "p1")
        _seed_face("p1", person_id=target)
        assert first == 1
        headers = _bearer(client)
        r = client.post(f"/api/people/{target}/merge_all", json={"source_ids": [True]}, headers=headers)
        assert r.status_code == 200
        assert r.json()["merged_count"] == 0
        assert store.get_person(first) is not None

    def test_face_search_route_runs_on_threadpool(self):
        import inspect

        import api_routes_search
        assert not inspect.iscoroutinefunction(api_routes_search.api_search_face)

    def test_status_bogus_bearer_hides_config(self, client, password_hash):
        # F-03: presence of a bearer header is not enough.
        _seed_user(password_hash=password_hash)
        r = client.get("/api/status", headers={"Authorization": "Bearer not-a-real-token"})
        assert r.status_code == 200
        assert "config" not in r.json()

    def test_status_refresh_token_hides_config(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        login = client.post("/api/auth/login", json={"username": "admin", "password": "password123"}).json()
        r = client.get("/api/status", headers={"Authorization": f"Bearer {login['refresh_token']}"})
        assert "config" not in r.json()

    def test_status_expired_bearer_hides_config(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        token = headers["Authorization"].split()[1]
        with store.get_conn() as conn:
            conn.execute("UPDATE auth_tokens SET expires_at=0 WHERE token=?", (store._hash_token(token),))
        assert "config" not in client.get("/api/status", headers=headers).json()

    def test_photos_limit_clamped(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        for i in range(3):
            _seed_done_photo(f"p{i}")
        headers = _bearer(client)
        assert client.get("/api/photos", params={"limit": 40000}, headers=headers).status_code == 200
        assert client.get("/api/photos", params={"limit": 0, "offset": -5}, headers=headers).status_code == 200
        assert client.get("/api/faces/unassigned", params={"limit": 10**7}, headers=headers).status_code == 200
        assert client.get("/api/map", params={"limit": 10**7}, headers=headers).status_code == 200

    def test_clamp_helpers(self):
        assert api._clamp_limit(10**9) == api.LIST_MAX_LIMIT
        assert api._clamp_limit(0) == 200
        assert api._clamp_limit(-1, default=50) == 50
        assert api._clamp_offset(-3) == 0
        assert api._clamp_threshold(-1.0) == api.THRESHOLD_MIN
        assert api._clamp_threshold(0.0) == api.THRESHOLD_MIN
        assert api._clamp_threshold(5.0) == 1.0
        assert api._clamp_threshold("abc") == 0.40
        assert api._clamp_threshold(float("nan")) == 0.40
        assert api._clamp_threshold(0.55) == 0.55

    def _seed_orthogonal_people(self, n):
        pids = []
        for i in range(n):
            _seed_done_photo(f"p{i}")
            f = _seed_face(f"p{i}", emb=_emb(i))
            pid = store.create_person(name=None, cover_uid=f"p{i}", cover_face_id=f)
            store.assign_face_person(f, pid)
            pids.append(pid)
        return pids

    def test_merge_all_similar_threshold_floor(self, client, password_hash):
        # Orthogonal embeddings have cosine 0: an unclamped threshold of -1
        # would merge everyone; the floor keeps them apart.
        _seed_user(password_hash=password_hash)
        pids = self._seed_orthogonal_people(4)
        headers = _bearer(client)
        r = client.post(f"/api/people/{pids[0]}/merge_all_similar",
                        json={"threshold": -1, "max_sources": 999999}, headers=headers)
        assert r.status_code == 200
        assert r.json()["merged_count"] == 0
        assert all(store.get_person(p) is not None for p in pids)
        r = client.post(f"/api/people/{pids[0]}/merge_all_similar",
                        json={"threshold": "abc"}, headers=headers)
        assert r.status_code == 200

    def test_merge_all_similar_max_sources_capped(self, client, monkeypatch, password_hash):
        import api_routes_people
        _seed_user(password_hash=password_hash)
        pids = []
        for i in range(5):
            _seed_done_photo(f"p{i}")
            f = _seed_face(f"p{i}", emb=_emb(10))
            pid = store.create_person(name=None, cover_uid=f"p{i}", cover_face_id=f)
            store.assign_face_person(f, pid)
            pids.append(pid)
        monkeypatch.setattr(api_routes_people, "MERGE_ALL_MAX_SOURCES", 2)
        headers = _bearer(client)
        dry = client.post(f"/api/people/{pids[0]}/merge_all_similar",
                          json={"threshold": 0.4, "max_sources": 100, "dry_run": True}, headers=headers).json()
        assert dry["dry_run"] is True and dry["candidate_count"] == 2 and dry["truncated"] is True
        assert all(store.get_person(p) is not None for p in pids)
        r = client.post(f"/api/people/{pids[0]}/merge_all_similar",
                        json={"threshold": 0.4, "max_sources": 100}, headers=headers)
        assert r.json()["merged_count"] == 2
        assert sum(1 for p in pids if store.get_person(p) is not None) == 3

    def test_suggested_merges_threshold_clamped(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        self._seed_orthogonal_people(3)
        headers = _bearer(client)
        r = client.get("/api/people/suggested-merges", params={"threshold": -5}, headers=headers)
        assert r.status_code == 200
        assert r.json()["total"] == 0
        assert api.THRESHOLD_MIN in api._suggested_cache



class TestBodyLimitAndSignCap:
    def test_oversized_json_body_413_before_auth(self, client, monkeypatch):
        big = "x" * (config.settings.max_json_body_bytes + 1)
        r = client.post("/api/auth/login", json={"username": "a", "password": big})
        assert r.status_code == 413

    def test_oversized_chunked_body_413(self, client):
        # No Content-Length: the counting receive wrapper must still trip.
        def gen():
            yield b'{"username":"a","password":"'
            yield b"x" * (config.settings.max_json_body_bytes + 1)
            yield b'"}'
        r = client.post("/api/auth/login", content=gen(), headers={"content-type": "application/json"})
        assert r.status_code == 413

    def test_bad_content_length_400(self, client):
        r = client.post("/api/auth/login", content=b"{}",
                        headers={"content-type": "application/json", "content-length": "abc"})
        assert r.status_code == 400

    def test_face_search_has_its_own_larger_limit(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        monkeypatch.setattr(api, "embed_query_face", lambda bgr: None)
        headers = _bearer(client)
        payload = _jpeg_bytes() + b"\0" * (config.settings.max_json_body_bytes + 10)
        r = client.post("/api/search/face", files={"file": ("face.jpg", payload, "image/jpeg")},
                        headers=headers)
        assert r.status_code in (400, 404)  # parsed, not 413 from the JSON limit

    def test_face_search_oversized_upload_413_before_auth(self, client):
        # No bearer: the body must be refused by size, not spooled and then 401'd.
        payload = b"\0" * (api.FACE_SEARCH_MAX_UPLOAD_BYTES + api._MULTIPART_OVERHEAD_BYTES + 1)
        r = client.post("/api/search/face", files={"file": ("face.jpg", payload, "image/jpeg")})
        assert r.status_code == 413

    def test_face_search_oversized_chunked_upload_413(self, client):
        boundary = "b"
        chunk = b"\0" * (1024 * 1024)
        total = api.FACE_SEARCH_MAX_UPLOAD_BYTES + api._MULTIPART_OVERHEAD_BYTES + len(chunk)

        def gen():
            yield (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="f.jpg"\r\n'
                   "Content-Type: image/jpeg\r\n\r\n").encode()
            for _ in range(total // len(chunk)):
                yield chunk
            yield f"\r\n--{boundary}--\r\n".encode()

        r = client.post("/api/search/face", content=gen(),
                        headers={"content-type": f"multipart/form-data; boundary={boundary}"})
        assert r.status_code == 413

    def test_face_search_limit_is_exact_path_only(self, client):
        big = b"x" * (config.settings.max_json_body_bytes + 1)
        r = client.post("/api/search/face_other", content=big, headers={"content-type": "application/json"})
        assert r.status_code == 413

    def test_sign_paths_capped(self, client, password_hash):
        import api_routes_auth
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        paths = ["/api/photos/p/thumb"] * (api_routes_auth.SIGN_MAX_PATHS + 1)
        r = client.post("/api/sign", json={"paths": paths}, headers=headers)
        assert r.status_code == 400
        r = client.post("/api/sign", json={"paths": paths[:3]}, headers=headers)
        assert r.status_code == 200 and len(r.json()["urls"]) == 3


class TestProxyKwargs:
    def test_unset_keeps_uvicorn_default(self):
        import main
        assert main._proxy_kwargs("") == {}

    def test_set_trusts_listed_proxies(self):
        import main
        assert main._proxy_kwargs("172.18.0.0/16,10.0.0.1") == {
            "proxy_headers": True, "forwarded_allow_ips": "172.18.0.0/16,10.0.0.1",
        }



class TestMetaSignedUrls:
    def test_meta_carries_signed_media_urls(self, client, password_hash, monkeypatch):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        monkeypatch.delenv("DEMO_ALLOW_PUBLIC_THUMBS", raising=False)
        headers = _bearer(client)
        m = client.get("/api/photos/p1/meta", headers=headers).json()
        assert m["thumb_url"].startswith("/api/photos/p1/thumb?sig=")
        assert m["full_url"].startswith("/api/photos/p1/full?sig=")
        # The signed thumb URL is accepted without a bearer token.
        assert client.get(m["thumb_url"]).status_code == 200
        # And the /full signature lives for at least an hour.
        exp = int(m["full_url"].rsplit("exp=", 1)[1])
        assert exp - time.time() >= 3600 - 5

    def test_binary_cache_control_is_private(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("p1")
        r = client.get("/api/photos/p1/thumb", headers=_bearer(client))
        assert r.status_code == 200
        assert r.headers["cache-control"].startswith("private,")



class TestPerfPassApi:
    def test_admin_db_compact(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        r = client.post("/api/admin/db/compact", headers=headers)
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True and r.json()["after_bytes"] > 0

    def test_admin_db_compact_requires_admin(self, client, password_hash):
        _seed_user(username="reader", role="read", password_hash=password_hash)
        headers = _bearer(client, username="reader")
        assert client.post("/api/admin/db/compact", headers=headers).status_code == 403

    def test_threadpool_cap_applies_setting(self, monkeypatch):
        import anyio
        monkeypatch.setattr(config.settings, "api_threadpool_size", 7)

        async def _check():
            api._cap_threadpool()
            return anyio.to_thread.current_default_thread_limiter().total_tokens

        assert asyncio.run(_check()) == 7

    def test_people_cache_bounded_by_rows(self, monkeypatch):
        import api_common
        api._people_cache = OrderedDict()
        monkeypatch.setattr(api_common, "PEOPLE_CACHE_MAX_ROWS", 10)
        with api._people_cache_lock:
            api._people_cache_put_locked("a", time.time(), [{}] * 6)
            api._people_cache_put_locked("b", time.time(), [{}] * 6)
            api._people_cache_put_locked("c", time.time(), [{}] * 3)
        assert list(api._people_cache) == ["b", "c"] or list(api._people_cache) == ["c"]
        assert sum(len(v[1]) for v in api._people_cache.values()) <= 10 or len(api._people_cache) == 1



class TestPeopleNoise:
    def _seed_people(self):
        # Two named (1 photo each), three anonymous with 1 photo, one anonymous with 3 photos.
        pids = {}
        i = 0

        def person(name, n_photos):
            nonlocal i
            face_ids = []
            for _ in range(n_photos):
                _seed_done_photo(f"q{i}")
                face_ids.append(_seed_face(f"q{i}", emb=_emb(i % 500)))
                i += 1
            pid = store.create_person(name=name, cover_uid=f"q{i-1}", cover_face_id=face_ids[0])
            store.assign_faces_person_bulk(face_ids, pid)
            return pid

        pids["alice"] = person("Alice", 1)
        pids["bob"] = person("Bob", 1)
        pids["small"] = [person(None, 1) for _ in range(3)]
        pids["big"] = person(None, 3)
        return pids

    def test_default_hides_small_unnamed_and_sorts_named_first(self, client, password_hash, monkeypatch):
        _seed_user(password_hash=password_hash)
        monkeypatch.setattr(config.settings, "min_cluster_size", 3)
        pids = self._seed_people()
        headers = _bearer(client)
        r = client.get("/api/people", headers=headers).json()
        ids = [p["id"] for p in r["people"]]
        assert r["total"] == 3 and r["hidden_small"] == 3
        assert set(ids[:2]) == {pids["alice"], pids["bob"]} and ids[2] == pids["big"]
        r = client.get("/api/people", params={"include_small": 1}, headers=headers).json()
        assert r["total"] == 6 and r["hidden_small"] == 0
        assert [p["id"] for p in r["people"]][:2] == sorted([pids["alice"], pids["bob"]], key=lambda x: ids.index(x))

    def test_admin_prune_small(self, client, password_hash, monkeypatch):
        _seed_user(password_hash=password_hash)
        monkeypatch.setattr(config.settings, "min_cluster_size", 3)
        pids = self._seed_people()
        headers = _bearer(client)
        dry = client.post("/api/admin/people/prune-small", json={"dry_run": True}, headers=headers).json()
        assert dry["dry_run"] is True and dry["candidate_count"] == 3 and dry["min_photos"] == 3
        assert all(store.get_person(p) is not None for p in pids["small"])
        r = client.post("/api/admin/people/prune-small", json={}, headers=headers).json()
        assert r["deleted"] == 3
        assert all(store.get_person(p) is None for p in pids["small"])
        assert store.get_person(pids["big"]) is not None and store.get_person(pids["alice"]) is not None
        # Faces were released, not deleted.
        assert len(client.get("/api/faces/unassigned", headers=headers).json()["faces"]) == 3
        r = client.post("/api/admin/people/prune-small", json={"min_photos": "abc"}, headers=headers)
        assert r.status_code == 400

    def test_prune_small_requires_admin(self, client, password_hash):
        _seed_user(username="writer", role="write", password_hash=password_hash)
        headers = _bearer(client, username="writer")
        assert client.post("/api/admin/people/prune-small", json={}, headers=headers).status_code == 403



class TestHygieneBatch:
    def test_auth_responses_are_never_gzipped(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        r = client.post("/api/auth/login", json={"username": "admin", "password": "password123"},
                        headers={"accept-encoding": "gzip"})
        assert r.status_code == 200
        assert "content-encoding" not in r.headers

    def test_small_json_declares_vary(self, client):
        r = client.get("/api/health", headers={"accept-encoding": "gzip"})
        assert "accept-encoding" in r.headers.get("vary", "").lower()

    def test_uid_regex_rejects_trailing_newline(self):
        assert bridge_client.is_valid_uid("abc") is True
        assert bridge_client.is_valid_uid("abc\n") is False
        assert bridge_client.is_valid_uid("") is False

    def test_last_admin_cannot_be_demoted_or_disabled(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        me = client.get("/api/auth/me", headers=headers).json()
        r = client.patch(f"/api/admin/users/{me['id']}", json={"role": "read"}, headers=headers)
        assert r.status_code == 400
        r = client.patch(f"/api/admin/users/{me['id']}", json={"disabled": True}, headers=headers)
        assert r.status_code == 400
        # Display-name edits still work, and a second admin lifts the guard.
        assert client.patch(f"/api/admin/users/{me['id']}", json={"display_name": "Root"},
                            headers=headers).status_code == 200
        other = client.post("/api/admin/users", json={"username": "second", "password": "password123",
                                                       "role": "admin"}, headers=headers)
        assert other.status_code in (200, 201), other.text
        assert client.patch(f"/api/admin/users/{me['id']}", json={"role": "read"},
                            headers=headers).status_code == 200

    def test_totp_key_prefers_dedicated_env(self, monkeypatch):
        base = auth._2fa_secret_key()
        monkeypatch.setenv("TOTP_ENCRYPTION_KEY", "another-root-secret")
        assert auth._2fa_secret_key() != base
        monkeypatch.delenv("TOTP_ENCRYPTION_KEY")
        assert auth._2fa_secret_key() == base

    def test_demo_secret_shared_via_env(self, monkeypatch):
        import main
        monkeypatch.delenv("SIGNING_SECRET", raising=False)
        monkeypatch.setenv("DEMO_MODE", "1")
        main._share_demo_signing_secret()
        first = os.environ["SIGNING_SECRET"]
        assert len(first) == 64
        main._share_demo_signing_secret()
        assert os.environ["SIGNING_SECRET"] == first
        monkeypatch.delenv("SIGNING_SECRET")
        monkeypatch.setenv("DEMO_MODE", "0")
        main._share_demo_signing_secret()
        assert "SIGNING_SECRET" not in os.environ

    def test_spa_has_no_cdn_and_vendor_assets_exist(self):
        from pathlib import Path
        static = Path(__file__).resolve().parent.parent / "app" / "src" / "static"
        html = (static / "index.html").read_text()
        assert "cdn.jsdelivr.net" not in html
        for rel in ("vendor/leaflet/leaflet.js", "vendor/leaflet/leaflet.css",
                    "vendor/leaflet/images/marker-icon.png",
                    "vendor/markercluster/leaflet.markercluster.js",
                    "vendor/markercluster/MarkerCluster.Default.css"):
            assert (static / rel).is_file(), rel


class TestLoginHardening:
    def test_non_string_credentials_are_400_not_500(self, client):
        for body in ({"username": {"$ne": 1}, "password": [1]}, {"username": "admin", "password": 5},
                     {"username": None, "password": "x"}):
            assert client.post("/api/auth/login", json=body).status_code == 400

    def test_lockout_backoff_is_capped(self):
        import auth
        for _ in range(60):
            auth.record_login_failure("1.2.3.4", "victim")
        attempt = auth._login_attempts[("1.2.3.4", "victim")]
        assert attempt.lockout_count == 12
        assert attempt.locked_until - time.time() <= auth._LOGIN_LOCKOUT_MAX_SEC + 1

    def test_client_ip_header_keys_the_limiter(self, client, password_hash, monkeypatch):
        import auth
        import config
        _seed_user(password_hash=password_hash)
        monkeypatch.setattr(config.settings, "client_ip_header", "CF-Connecting-IP")
        monkeypatch.setattr(config.settings, "trusted_proxy_ips", "*")
        bad = {"username": "admin", "password": "wrong-password"}
        attacker = {"CF-Connecting-IP": "203.0.113.9"}
        owner = {"CF-Connecting-IP": "198.51.100.7"}
        for _ in range(5):
            assert client.post("/api/auth/login", json=bad, headers=attacker).status_code == 401
        assert client.post("/api/auth/login", json=bad, headers=attacker).status_code == 429
        # The owner, arriving from another address, is not locked out.
        good = {"username": "admin", "password": "password123"}
        assert client.post("/api/auth/login", json=good, headers=owner).status_code == 200
        assert ("203.0.113.9", "admin") in auth._login_attempts

    def test_client_ip_header_needs_a_trusted_peer(self, monkeypatch):
        import auth
        import config

        class Req:
            headers = {"CF-Connecting-IP": "203.0.113.9"}
            client = type("C", (), {"host": "172.18.0.5"})()

        # Header not configured.
        assert auth.client_ip(Req()) == "172.18.0.5"
        monkeypatch.setattr(config.settings, "client_ip_header", "CF-Connecting-IP")
        # Configured, but no trusted proxies: a direct client cannot pick its key.
        assert auth.client_ip(Req()) == "172.18.0.5"
        monkeypatch.setattr(config.settings, "trusted_proxy_ips", "10.0.0.0/8, 172.18.0.0/16")
        assert auth.client_ip(Req()) == "203.0.113.9"
        # Peer outside the trusted range: header ignored.
        Req.client = type("C", (), {"host": "192.168.1.50"})()
        assert auth.client_ip(Req()) == "192.168.1.50"
        # Trusted peer, garbage header value: fall back to the peer.
        Req.client = type("C", (), {"host": "172.18.0.5"})()
        Req.headers = {"CF-Connecting-IP": "not-an-ip"}
        assert auth.client_ip(Req()) == "172.18.0.5"


class TestBridgeHealthCache:
    def test_health_route_uses_cache(self, client, monkeypatch):
        calls = []

        class B:
            def health(self):
                calls.append(1)
                return {"ok": True, "loggedIn": True}

        monkeypatch.setattr(api, "get_bridge", lambda: B())
        api._bridge_health_cache = None
        for _ in range(4):
            assert client.get("/api/health").json()["bridge"] == {"reachable": True, "loggedIn": True}
        assert len(calls) == 1

    def test_concurrent_caller_gets_stale_value_instead_of_waiting(self, monkeypatch):
        import api_common
        api._bridge_health_cache = (0.0, (True, True))
        assert api._bridge_health_cache_lock.acquire(blocking=False)
        try:
            assert api_common._cached_bridge_health() == (True, True)
        finally:
            api._bridge_health_cache_lock.release()


class TestAdminOwnPasswordRevokesOtherSessions:
    def test_other_sessions_end_current_one_stays(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        here = _bearer(client)
        elsewhere = _bearer(client)
        me = client.get("/api/auth/me", headers=here).json()["id"]
        r = client.patch(f"/api/admin/users/{me}", json={"password": "a-new-password-1"}, headers=here)
        assert r.status_code == 200
        assert r.json()["tokens_revoked"] >= 1
        assert client.get("/api/auth/me", headers=here).status_code == 200
        assert client.get("/api/auth/me", headers=elsewhere).status_code == 401


class TestMeAdminArea:
    def test_me_reports_admin_area(self, client, password_hash, monkeypatch):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        assert client.get("/api/auth/me", headers=headers).json()["admin_area"] is True
        monkeypatch.setenv("DEMO_DISABLE_ADMIN_AREA", "1")
        assert client.get("/api/auth/me", headers=headers).json()["admin_area"] is False


class TestStaticShellCaching:
    def test_shell_assets_are_revalidated(self, client):
        for path in ("/", "/sw.js", "/css/design-system.css", "/manifest.json"):
            r = client.get(path)
            assert r.status_code == 200, path
            assert r.headers["cache-control"] == "no-cache", path
            assert r.headers.get("etag"), path

    def test_api_responses_keep_their_own_policy(self, client):
        assert client.get("/api/health").headers.get("cache-control") != "no-cache"


class TestMemoriesDates:
    def test_todays_photos_are_not_memories(self, client, password_hash):
        import datetime as dt

        _seed_user(password_hash=password_hash)
        now = dt.datetime.now(dt.timezone.utc)
        _seed_done_photo("today", capture_time=int(now.timestamp()) - 60)
        try:
            last_year = now.replace(year=now.year - 1)
        except ValueError:  # 29 February
            last_year = now.replace(year=now.year - 1, day=28)
        _seed_done_photo("lastyear", capture_time=int(last_year.timestamp()))
        r = client.get("/api/memories", params={"month": last_year.month, "day": last_year.day},
                       headers=_bearer(client))
        assert [p["uid"] for p in r.json()["photos"]] == ["lastyear"]

    def test_out_of_range_date_falls_back(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        r = client.get("/api/memories", params={"month": 99, "day": 0}, headers=_bearer(client))
        assert r.status_code == 200
        assert 1 <= r.json()["month"] <= 12 and 1 <= r.json()["day"] <= 31


class TestSearchModelSwitch:
    def _seed(self, monkeypatch, password_hash, siglip_uids):
        _seed_user(password_hash=password_hash)
        for uid in ("a", "b"):
            _seed_done_photo(uid)
            store.insert_clip(uid, _emb(5 if uid == "a" else 6).tobytes(), model="clip")
        for uid in siglip_uids:
            v = np.zeros(768, dtype=np.float32)
            v[700 if uid == "b" else 1] = 1.0
            store.insert_clip(uid, v.tobytes(), model="siglip2")
        monkeypatch.setattr(api.settings, "search_model", "siglip2")
        calls = []

        def embed(text, model="clip"):
            calls.append(model)
            if model == "siglip2":
                v = np.zeros(768, dtype=np.float32)
                v[700] = 1.0
                return v
            return _emb(5)

        monkeypatch.setattr(api, "embed_text", embed)
        return calls

    def test_previous_model_serves_until_the_new_one_is_complete(self, client, monkeypatch, password_hash):
        calls = self._seed(monkeypatch, password_hash, ["a"])
        headers = _bearer(client)
        r = client.get("/api/search", params={"q": "x"}, headers=headers)
        assert calls == ["clip"]
        assert r.json()["results"][0]["uid"] == "a"
        idx = client.get("/api/status", headers=headers).json()["search_index"]
        assert idx == {"model": "siglip2", "serving": "clip", "vectors": 1, "previous_model_vectors": 2}

    def test_new_model_serves_once_complete(self, client, monkeypatch, password_hash):
        calls = self._seed(monkeypatch, password_hash, ["a", "b"])
        r = client.get("/api/search", params={"q": "x"}, headers=_bearer(client))
        assert calls == ["siglip2"]
        assert r.json()["results"][0]["uid"] == "b"

    def test_default_model_is_clip(self, client, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        idx = client.get("/api/status", headers=_bearer(client)).json()["search_index"]
        assert idx["model"] == "clip" and idx["serving"] == "clip"


class TestSavedSearches:
    def test_save_replace_list_delete(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        headers = _bearer(client)
        pid = store.create_person("Anna", None)

        def save(name, query):
            return client.post("/api/searches", json={"name": name, "query": query}, headers=headers)

        assert save("Plage", {"q": "plage", "people": [pid, 999], "junk": "x"}).status_code == 200
        sid = save("Plage", {"q": "plage 2022", "people": [pid, 999]}).json()["id"]
        [saved] = client.get("/api/searches", headers=headers).json()["searches"]
        assert saved == {"id": sid, "name": "Plage", "query": {
            "q": "plage 2022", "place": "", "tag": "", "kind": "", "from": "", "to": "", "fav": False,
            "people": [{"id": pid, "name": "Anna"}, {"id": 999, "name": None}]}}
        assert client.delete(f"/api/searches/{sid}", headers=headers).json() == {"ok": True}
        assert client.delete(f"/api/searches/{sid}", headers=headers).status_code == 404

    @pytest.mark.parametrize("body", [
        {}, {"name": " ", "query": {"q": "x"}}, {"name": "a" * 81, "query": {"q": "x"}}, {"name": "a", "query": {}},
        {"name": "a", "query": {"q": 3}}, {"name": "a", "query": {"q": "x" * 301}},
        {"name": "a", "query": {"people": ["1"]}},
    ])
    def test_rejects_bad_input(self, client, password_hash, body):
        _seed_user(password_hash=password_hash)
        assert client.post("/api/searches", json=body, headers=_bearer(client)).status_code == 400

    def test_private_to_each_user_and_capped(self, client, password_hash, monkeypatch):
        import api_routes_search
        _seed_user(password_hash=password_hash)
        store.create_user("other", password_hash, "read")
        other = next(u["id"] for u in store.list_users() if u["username"] == "other")
        sid = store.save_search(other, "Secret", {"people": []})
        headers = _bearer(client)
        assert client.get("/api/searches", headers=headers).json() == {"searches": []}
        assert client.delete(f"/api/searches/{sid}", headers=headers).status_code == 404
        monkeypatch.setattr(api_routes_search, "SAVED_SEARCHES_MAX", 1)
        codes = [client.post("/api/searches", json={"name": n, "query": {"q": "x"}}, headers=headers).status_code
                 for n in ("a", "b", "a")]
        assert codes == [200, 409, 200]
        assert client.get("/api/searches").status_code == 401


class TestSearchPlacesAndSort:
    def _seed(self, monkeypatch, password_hash):
        _seed_user(password_hash=password_hash)
        _seed_done_photo("w_old", place="Willems, Nord-Pas-de-Calais", capture_time=1_000)
        _seed_done_photo("w_new", place="Willems, Nord-Pas-de-Calais", capture_time=3_000)
        _seed_done_photo("w_far", place="Willems, Nord-Pas-de-Calais", capture_time=2_000)
        _seed_done_photo("elsewhere", place="Lille, Nord-Pas-de-Calais", capture_time=4_000)
        store.insert_clip("w_old", _emb(5).tobytes())
        store.insert_clip("w_new", (_emb(5) * 0.6 + _emb(6) * 0.8).tobytes())
        store.insert_clip("w_far", _emb(7).tobytes())
        store.insert_clip("elsewhere", _emb(5).tobytes())
        seen = []
        monkeypatch.setattr(api, "embed_text", lambda text, *_a: seen.append(text) or _emb(5))
        return seen

    def test_photos_with_the_words_written_come_first(self, client, monkeypatch, password_hash):
        self._seed(monkeypatch, password_hash)
        store.set_photo_words([("w_far", "maison de la presse"), ("elsewhere", "maison")])
        headers = _bearer(client)

        def search(**params):
            body = client.get("/api/search", params=params, headers=headers).json()
            return [p["uid"] for p in body["results"]], body.get("interpreted"), [p["score"] for p in body["results"]]

        assert "text" not in (search(q="maison presse")[1] or {})
        monkeypatch.setattr(api.settings, "ocr_enabled", True)
        uids, read, scores = search(q="maison presse")
        assert uids[0] == "w_far"
        assert read == {"place": None, "query": "maison presse", "text": "maison presse"}
        assert all(-1.01 <= s <= 1.01 for s in scores)
        uids, read, _ = search(q="maison willems")
        assert uids == ["w_far", "w_old", "w_new"]
        assert read["place"] == "Willems" and read["text"] == "maison"
        uids, read, _ = search(q="maison presse", detect_text="false")
        assert uids[-1] == "w_far" and read is None
        assert search(q="voiture")[1] is None

    def test_overlong_query_is_refused(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        r = client.get("/api/search", params={"q": "en " * 101}, headers=_bearer(client))
        assert r.status_code == 422

    def test_city_in_query_filters_and_rest_ranks(self, client, monkeypatch, password_hash):
        seen = self._seed(monkeypatch, password_hash)
        r = client.get("/api/search", params={"q": "maison à willems"}, headers=_bearer(client))
        body = r.json()
        assert seen == ["maison"]
        assert [p["uid"] for p in body["results"]] == ["w_old", "w_new", "w_far"]
        assert body["interpreted"] == {"place": "Willems", "query": "maison"}

    def test_detect_place_can_be_turned_off(self, client, monkeypatch, password_hash):
        seen = self._seed(monkeypatch, password_hash)
        r = client.get("/api/search", params={"q": "maison willems", "detect_place": "false"},
                       headers=_bearer(client))
        assert seen == ["maison willems"]
        assert "interpreted" not in r.json()
        assert "elsewhere" in [p["uid"] for p in r.json()["results"]]

    def test_people_and_dates_in_query(self, client, monkeypatch, password_hash):
        seen = self._seed(monkeypatch, password_hash)
        pid = store.create_person("Anna Rossi", None)
        for uid in ("w_old", "w_new", "elsewhere"):
            store.assign_face_person(_seed_face(uid), pid)
        headers = _bearer(client)

        def search(**params):
            body = client.get("/api/search", params=params, headers=headers).json()
            return [p["uid"] for p in body["results"]], body.get("interpreted")

        assert search(q="anna maison") == (["w_old", "elsewhere", "w_new"],
                                           {"place": None, "query": "maison", "people": ["Anna Rossi"]})
        assert search(q="Anna à Willems") == (["w_new", "w_old"],
                                              {"place": "Willems", "query": "", "people": ["Anna Rossi"]})
        assert search(q="anna 01/01/1970", sort="date_asc")[0] == ["w_old", "w_new", "elsewhere"]
        assert search(q="anna 01/01/1970", tz_offset=60)[0] == ["elsewhere"]
        assert search(q="maison 1980") == ([], {"place": None, "query": "maison", "dates": "1980"})
        assert seen == ["maison", "maison"]
        assert "elsewhere" in search(q="maison 1980", detect_dates="false")[0]
        assert search(q="anna", detect_people="false")[1] is None
        assert seen[-2:] == ["maison 1980", "anna"]

    def test_kind_filter(self, client, monkeypatch, password_hash):
        self._seed(monkeypatch, password_hash)
        assert store.set_photo_kinds({"w_old": ["Selfies"], "w_far": ["Selfies", "Portraits"], "gone": ["Raw"]}) == 2
        headers = _bearer(client)
        assert client.get("/api/kinds").status_code == 401
        kinds = client.get("/api/kinds", headers=headers).json()["kinds"]
        assert kinds == [{"name": "Selfies", "count": 2}, {"name": "Portraits", "count": 1}]
        r = client.get("/api/photos", params={"kind": "Selfies"}, headers=headers)
        assert [p["uid"] for p in r.json()["photos"]] == ["w_far", "w_old"]
        r = client.get("/api/search", params={"q": "maison", "kind": "Portraits"}, headers=headers)
        assert [p["uid"] for p in r.json()["results"]] == ["w_far"]

    def test_explicit_place_filter_wins(self, client, monkeypatch, password_hash):
        seen = self._seed(monkeypatch, password_hash)
        r = client.get("/api/search", params={"q": "willems", "place": "Lille"}, headers=_bearer(client))
        assert seen == ["willems"]
        assert [p["uid"] for p in r.json()["results"]] == ["elsewhere"]

    def test_city_alone_lists_its_photos_by_date(self, client, monkeypatch, password_hash):
        seen = self._seed(monkeypatch, password_hash)
        headers = _bearer(client)
        r = client.get("/api/search", params={"q": "Willems"}, headers=headers)
        assert seen == []
        assert [p["uid"] for p in r.json()["results"]] == ["w_new", "w_far", "w_old"]
        assert all(p["score"] is None for p in r.json()["results"])
        r = client.get("/api/search", params={"q": "Willems", "sort": "date_asc"}, headers=headers)
        assert [p["uid"] for p in r.json()["results"]] == ["w_old", "w_far", "w_new"]

    def test_date_sort_orders_best_matches_by_date(self, client, monkeypatch, password_hash):
        self._seed(monkeypatch, password_hash)
        headers = _bearer(client)
        import api_common
        monkeypatch.setattr(api_common, "SEARCH_DATE_SORT_POOL", 3)
        r = client.get("/api/search", params={"q": "chien", "sort": "date_desc"}, headers=headers)
        # The 3 best matches (w_far scores 0) in date order, newest first.
        assert [p["uid"] for p in r.json()["results"]] == ["elsewhere", "w_new", "w_old"]
        r = client.get("/api/search", params={"q": "chien", "sort": "date_asc", "limit": 1, "offset": 1},
                       headers=headers)
        assert [p["uid"] for p in r.json()["results"]] == ["w_new"]

    def test_unknown_sort_rejected(self, client, monkeypatch, password_hash):
        self._seed(monkeypatch, password_hash)
        r = client.get("/api/search", params={"q": "chien", "sort": "random"}, headers=_bearer(client))
        assert r.status_code == 400


class TestPersonAliases:
    def _put(self, client, pid, aliases):
        return client.put(f"/api/people/{pid}/aliases", json={"aliases": aliases}, headers=_bearer(client))

    def _person(self, name, uid):
        _seed_done_photo(uid)
        pid = store.create_person(name, uid, None)
        fid = store.insert_face(photo_uid=uid, person_id=pid, confidence=0.9, bbox=[0, 0, 1, 1],
                                embedding=_emb(len(uid)).tobytes())
        return pid, fid

    def test_set_search_and_list(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        pid, _ = self._person("Jeanne Rossi", "p1")
        r = self._put(client, pid, [" Mamie ", "mamie", "", "Tante  Jo"])
        assert r.status_code == 200 and sorted(a.lower() for a in r.json()["aliases"]) == ["mamie", "tante jo"]
        body = client.get("/api/search", params={"q": "mamie"}, headers=_bearer(client)).json()
        assert body["interpreted"]["people"] == ["Jeanne Rossi"] and [p["uid"] for p in body["results"]] == ["p1"]
        people = client.get("/api/people", params={"q": "mami"}, headers=_bearer(client)).json()["people"]
        assert [p["id"] for p in people] == [pid]
        assert self._put(client, pid, []).json()["aliases"] == []
        assert store.people_aliases() == {}

    def test_refusals(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        pid, _ = self._person("Jeanne Rossi", "p1")
        unnamed, _ = self._person(None, "p22")
        assert self._put(client, pid, ["les"]).status_code == 400
        assert self._put(client, pid, "Mamie").status_code == 400
        assert self._put(client, pid, [f"nick{i}" for i in range(21)]).status_code == 400
        assert self._put(client, unnamed, ["Mamie"]).status_code == 400
        assert self._put(client, 9999, ["Mamie"]).status_code == 404
        assert client.put(f"/api/people/{pid}/aliases", json={"aliases": []}).status_code == 401

    def test_viewer_cannot_write(self, client, password_hash):
        _seed_user(password_hash=password_hash, role="read")
        pid, _ = self._person("Jeanne Rossi", "p1")
        assert self._put(client, pid, ["Mamie"]).status_code == 403

    def test_typing_an_alias_on_a_face_tags_that_person(self, client, password_hash):
        _seed_user(password_hash=password_hash)
        pid, _ = self._person("Jeanne Rossi", "p1")
        self._put(client, pid, ["Mamie"])
        _seed_done_photo("p22")
        fid = store.insert_face(photo_uid="p22", person_id=None, confidence=0.9, bbox=[0, 0, 1, 1],
                                embedding=_emb(9).tobytes())
        r = client.post(f"/api/faces/{fid}/person", json={"name": "mamie"}, headers=_bearer(client))
        assert r.json()["person_id"] == pid

    @pytest.mark.parametrize("route", ["merge", "merge_all"])
    def test_merge_carries_aliases_and_undo_returns_them(self, client, password_hash, route):
        _seed_user(password_hash=password_hash)
        keep, _ = self._person("Jeanne Rossi", "p1")
        gone, _ = self._person("Jeanne R", "p22")
        self._put(client, keep, ["Mamie"])
        self._put(client, gone, ["Mamie", "Nana"])
        if route == "merge":
            r = client.post(f"/api/people/{gone}/merge", json={"target_id": keep}, headers=_bearer(client))
        else:
            r = client.post(f"/api/people/{keep}/merge_all", json={"source_ids": [gone]}, headers=_bearer(client))
        assert store.people_aliases() == {keep: ["Mamie", "Nana"]}
        undo = client.post(f"/api/people/merges/{r.json()['undo_id']}/undo", headers=_bearer(client))
        assert undo.status_code == 200
        assert store.people_aliases() == {keep: ["Mamie"], gone: ["Mamie", "Nana"]}


_WRONG_TYPES = [1, 1.5, True, [1], ["x"], {"a": 1}, "x", "", None, 10**30, -1]

_BODY_ROUTES = [
    ("post", "/api/admin/users", ["username", "display_name", "password", "role"]),
    ("patch", "/api/admin/users/2", ["display_name", "role", "disabled", "password"]),
    ("post", "/api/admin/backups/prune", ["keep"]),
    ("put", "/api/admin/schedule", ["enabled", "hour", "minute", "keep"]),
    ("post", "/api/admin/people/prune-small", ["min_photos", "dry_run"]),
    ("post", "/api/auth/login", ["username", "password"]),
    ("post", "/api/auth/2fa/verify", ["pending_token", "code"]),
    ("post", "/api/auth/2fa/setup", ["password"]),
    ("post", "/api/auth/2fa/confirm", ["code"]),
    ("post", "/api/auth/2fa/disable", ["code", "password"]),
    ("post", "/api/auth/refresh", ["refresh_token"]),
    ("post", "/api/auth/password", ["current_password", "new_password"]),
    ("post", "/api/sign", ["paths", "ttl"]),
    ("post", "/api/people/1/cover", ["face_id"]),
    ("post", "/api/faces/1/person", ["person_id", "name"]),
    ("post", "/api/people/1/name", ["name"]),
    ("put", "/api/people/1/aliases", ["aliases"]),
    ("post", "/api/people/1/merge", ["target_id"]),
    ("post", "/api/people/1/split", ["face_ids", "name"]),
    ("post", "/api/people/1/merge_all", ["source_ids"]),
    ("post", "/api/people/1/merge_all_similar", ["threshold", "max_sources", "dry_run"]),
    ("post", "/api/people/1/reject", ["source_ids"]),
    ("patch", "/api/photos/p1", ["favorited", "archived", "hidden"]),
    ("post", "/api/photos/bulk", ["uids", "favorited", "archived", "add_tags", "remove_tags"]),
    ("put", "/api/photos/p1/tags", ["tags"]),
    ("post", "/api/searches", ["name", "query"]),
]


class TestBodyTypeRobustness:
    """A JSON field of the wrong type is a client error, never a 500."""

    def test_wrong_typed_fields_never_500(self, tmp_db, monkeypatch, password_hash):
        monkeypatch.setattr(bridge_client, "_bridge", FakeBridge())
        _seed_user(password_hash=password_hash)
        _seed_user("bob", role="read", password_hash=password_hash)
        _seed_done_photo("p1")
        for name in ("Ann", None):
            pid = store.create_person(name, "p1")
            _seed_face("p1", person_id=pid)
        failures = []
        with TestClient(api.app, raise_server_exceptions=False) as c:
            headers = _bearer(c)
            for method, path, keys in _BODY_ROUTES:
                bodies = [{k: v} for k in keys for v in _WRONG_TYPES]
                bodies += [{k: v for k in keys} for v in _WRONG_TYPES]
                bodies += [[], "x", 1, None]
                for body in bodies:
                    r = getattr(c, method)(path, json=body, headers=headers)
                    if r.status_code >= 500:
                        failures.append(f"{method} {path} {body!r}"[:90])
        assert not failures, f"{len(failures)} server errors, e.g. {failures[:40]}"
