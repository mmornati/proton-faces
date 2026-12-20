
import logging
import sqlite3
import time

import pyotp
import pytest
from fastapi import HTTPException
from starlette.requests import Request

import auth
import store


def _request(path, token=None, query=""):
    headers = []
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "headers": headers,
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 1234),
        "root_path": "",
    }
    return Request(scope)


class TestPassword:
    def test_hash_verify_roundtrip(self):
        h = auth.hash_password("s3cret!")
        assert auth.verify_password("s3cret!", h) is True

    def test_wrong_password_fails(self):
        h = auth.hash_password("correct")
        assert auth.verify_password("wrong", h) is False

    def test_malformed_hash_fails(self):
        assert auth.verify_password("pw", "not-a-bcrypt-hash") is False

    def test_72_byte_boundary_hashes_and_verifies(self):
        # bcrypt 5.x's limit is exactly 72 bytes — the boundary itself must
        # still work (regression for #197).
        pw = "a" * auth.MAX_PASSWORD_BYTES
        assert len(pw.encode("utf-8")) == 72
        h = auth.hash_password(pw)
        assert auth.verify_password(pw, h) is True

    def test_over_72_bytes_rejected_by_password_too_long(self):
        pw = "a" * (auth.MAX_PASSWORD_BYTES + 1)
        assert auth.password_too_long(pw) is True

    def test_72_byte_boundary_not_flagged_too_long(self):
        pw = "a" * auth.MAX_PASSWORD_BYTES
        assert auth.password_too_long(pw) is False

    def test_multibyte_password_counted_by_bytes_not_chars(self):
        # bcrypt truncates/rejects by *bytes*, not characters — a 73-char
        # multibyte string can exceed 72 bytes while staying under 72 chars.
        pw = "é" * 40  # 2 bytes/char in UTF-8 -> 80 bytes, 40 chars
        assert len(pw) < auth.MAX_PASSWORD_BYTES
        assert auth.password_too_long(pw) is True

    def test_hashpw_raises_valueerror_over_72_bytes(self):
        # Direct bcrypt regression check: bcrypt 5.0+ raises ValueError
        # instead of silently truncating (the behavior change #197 upgrades
        # for). hash_password() intentionally does NOT catch this — callers
        # must reject oversized passwords before calling it (see
        # password_too_long / the api_routes_auth and api_routes_admin
        # checks), the same way bcrypt<5 silent truncation was never safe to
        # rely on either.
        pw = "a" * (auth.MAX_PASSWORD_BYTES + 1)
        with pytest.raises(ValueError):
            auth.hash_password(pw)

    def test_verify_password_over_72_bytes_fails_cleanly(self):
        # verify_password() already catches ValueError/TypeError, so a
        # too-long login attempt is treated as a wrong password (401) rather
        # than crashing (500).
        h = auth.hash_password("correct")
        long_pw = "a" * (auth.MAX_PASSWORD_BYTES + 1)
        assert auth.verify_password(long_pw, h) is False

    def test_cost_factor_is_12(self):
        # F-list security invariant: bcrypt cost must not be lowered.
        h = auth.hash_password("s3cret!")
        assert h.startswith("$2b$12$")


class TestSignedTokens:

    @pytest.fixture(autouse=True)
    def _db(self, tmp_db):
        # Signing reads the revocation epoch from the store and fails closed
        # without one, so these need an initialised database.
        return tmp_db
    def test_valid_token(self):
        sig, exp = auth.make_signed_token("/api/photos/abc/thumb", ttl_seconds=300)
        assert auth.verify_signed_token("/api/photos/abc/thumb", sig, exp) is True

    def test_exp_quantized_to_hour_bucket(self):
        # Two tokens minted within the same hour must be byte-identical so the
        # `Cache-Control: immutable` headers on the binary endpoints actually
        # get used (a fresh ?sig=&exp= per page load defeats them).
        _, exp1 = auth.make_signed_token("/api/photos/abc/thumb", ttl_seconds=10)
        _, exp2 = auth.make_signed_token("/api/photos/abc/thumb", ttl_seconds=10)
        now = int(time.time())
        next_hour = (now // 3600 + 1) * 3600
        assert exp1 == exp2 == next_hour

    def test_ttl_is_minimum_lifetime(self, monkeypatch):
        # Late in an hour bucket the ttl floor (now + ttl) wins over the
        # boundary, so a requested ttl is never cut short.
        next_hour = (int(time.time()) // 3600 + 1) * 3600
        near_end = next_hour - 10  # 10 s before the bucket rolls over
        monkeypatch.setattr(auth.time, "time", lambda: near_end)
        _, exp = auth.make_signed_token("/api/photos/abc/thumb", ttl_seconds=300)
        assert exp == near_end + 300

    def test_expired_token(self, monkeypatch):
        # exp is quantized to a future hour boundary, so make_signed_token
        # can't mint an already-expired token; simulate time passing instead.
        sig, exp = auth.make_signed_token("/api/photos/abc/thumb", ttl_seconds=300)
        assert auth.verify_signed_token("/api/photos/abc/thumb", sig, exp) is True
        monkeypatch.setattr(auth.time, "time", lambda: exp + 1)  # clock moves past exp
        assert auth.verify_signed_token("/api/photos/abc/thumb", sig, exp) is False

    def test_tampered_path(self):
        sig, exp = auth.make_signed_token("/api/photos/abc/thumb", ttl_seconds=300)
        assert auth.verify_signed_token("/api/photos/other/thumb", sig, exp) is False

    def test_missing_sig_or_exp(self):
        assert auth.verify_signed_token("/x", None, 9999999999) is False
        assert auth.verify_signed_token("/x", "abc", None) is False


class TestRoles:
    def test_has_role_hierarchy(self):
        admin = auth.CurrentUser(1, "a", "A", "admin")
        write = auth.CurrentUser(2, "w", "W", "write")
        read = auth.CurrentUser(3, "r", "R", "read")
        assert admin.has_role("read") and admin.has_role("write") and admin.has_role("admin")
        assert write.has_role("write") and not write.has_role("admin")
        assert read.has_role("read") and not read.has_role("write")

    def test_require_role_unknown_role(self):
        with pytest.raises(ValueError):
            auth.require_role("superuser")


class TestRequireUser:
    def _mk_user(self, role="read", disabled=False):
        uid = store.create_user("alice", "hash", role=role, display_name="Alice")
        if disabled:
            store.update_user(uid, display_name="Alice", role=role, disabled=True)
        return uid

    def test_auth_free_path_returns_none(self, tmp_db):
        assert auth.require_user(_request("/api/health")) is None
        assert auth.require_user(_request("/api/status")) is None

    def test_missing_token_raises_401(self, tmp_db):
        with pytest.raises(HTTPException) as exc:
            auth.require_user(_request("/api/photos"))
        assert exc.value.status_code == 401

    def test_invalid_token_raises_401(self, tmp_db):
        with pytest.raises(HTTPException) as exc:
            auth.require_user(_request("/api/photos", token="bogus"))
        assert exc.value.status_code == 401

    def test_valid_token_returns_user(self, tmp_db):
        uid = self._mk_user(role="write")
        token = store.issue_token(uid, "access", 3600)
        user = auth.require_user(_request("/api/photos", token=token))
        assert user.username == "alice"
        assert user.role == "write"

    def test_expired_token_raises_401(self, tmp_db):
        uid = self._mk_user()
        token = store.issue_token(uid, "access", -1)
        with pytest.raises(HTTPException) as exc:
            auth.require_user(_request("/api/photos", token=token))
        assert exc.value.status_code == 401
        assert store.lookup_token(token) is None  # revoked on use

    def test_disabled_user_raises_403(self, tmp_db):
        uid = self._mk_user(disabled=True)
        token = store.issue_token(uid, "access", 3600)
        with pytest.raises(HTTPException) as exc:
            auth.require_user(_request("/api/photos", token=token))
        assert exc.value.status_code == 403

    def test_refresh_token_rejected_on_api(self, tmp_db):
        uid = self._mk_user()
        token = store.issue_token(uid, "refresh", 3600)
        with pytest.raises(HTTPException) as exc:
            auth.require_user(_request("/api/photos", token=token))
        assert exc.value.status_code == 401


class TestRequireRoleDep:
    def test_allows_privileged(self, tmp_db):
        dep = auth.require_role("write")
        user = auth.CurrentUser(1, "u", "U", "write")
        assert dep(user=user) == user

    def test_blocks_low_role(self, tmp_db):
        dep = auth.require_role("write")
        user = auth.CurrentUser(1, "u", "U", "read")
        with pytest.raises(HTTPException) as exc:
            dep(user=user)
        assert exc.value.status_code == 403

    def test_blocks_none_user(self, tmp_db):
        dep = auth.require_role("write")
        with pytest.raises(HTTPException) as exc:
            dep(user=None)
        assert exc.value.status_code == 401


class TestLoginRefresh:
    def test_login_success_issues_tokens(self, tmp_db):
        h = auth.hash_password("s3cret!")
        store.create_user("bob", h, role="admin", display_name="Bob")
        access, refresh, user, needs_2fa, pending = auth.login("bob", "s3cret!", user_agent="t", ip="1.2.3.4")
        assert user.username == "bob"
        assert needs_2fa is False
        assert pending is None
        assert store.lookup_token(access)["kind"] == "access"
        assert store.lookup_token(refresh)["kind"] == "refresh"

    def test_login_wrong_password_401(self, tmp_db):
        store.create_user("bob", auth.hash_password("s3cret!"))
        with pytest.raises(HTTPException) as exc:
            auth.login("bob", "wrong-password")
        assert exc.value.status_code == 401

    def test_login_unknown_user_401(self, tmp_db):
        with pytest.raises(HTTPException) as exc:
            auth.login("ghost", "whatever-password")
        assert exc.value.status_code == 401

    def test_dummy_hash_is_cost12(self):
        cost = int(auth._DUMMY_PASSWORD_HASH.split("$")[2])
        assert cost == 12, "unknown-user dummy hash must use bcrypt cost 12"

    def test_unknown_user_uses_cost12_dummy(self, tmp_db, monkeypatch):
        collected = []
        real_checkpw = auth.bcrypt.checkpw

        def spy(plain, hashed):
            collected.append(hashed)
            return real_checkpw(plain, hashed)

        monkeypatch.setattr(auth.bcrypt, "checkpw", spy)
        with pytest.raises(HTTPException) as exc:
            auth.login("ghost", "whatever-password")
        assert exc.value.status_code == 401
        assert collected, "unknown-user login must run a bcrypt verification"
        assert collected[0] == auth._DUMMY_PASSWORD_HASH.encode("ascii")

    def test_unknown_user_as_slow_as_wrong_password(self, tmp_db):
        store.create_user("bob", auth.hash_password("s3cret!"))

        def best_attempt(user, password):
            best = float("inf")
            for _ in range(3):
                auth._login_attempts.clear()
                start = time.perf_counter()
                with pytest.raises(HTTPException):
                    auth.login(user, password)
                best = min(best, time.perf_counter() - start)
            return best

        wrong_password = best_attempt("bob", "wrong-password")
        unknown_user = best_attempt("ghost", "whatever-password")
        assert unknown_user >= 0.05, f"unknown-user login too fast: {unknown_user:.3f}s"
        assert unknown_user >= 0.3 * wrong_password, (
            f"unknown-user ({unknown_user:.3f}s) much faster than "
            f"wrong-password ({wrong_password:.3f}s) — username enumeration"
        )

    def test_login_disabled_user_401(self, tmp_db):
        h = auth.hash_password("s3cret!")
        uid = store.create_user("carol", h)
        store.update_user(uid, display_name="Carol", role="read", disabled=True)
        with pytest.raises(HTTPException) as exc:
            auth.login("carol", "s3cret!")
        assert exc.value.status_code == 401

    def test_refresh_rotates_token(self, tmp_db):
        store.create_user("dave", auth.hash_password("s3cret!"))
        access, refresh, _, _, _ = auth.login("dave", "s3cret!")
        new_access, new_refresh, user = auth.refresh(refresh)
        assert user.username == "dave"
        # The old refresh token is retired (kept and flagged so a replay is
        # recognised) and can never be exchanged again.
        assert store.lookup_token(refresh)["rotated_at"] is not None
        with pytest.raises(HTTPException) as exc:
            auth.refresh(refresh)
        assert exc.value.status_code == 401
        assert store.lookup_token(new_refresh)["kind"] == "refresh"
        assert store.lookup_token(new_access)["kind"] == "access"

    def test_replay_inside_grace_window_does_not_end_the_login(self, tmp_db):
        store.create_user("gina", auth.hash_password("s3cret!"))
        _, refresh, _, _, _ = auth.login("gina", "s3cret!")
        new_access, new_refresh, _ = auth.refresh(refresh)
        with pytest.raises(HTTPException):
            auth.refresh(refresh)  # second tab, same moment
        assert store.lookup_token(new_access) is not None
        assert store.lookup_token(new_refresh) is not None

    def test_replay_after_grace_window_revokes_the_whole_login(self, tmp_db):
        store.create_user("hugo", auth.hash_password("s3cret!"))
        access, refresh, _, _, _ = auth.login("hugo", "s3cret!")
        other_access, other_refresh, _, _, _ = auth.login("hugo", "s3cret!")  # another device
        new_access, new_refresh, _ = auth.refresh(refresh)
        # A thief (or the victim) presents the retired token later.
        with store.get_conn() as c:
            c.execute("UPDATE auth_tokens SET rotated_at = rotated_at - 3600 WHERE rotated_at IS NOT NULL")
        with pytest.raises(HTTPException) as exc:
            auth.refresh(refresh)
        assert exc.value.status_code == 401
        # Every token of that login is gone, rotated-forward ones included…
        for tok in (access, refresh, new_access, new_refresh):
            assert store.lookup_token(tok) is None
        # …while the user's other login is untouched.
        assert store.lookup_token(other_access) is not None
        assert store.lookup_token(other_refresh) is not None

    def test_tokens_issued_before_families_still_refresh(self, tmp_db):
        store.create_user("ivy", auth.hash_password("s3cret!"))
        uid = store.get_user_by_username("ivy")["id"]
        legacy = store.issue_token(uid, "refresh", 3600)  # family NULL, as before the upgrade
        new_access, new_refresh, _ = auth.refresh(legacy)
        assert store.lookup_token(new_refresh)["family"]
        assert store.lookup_token(new_access)["family"] == store.lookup_token(new_refresh)["family"]

    def test_refresh_rejects_access_token(self, tmp_db):
        store.create_user("erin", auth.hash_password("s3cret!"))
        access, _, _, _, _ = auth.login("erin", "s3cret!")
        with pytest.raises(HTTPException) as exc:
            auth.refresh(access)
        assert exc.value.status_code == 401

    def test_refresh_rejects_expired(self, tmp_db):
        store.create_user("frank", auth.hash_password("s3cret!"))
        _, refresh, _, _, _ = auth.login("frank", "s3cret!")
        store.revoke_token(refresh)
        with pytest.raises(HTTPException) as exc:
            auth.refresh(refresh)
        assert exc.value.status_code == 401


class TestLogin2FA:
    def _enroll(self, username="bob", password="s3cret!"):
        """Create a user with 2FA fully enabled. Returns (uid, secret_b32)."""
        uid = store.create_user(username, auth.hash_password(password))
        secret = auth.generate_totp_secret()
        store.set_totp_secret(uid, auth.encrypt_totp_secret(secret))
        store.set_totp_enabled(uid, True)
        return uid, secret

    def _code(self, secret):
        return pyotp.TOTP(secret).now()

    def test_login_returns_pending_when_2fa_enabled(self, tmp_db):
        self._enroll()
        access, refresh, user, needs_2fa, pending = auth.login("bob", "s3cret!")
        assert needs_2fa is True
        assert pending is not None
        assert access is None and refresh is None
        assert user.username == "bob"

    def test_login_issues_tokens_when_2fa_off(self, tmp_db):
        store.create_user("bob", auth.hash_password("s3cret!"))
        access, refresh, _, needs_2fa, pending = auth.login("bob", "s3cret!")
        assert needs_2fa is False
        assert pending is None
        assert store.lookup_token(access)["kind"] == "access"
        assert store.lookup_token(refresh)["kind"] == "refresh"

    def test_verify_2fa_issues_tokens(self, tmp_db):
        _, secret = self._enroll()
        _, _, _, _, pending = auth.login("bob", "s3cret!")
        access, refresh, user = auth.verify_2fa(pending, self._code(secret))
        assert user.username == "bob"
        assert store.lookup_token(access)["kind"] == "access"
        assert store.lookup_token(refresh)["kind"] == "refresh"

    def test_verify_2fa_wrong_code_401(self, tmp_db):
        _, secret = self._enroll()
        _, _, _, _, pending = auth.login("bob", "s3cret!")
        with pytest.raises(HTTPException) as exc:
            auth.verify_2fa(pending, "000000")
        assert exc.value.status_code == 401

    def test_pending_token_single_use(self, tmp_db):
        _, secret = self._enroll()
        _, _, _, _, pending = auth.login("bob", "s3cret!")
        auth.verify_2fa(pending, self._code(secret))
        # The token was consumed by the first (successful) redemption.
        with pytest.raises(HTTPException) as exc:
            auth.verify_2fa(pending, self._code(secret))
        assert exc.value.status_code == 401

    def test_pending_token_consumed_on_wrong_code(self, tmp_db):
        _, secret = self._enroll()
        _, _, _, _, pending = auth.login("bob", "s3cret!")
        with pytest.raises(HTTPException):
            auth.verify_2fa(pending, "000000")
        # Even with the right code, the consumed token is dead.
        with pytest.raises(HTTPException) as exc:
            auth.verify_2fa(pending, self._code(secret))
        assert exc.value.status_code == 401

    def test_pending_token_expired(self, tmp_db, monkeypatch):
        _, secret = self._enroll()
        _, _, _, _, pending = auth.login("bob", "s3cret!")
        state = {"now": time.time()}
        monkeypatch.setattr(auth.time, "time", lambda: state["now"])
        state["now"] += auth._2fa_pending_ttl() + 1
        with pytest.raises(HTTPException) as exc:
            auth.verify_2fa(pending, self._code(secret))
        assert exc.value.status_code == 401

    def test_verify_2fa_unknown_token_401(self, tmp_db):
        with pytest.raises(HTTPException) as exc:
            auth.verify_2fa("bogus-token", "123456")
        assert exc.value.status_code == 401

    def test_2fa_disabled_between_steps_401(self, tmp_db):
        uid, secret = self._enroll()
        _, _, _, _, pending = auth.login("bob", "s3cret!")
        store.set_totp_enabled(uid, False)
        with pytest.raises(HTTPException) as exc:
            auth.verify_2fa(pending, self._code(secret))
        assert exc.value.status_code == 401

    def test_wrong_code_counts_against_rate_limit(self, tmp_db, monkeypatch):
        self._enroll()
        state = {"now": 1_000_000.0}
        monkeypatch.setattr(auth.time, "time", lambda: state["now"])
        for _ in range(auth._LOGIN_MAX_FAILURES):
            _, _, _, _, pending = auth.login("bob", "s3cret!")
            with pytest.raises(HTTPException):
                auth.verify_2fa(pending, "000000", ip="1.2.3.4")
        # The budget is exhausted: even a correct password is now locked out
        # (the counter is shared with the password step and is not reset by a
        # pending 2FA login).
        with pytest.raises(HTTPException) as exc:
            auth.login("bob", "s3cret!", ip="1.2.3.4")
        assert exc.value.status_code == 429

    def test_encrypt_decrypt_roundtrip(self):
        secret = auth.generate_totp_secret()
        enc = auth.encrypt_totp_secret(secret)
        assert enc != secret
        assert auth.decrypt_totp_secret(enc) == secret

    def test_encrypted_secret_is_not_plaintext(self, tmp_db):
        uid, secret = self._enroll()
        stored = store.get_totp_secret(uid)
        assert secret not in stored
        assert auth.decrypt_totp_secret(stored) == secret

    def test_totp_uri_shape(self):
        uri = auth.totp_uri("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP", "bob")
        assert uri.startswith("otpauth://totp/")
        assert "issuer=proton-faces" in uri
        assert "secret=JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP" in uri

    def test_verify_totp_code_rejects_garbage(self):
        secret = auth.generate_totp_secret()
        assert auth.verify_totp_code(secret, "") is False
        assert auth.verify_totp_code(secret, "abc123") is False
        assert auth.verify_totp_code(secret, "12345") is False
        assert auth.verify_totp_code(secret, "1234567") is False


class TestLoginRateLimit:
    def _clock(self, monkeypatch):
        state = {"now": 1_000_000.0}
        monkeypatch.setattr(auth.time, "time", lambda: state["now"])
        return state

    def test_lockout_after_max_failures(self, tmp_db, monkeypatch):
        self._clock(monkeypatch)
        store.create_user("bob", auth.hash_password("s3cret!"))
        for _ in range(auth._LOGIN_MAX_FAILURES):
            with pytest.raises(HTTPException) as exc:
                auth.login("bob", "wrong", ip="1.2.3.4")
            assert exc.value.status_code == 401
        with pytest.raises(HTTPException) as exc:
            auth.login("bob", "s3cret!", ip="1.2.3.4")
        assert exc.value.status_code == 429
        assert "Retry-After" in exc.value.headers

    def test_lockout_expires(self, tmp_db, monkeypatch):
        state = self._clock(monkeypatch)
        store.create_user("bob", auth.hash_password("s3cret!"))
        for _ in range(auth._LOGIN_MAX_FAILURES):
            with pytest.raises(HTTPException):
                auth.login("bob", "wrong", ip="1.2.3.4")
        state["now"] += auth._LOGIN_LOCKOUT_SEC + 1
        access, _, _, _, _ = auth.login("bob", "s3cret!", ip="1.2.3.4")
        assert store.lookup_token(access)["kind"] == "access"

    def test_different_username_unaffected(self, tmp_db, monkeypatch):
        self._clock(monkeypatch)
        store.create_user("bob", auth.hash_password("s3cret!"))
        store.create_user("carol", auth.hash_password("s3cret!"))
        for _ in range(auth._LOGIN_MAX_FAILURES):
            with pytest.raises(HTTPException):
                auth.login("bob", "wrong", ip="1.2.3.4")
        access, _, _, _, _ = auth.login("carol", "s3cret!", ip="1.2.3.4")
        assert store.lookup_token(access)["kind"] == "access"

    def test_success_resets_counter(self, tmp_db, monkeypatch):
        self._clock(monkeypatch)
        store.create_user("bob", auth.hash_password("s3cret!"))
        for _ in range(auth._LOGIN_MAX_FAILURES - 1):
            with pytest.raises(HTTPException):
                auth.login("bob", "wrong", ip="1.2.3.4")
        auth.login("bob", "s3cret!", ip="1.2.3.4")
        for _ in range(auth._LOGIN_MAX_FAILURES):
            with pytest.raises(HTTPException):
                auth.login("bob", "wrong", ip="1.2.3.4")
        with pytest.raises(HTTPException) as exc:
            auth.login("bob", "s3cret!", ip="1.2.3.4")
        assert exc.value.status_code == 429

    def test_neutral_body(self, tmp_db, monkeypatch):
        self._clock(monkeypatch)
        store.create_user("bob", auth.hash_password("s3cret!"))
        for _ in range(auth._LOGIN_MAX_FAILURES):
            with pytest.raises(HTTPException):
                auth.login("bob", "wrong", ip="1.2.3.4")
        with pytest.raises(HTTPException) as exc:
            auth.login("bob", "s3cret!", ip="1.2.3.4")
        assert "ip" not in exc.value.detail.lower()
        assert "username" not in exc.value.detail.lower()


class TestSignedOrToken:
    def test_valid_signed_url_passes(self, tmp_db, monkeypatch):
        monkeypatch.setenv("DEMO_ALLOW_PUBLIC_THUMBS", "0")
        sig, exp = auth.make_signed_token("/api/photos/abc/thumb", ttl_seconds=300)
        req = _request("/api/photos/abc/thumb", query=f"sig={sig}&exp={exp}")
        assert auth.signed_or_token(req) is None

    def test_invalid_signed_url_falls_back_to_401(self, tmp_db, monkeypatch):
        monkeypatch.setenv("DEMO_ALLOW_PUBLIC_THUMBS", "0")
        req = _request("/api/photos/abc/thumb", query="sig=bogus&exp=9999999999")
        with pytest.raises(HTTPException) as exc:
            auth.signed_or_token(req)
        assert exc.value.status_code == 401

    def test_valid_bearer_passes(self, tmp_db, monkeypatch):
        monkeypatch.setenv("DEMO_ALLOW_PUBLIC_THUMBS", "0")
        uid = store.create_user("grace", "hash")
        token = store.issue_token(uid, "access", 3600)
        req = _request("/api/photos/abc/thumb", token=token)
        user = auth.signed_or_token(req)
        assert user is not None and user.username == "grace"


class TestSigningSecretRequired:

    @pytest.fixture(autouse=True)
    def _db(self, tmp_db):
        # Signing reads the revocation epoch from the store and fails closed
        # without one, so these need an initialised database.
        return tmp_db
    def test_raises_when_unset_and_not_demo(self, monkeypatch):
        monkeypatch.delenv("SIGNING_SECRET", raising=False)
        monkeypatch.delenv("DEMO_MODE", raising=False)
        with pytest.raises(RuntimeError, match="SIGNING_SECRET"):
            auth._signing_secret()

    def test_make_signed_token_fails_closed(self, monkeypatch):
        monkeypatch.delenv("SIGNING_SECRET", raising=False)
        monkeypatch.delenv("DEMO_MODE", raising=False)
        with pytest.raises(RuntimeError, match="SIGNING_SECRET"):
            auth.make_signed_token("/api/photos/abc/thumb")

    def test_verify_signed_token_fails_closed(self, monkeypatch):
        monkeypatch.delenv("SIGNING_SECRET", raising=False)
        monkeypatch.delenv("DEMO_MODE", raising=False)
        with pytest.raises(RuntimeError, match="SIGNING_SECRET"):
            auth.verify_signed_token("/api/photos/abc/thumb", "sig", 9999999999)

    def test_explicit_secret_roundtrip(self):
        sig, exp = auth.make_signed_token("/api/photos/abc/thumb", ttl_seconds=300)
        assert auth.verify_signed_token("/api/photos/abc/thumb", sig, exp) is True


class TestDemoModeEphemeralSecret:

    @pytest.fixture(autouse=True)
    def _db(self, tmp_db):
        # Signing reads the revocation epoch from the store and fails closed
        # without one, so these need an initialised database.
        return tmp_db
    def test_demo_mode_falls_back_to_ephemeral(self, monkeypatch, caplog):
        monkeypatch.delenv("SIGNING_SECRET", raising=False)
        monkeypatch.setenv("DEMO_MODE", "1")
        with caplog.at_level(logging.WARNING, logger="auth"):
            sig, exp = auth.make_signed_token("/api/photos/abc/thumb", ttl_seconds=300)
        assert auth.verify_signed_token("/api/photos/abc/thumb", sig, exp) is True
        assert any("ephemeral" in r.message for r in caplog.records)

    def test_ephemeral_secret_is_stable_within_process(self, monkeypatch):
        monkeypatch.delenv("SIGNING_SECRET", raising=False)
        monkeypatch.setenv("DEMO_MODE", "1")
        assert auth._signing_secret() == auth._signing_secret()

    def test_demo_mode_deleted_still_fails_closed(self, monkeypatch):
        monkeypatch.delenv("SIGNING_SECRET", raising=False)
        monkeypatch.delenv("DEMO_MODE", raising=False)
        with pytest.raises(RuntimeError, match="SIGNING_SECRET"):
            auth.require_signing_secret()


class TestAllowPublicThumbs:
    def test_default_is_false(self, monkeypatch):
        monkeypatch.delenv("DEMO_ALLOW_PUBLIC_THUMBS", raising=False)
        monkeypatch.delenv("DEMO_MODE", raising=False)
        monkeypatch.delenv("DEMO_HARDENING_MODE", raising=False)
        assert auth.allow_public_thumbs() is False

    def test_explicit_opt_in(self, monkeypatch):
        monkeypatch.setenv("DEMO_ALLOW_PUBLIC_THUMBS", "1")
        assert auth.allow_public_thumbs() is True

    def test_hardening_mode_stays_secure_by_default(self, monkeypatch):
        monkeypatch.setenv("DEMO_MODE", "1")
        monkeypatch.delenv("DEMO_ALLOW_PUBLIC_THUMBS", raising=False)
        assert auth.allow_public_thumbs() is False

    def test_explicit_env_wins_over_hardening_mode(self, monkeypatch):
        monkeypatch.setenv("DEMO_MODE", "1")
        monkeypatch.setenv("DEMO_ALLOW_PUBLIC_THUMBS", "1")
        assert auth.allow_public_thumbs() is True


class TestDemoDisableAdminUserManagement:
    """The hardening override resolves DEMO_DISABLE_ADMIN_USER_MANAGEMENT the
    same way as the other demo flags: explicit env wins, hardening mode
    flips the unset value to the safe side."""

    def test_default_is_false(self, monkeypatch):
        monkeypatch.delenv("DEMO_DISABLE_ADMIN_USER_MANAGEMENT", raising=False)
        monkeypatch.delenv("DEMO_MODE", raising=False)
        monkeypatch.delenv("DEMO_HARDENING_MODE", raising=False)
        assert auth.demo_disable_admin_user_management() is False

    def test_explicit_opt_in(self, monkeypatch):
        monkeypatch.setenv("DEMO_DISABLE_ADMIN_USER_MANAGEMENT", "1")
        assert auth.demo_disable_admin_user_management() is True

    def test_hardening_mode_flips_unset_to_safe(self, monkeypatch):
        # When DEMO_HARDENING_MODE is on and the env var is unset, the
        # safe (True) value is returned.
        monkeypatch.delenv("DEMO_DISABLE_ADMIN_USER_MANAGEMENT", raising=False)
        monkeypatch.setenv("DEMO_HARDENING_MODE", "1")
        assert auth.demo_disable_admin_user_management() is True

    def test_explicit_opt_out_wins_over_hardening_mode(self, monkeypatch):
        # Operators can disable the gate explicitly even with hardening mode on.
        monkeypatch.setenv("DEMO_HARDENING_MODE", "1")
        monkeypatch.setenv("DEMO_DISABLE_ADMIN_USER_MANAGEMENT", "0")
        assert auth.demo_disable_admin_user_management() is False


class TestDemoDisableAdminArea:
    """The hardening override resolves DEMO_DISABLE_ADMIN_AREA the same way
    as the other demo flags: explicit env wins, hardening mode flips the
    unset value to the safe side."""

    def test_default_is_false(self, monkeypatch):
        monkeypatch.delenv("DEMO_DISABLE_ADMIN_AREA", raising=False)
        monkeypatch.delenv("DEMO_MODE", raising=False)
        monkeypatch.delenv("DEMO_HARDENING_MODE", raising=False)
        assert auth.demo_disable_admin_area() is False

    def test_explicit_opt_in(self, monkeypatch):
        monkeypatch.setenv("DEMO_DISABLE_ADMIN_AREA", "1")
        assert auth.demo_disable_admin_area() is True

    def test_hardening_mode_flips_unset_to_safe(self, monkeypatch):
        # When DEMO_HARDENING_MODE is on and the env var is unset, the
        # safe (True) value is returned.
        monkeypatch.delenv("DEMO_DISABLE_ADMIN_AREA", raising=False)
        monkeypatch.setenv("DEMO_HARDENING_MODE", "1")
        assert auth.demo_disable_admin_area() is True

    def test_explicit_opt_out_wins_over_hardening_mode(self, monkeypatch):
        # Operators can disable the gate explicitly even with hardening mode on.
        monkeypatch.setenv("DEMO_HARDENING_MODE", "1")
        monkeypatch.setenv("DEMO_DISABLE_ADMIN_AREA", "0")
        assert auth.demo_disable_admin_area() is False


class TestDemoLoginLogs:
    """DEMO_LOGIN_LOGS defaults to OFF; hardening mode keeps it OFF;
    explicit env var wins."""

    def test_default_is_false(self, monkeypatch):
        monkeypatch.delenv("DEMO_LOGIN_LOGS", raising=False)
        monkeypatch.delenv("DEMO_MODE", raising=False)
        monkeypatch.delenv("DEMO_HARDENING_MODE", raising=False)
        assert auth.demo_login_logs() is False

    def test_explicit_opt_in(self, monkeypatch):
        monkeypatch.setenv("DEMO_LOGIN_LOGS", "1")
        assert auth.demo_login_logs() is True

    def test_hardening_mode_stays_off(self, monkeypatch):
        monkeypatch.setenv("DEMO_MODE", "1")
        monkeypatch.delenv("DEMO_LOGIN_LOGS", raising=False)
        assert auth.demo_login_logs() is False

    def test_explicit_env_wins_over_hardening_mode(self, monkeypatch):
        monkeypatch.setenv("DEMO_MODE", "1")
        monkeypatch.setenv("DEMO_LOGIN_LOGS", "1")
        assert auth.demo_login_logs() is True




class TestLoginAbuseBudgets:
    """Per-IP budget, bcrypt gate and prune semantics (audit 2026-09)."""

    def _clock(self, monkeypatch):
        state = {"now": 1_000_000.0}
        monkeypatch.setattr(auth.time, "time", lambda: state["now"])
        return state

    def test_rotating_usernames_trips_per_ip_budget(self, tmp_db, monkeypatch):
        self._clock(monkeypatch)
        for i in range(auth._IP_MAX_FAILURES):
            with pytest.raises(HTTPException) as exc:
                auth.login(f"ghost{i}", "x", ip="9.9.9.9")
            assert exc.value.status_code == 401
        with pytest.raises(HTTPException) as exc:
            auth.login("ghost-final", "x", ip="9.9.9.9")
        assert exc.value.status_code == 429
        assert "Retry-After" in exc.value.headers
        # Another source is unaffected.
        with pytest.raises(HTTPException) as exc:
            auth.login("ghost-final", "x", ip="8.8.8.8")
        assert exc.value.status_code == 401

    def test_per_ip_budget_expires(self, tmp_db, monkeypatch):
        state = self._clock(monkeypatch)
        store.create_user("bob", auth.hash_password("s3cret!"))
        for i in range(auth._IP_MAX_FAILURES):
            with pytest.raises(HTTPException):
                auth.login(f"ghost{i}", "x", ip="9.9.9.9")
        state["now"] += auth._IP_WINDOW_SEC + 1
        access, _, _, _, _ = auth.login("bob", "s3cret!", ip="9.9.9.9")
        assert store.lookup_token(access)["kind"] == "access"

    def test_prune_keeps_live_failure_counters(self, tmp_db, monkeypatch):
        self._clock(monkeypatch)
        monkeypatch.setattr(auth, "_LOGIN_MAX_ENTRIES", 5)
        store.create_user("bob", auth.hash_password("s3cret!"))
        for _ in range(auth._LOGIN_MAX_FAILURES - 1):
            with pytest.raises(HTTPException):
                auth.login("bob", "wrong", ip="1.2.3.4")
        # Flood the map with junk from other IPs (each under the per-IP cap).
        for i in range(20):
            with pytest.raises(HTTPException):
                auth.login(f"junk{i}", "x", ip=f"10.0.0.{i}")
        # bob's counter survived: the next failure locks the pair.
        with pytest.raises(HTTPException) as exc:
            auth.login("bob", "wrong", ip="1.2.3.4")
        assert exc.value.status_code in (401, 429)
        with pytest.raises(HTTPException) as exc:
            auth.login("bob", "s3cret!", ip="1.2.3.4")
        assert exc.value.status_code == 429

    def test_prune_hard_caps_map_size(self, tmp_db, monkeypatch):
        self._clock(monkeypatch)
        monkeypatch.setattr(auth, "_LOGIN_MAX_ENTRIES", 10)
        for i in range(40):
            with pytest.raises(HTTPException):
                auth.login(f"junk{i}", "x", ip=f"10.0.{i}.1")
        assert len(auth._login_attempts) <= 11

    def test_bcrypt_gate_503_when_saturated(self, tmp_db, monkeypatch):
        store.create_user("bob", auth.hash_password("s3cret!"))
        import threading
        gate = threading.BoundedSemaphore(1)
        gate.acquire()
        monkeypatch.setattr(auth, "_bcrypt_gate", gate)
        monkeypatch.setattr(auth, "_BCRYPT_WAIT_SEC", 0.01)
        with pytest.raises(HTTPException) as exc:
            auth.login("bob", "s3cret!")
        assert exc.value.status_code == 503
        assert exc.value.headers["Retry-After"] == "5"
        gate.release()
        access, _, _, _, _ = auth.login("bob", "s3cret!")
        assert store.lookup_token(access)["kind"] == "access"

    def test_dead_2fa_constants_removed(self):
        assert not hasattr(auth, "_2FA_MAX_ATTEMPTS")
        assert not hasattr(auth, "_2FA_LOCKOUT_SEC")


class TestTotpReplay:
    def _enroll(self):
        uid = store.create_user("bob", auth.hash_password("s3cret!"))
        secret = auth.generate_totp_secret()
        store.set_totp_secret(uid, auth.encrypt_totp_secret(secret))
        store.set_totp_enabled(uid, True)
        return uid, secret

    def test_match_returns_counter_and_rejects_replay(self):
        secret = auth.generate_totp_secret()
        code = pyotp.TOTP(secret).now()
        counter = auth.match_totp_code(secret, code)
        assert counter == int(auth.time.time()) // 30
        assert auth.match_totp_code(secret, code, last_counter=counter) is None
        assert auth.match_totp_code(secret, code, last_counter=counter - 1) == counter
        assert auth.match_totp_code(secret, "000000") is None

    def test_same_code_cannot_login_twice(self, tmp_db):
        uid, secret = self._enroll()
        code = pyotp.TOTP(secret).now()
        _, _, _, _, pending = auth.login("bob", "s3cret!")
        access, _, _ = auth.verify_2fa(pending, code)
        assert store.lookup_token(access)["kind"] == "access"
        assert store.get_totp_last_counter(uid) == int(auth.time.time()) // 30
        _, _, _, _, pending2 = auth.login("bob", "s3cret!")
        with pytest.raises(HTTPException) as exc:
            auth.verify_2fa(pending2, code)
        assert exc.value.status_code == 401
        assert exc.value.detail == "invalid 2FA code"

    def test_clearing_secret_resets_counter(self, tmp_db):
        uid, _ = self._enroll()
        store.set_totp_last_counter(uid, 42)
        store.set_totp_secret(uid, None)
        assert store.get_totp_last_counter(uid) is None


class TestSignedUrlEpoch:
    PATH = "/api/photos/abc/thumb"

    def test_urls_minted_before_any_bump_use_the_legacy_message(self, tmp_db):
        import hashlib
        import hmac

        sig, exp = auth.make_signed_token(self.PATH)
        legacy = hmac.new(auth._signing_secret(), f"{self.PATH}|{exp}".encode(), hashlib.sha256).hexdigest()
        assert sig == legacy

    def test_bump_invalidates_outstanding_urls(self, tmp_db):
        sig, exp = auth.make_signed_token(self.PATH)
        assert auth.verify_signed_token(self.PATH, sig, exp)
        store.bump_sign_epoch()
        assert not auth.verify_signed_token(self.PATH, sig, exp)
        sig2, exp2 = auth.make_signed_token(self.PATH)
        assert sig2 != sig and auth.verify_signed_token(self.PATH, sig2, exp2)

    def test_security_events_bump_the_epoch(self, tmp_db):
        store.create_user("jo", auth.hash_password("s3cret!"))
        uid = store.get_user_by_username("jo")["id"]
        start = store.sign_epoch()
        store.update_user(uid, display_name="Jo")           # cosmetic: no bump
        assert store.sign_epoch() == start
        store.update_user(uid, password_hash=auth.hash_password("n3w-secret!"))
        store.update_user(uid, disabled=True)
        store.revoke_all_tokens(uid)
        store.delete_user(uid)
        assert store.sign_epoch() == start + 4

    def test_epoch_is_cached_between_reads(self, tmp_db, monkeypatch):
        assert store.sign_epoch() == 0
        with store.get_conn() as c:   # another worker bumps behind our back
            c.execute("INSERT INTO cache_state (key, value) VALUES ('sign_epoch', 7)")
        assert store.sign_epoch() == 0          # still inside the TTL
        store._sign_epoch_cache = (0.0, 0)      # TTL elapsed
        assert store.sign_epoch() == 7


class TestTokenSchemaMigration:
    def test_old_auth_tokens_table_gains_the_new_columns(self, tmp_db):
        # Rebuild the table the way a pre-upgrade database has it, with a
        # live session in it, then run the normal startup path again.
        store.create_user("kim", auth.hash_password("s3cret!"))
        uid = store.get_user_by_username("kim")["id"]
        with store.get_conn() as c:
            c.execute("DROP TABLE auth_tokens")
            c.execute(
                "CREATE TABLE auth_tokens (token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, kind TEXT NOT NULL,"
                " expires_at INTEGER NOT NULL, created_at INTEGER NOT NULL, user_agent TEXT, ip TEXT)"
            )
            c.execute(
                "INSERT INTO auth_tokens VALUES (?, ?, 'refresh', ?, ?, NULL, NULL)",
                (store._hash_token("legacy-refresh"), uid, int(time.time()) + 3600, int(time.time())),
            )
        store._close_local_conns()
        store.init_db()
        with store.get_conn() as c:
            cols = {r["name"] for r in c.execute("PRAGMA table_info(auth_tokens)")}
        assert {"family", "rotated_at"} <= cols
        # The pre-upgrade session keeps working and joins a family on refresh.
        _, new_refresh, user = auth.refresh("legacy-refresh")
        assert user.username == "kim"
        assert store.lookup_token(new_refresh)["family"]


class TestAuthReviewFindings:
    def test_only_one_of_two_racing_refreshes_gets_a_pair(self, tmp_db, monkeypatch):
        store.create_user("lea", auth.hash_password("s3cret!"))
        _, refresh, _, _, _ = auth.login("lea", "s3cret!")
        # Both requests pass the lookup before either has rotated.
        row = store.lookup_token(refresh)
        monkeypatch.setattr(store, "lookup_token", lambda t: row if t == refresh else None)
        auth.refresh(refresh)
        with pytest.raises(HTTPException) as exc:
            auth.refresh(refresh)
        assert exc.value.status_code == 401
        with store.get_conn() as c:
            n = c.execute("SELECT COUNT(*) FROM auth_tokens WHERE kind='refresh' AND rotated_at IS NULL").fetchone()[0]
        assert n == 1

    def test_replay_of_a_pre_family_token_revokes_what_it_minted(self, tmp_db):
        store.create_user("max", auth.hash_password("s3cret!"))
        uid = store.get_user_by_username("max")["id"]
        legacy = store.issue_token(uid, "refresh", 3600)
        new_access, new_refresh, _ = auth.refresh(legacy)
        assert store.lookup_token(legacy)["family"] == store.lookup_token(new_refresh)["family"]
        with store.get_conn() as c:
            c.execute("UPDATE auth_tokens SET rotated_at = rotated_at - 3600 WHERE rotated_at IS NOT NULL")
        with pytest.raises(HTTPException):
            auth.refresh(legacy)
        assert store.lookup_token(new_access) is None
        assert store.lookup_token(new_refresh) is None

    def test_unreadable_epoch_fails_closed(self, tmp_db, monkeypatch):
        path = "/api/photos/abc/thumb"
        sig, exp = auth.make_signed_token(path)
        store.bump_sign_epoch()                      # revoke it
        assert not auth.verify_signed_token(path, sig, exp)

        from contextlib import contextmanager

        @contextmanager
        def broken():
            raise sqlite3.OperationalError("disk I/O error")
            yield

        monkeypatch.setattr(store, "get_conn", broken)
        # A recent cached value is still trusted…
        store._sign_epoch_cache = (time.time() - 60, 1)
        assert not auth.verify_signed_token(path, sig, exp)
        # …but with nothing usable cached, nothing verifies and nothing is minted.
        store._sign_epoch_cache = None
        assert not auth.verify_signed_token(path, sig, exp)
        with pytest.raises(store.SignEpochUnavailable):
            auth.make_signed_token(path)
        store._sign_epoch_cache = (time.time() - 3600, 0)   # too old to trust
        assert not auth.verify_signed_token(path, sig, exp)


class TestSharedLoginLimiter:
    """The limiter state lives in SQLite, so every worker (and a restart) sees it."""

    def _forget_memory(self):
        auth._login_attempts.clear()
        auth._ip_attempts.clear()

    def test_lockout_survives_another_worker_or_restart(self, tmp_db):
        for _ in range(auth._LOGIN_MAX_FAILURES):
            auth.record_login_failure("10.0.0.1", "victim")
        self._forget_memory()  # a different worker process, or a restart
        with pytest.raises(HTTPException) as exc:
            auth.check_login_rate_limit("10.0.0.1", "victim")
        assert exc.value.status_code == 429

    def test_failures_accumulate_across_workers(self, tmp_db):
        for _ in range(auth._LOGIN_MAX_FAILURES - 1):
            auth.record_login_failure("10.0.0.2", "bob")
            self._forget_memory()
        auth.record_login_failure("10.0.0.2", "bob")
        self._forget_memory()
        with pytest.raises(HTTPException):
            auth.check_login_rate_limit("10.0.0.2", "bob")

    def test_success_in_one_worker_resets_the_others(self, tmp_db):
        auth.record_login_failure("10.0.0.3", "carol")
        stale = dict(auth._login_attempts)
        auth.record_login_success("10.0.0.3", "carol")
        assert store.login_limit_get("pair", "10.0.0.3\ncarol") is None
        auth._login_attempts.update(stale)  # another worker still holds the old entry
        auth.check_login_rate_limit("10.0.0.3", "carol")
        assert ("10.0.0.3", "carol") not in auth._login_attempts

    def test_ip_budget_is_shared(self, tmp_db, monkeypatch):
        monkeypatch.setattr(auth, "_IP_MAX_FAILURES", 3)
        for i in range(3):
            auth.record_login_failure("10.0.0.4", f"user{i}")
            self._forget_memory()
        with pytest.raises(HTTPException):
            auth.check_login_rate_limit("10.0.0.4", "someone-else")

    def test_falls_back_to_memory_without_the_table(self, tmp_db):
        with store.get_conn() as conn:
            conn.execute("DROP TABLE login_limits")
        for _ in range(auth._LOGIN_MAX_FAILURES):
            auth.record_login_failure("10.0.0.5", "dave")
        with pytest.raises(HTTPException):
            auth.check_login_rate_limit("10.0.0.5", "dave")

    def test_prune_drops_only_stale_rows(self, tmp_db):
        now = time.time()
        store.login_limit_put("pair", "old", 1, 0, 0.0, now - 10_000)
        store.login_limit_put("pair", "locked", 0, 1, now + 600, now - 10_000)
        store.login_limit_put("pair", "fresh", 1, 0, 0.0, now)
        assert store.login_limit_prune(now, 900) == 1
        assert store.login_limit_get("pair", "old") is None
        assert store.login_limit_get("pair", "locked") is not None
        assert store.login_limit_get("pair", "fresh") is not None
