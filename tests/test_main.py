
import sqlite3

import auth
import main
import store


class TestCreateAdmin:
    def test_creates_admin_user(self, tmp_db, monkeypatch):
        monkeypatch.setenv("ADMIN_PASSWORD", "supersecret1")
        assert main._create_admin("boss", "The Boss") == 0
        user = store.get_user_by_username("boss")
        assert user is not None
        assert user["role"] == "admin"
        assert user["display_name"] == "The Boss"

    def test_duplicate_returns_2(self, tmp_db, monkeypatch):
        monkeypatch.setenv("ADMIN_PASSWORD", "supersecret1")
        assert main._create_admin("boss", "The Boss") == 0
        assert main._create_admin("boss", "Again") == 2

    def test_short_password_returns_2(self, tmp_db, monkeypatch):
        monkeypatch.setenv("ADMIN_PASSWORD", "short")
        assert main._create_admin("boss", "The Boss") == 2
        assert store.get_user_by_username("boss") is None


class TestResetPassword:
    def test_resets_and_revokes_tokens(self, tmp_db, monkeypatch):
        monkeypatch.setenv("ADMIN_PASSWORD", "brand-new-pass")
        assert main._create_admin("boss", "The Boss") == 0
        user = store.get_user_by_username("boss")
        token = store.issue_token(user["id"], "access", 3600, user_agent="t", ip="1.2.3.4")
        assert main._reset_password("boss") == 0
        assert store.lookup_token(token) is None
        updated = store.get_user_by_username("boss")
        assert updated["password_hash"] != user["password_hash"]

    def test_missing_user_returns_2(self, tmp_db, monkeypatch):
        assert main._reset_password("ghost") == 2

    def test_short_password_returns_2(self, tmp_db, monkeypatch):
        monkeypatch.setenv("ADMIN_PASSWORD", "validpass123")
        assert main._create_admin("boss", "The Boss") == 0
        monkeypatch.setenv("ADMIN_PASSWORD", "x")
        assert main._reset_password("boss") == 2

    def test_password_verifies(self, tmp_db, monkeypatch):
        monkeypatch.setenv("ADMIN_PASSWORD", "brand-new-pass")
        assert main._create_admin("boss", "The Boss") == 0
        main._reset_password("boss")
        updated = store.get_user_by_username("boss")
        assert auth.verify_password("brand-new-pass", updated["password_hash"])


class TestDisable2FA:
    def test_disables_and_revokes_pending(self, tmp_db, monkeypatch):
        monkeypatch.setenv("ADMIN_PASSWORD", "supersecret1")
        assert main._create_admin("boss", "The Boss") == 0
        user = store.get_user_by_username("boss")
        store.set_totp_secret(user["id"], "encrypted-secret")
        store.set_totp_enabled(user["id"], True)
        store.create_pending_2fa(user["id"], 3600)
        assert main._disable_2fa("boss") == 0
        updated = store.get_user_by_username("boss")
        assert updated["totp_enabled"] == 0
        assert updated["totp_secret_enc"] is None
        # pending token was revoked
        assert store.revoke_pending_2fa_for_user(user["id"]) == 0

    def test_missing_user_returns_2(self, tmp_db):
        assert main._disable_2fa("ghost") == 2

    def test_noop_when_2fa_off(self, tmp_db, monkeypatch):
        monkeypatch.setenv("ADMIN_PASSWORD", "supersecret1")
        assert main._create_admin("boss", "The Boss") == 0
        assert main._disable_2fa("boss") == 0
        updated = store.get_user_by_username("boss")
        assert updated["totp_enabled"] == 0


class TestUvicornWorkers:
    def test_default_is_two(self, monkeypatch):
        monkeypatch.delenv("RUN_INDEXER", raising=False)
        monkeypatch.delenv("UVICORN_WORKERS", raising=False)
        assert main._uvicorn_workers() == 2

    def test_env_override(self, monkeypatch):
        monkeypatch.delenv("RUN_INDEXER", raising=False)
        monkeypatch.setenv("UVICORN_WORKERS", "4")
        assert main._uvicorn_workers() == 4

    def test_run_indexer_forces_single_process(self, monkeypatch):
        monkeypatch.setenv("RUN_INDEXER", "1")
        monkeypatch.setenv("UVICORN_WORKERS", "4")
        assert main._uvicorn_workers() == 1


class TestQuietProbeFilter:
    def _record(self, method, path, status):
        import logging

        return logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1,
                                 '%s - "%s %s HTTP/%s" %d', ("1.2.3.4:5", method, path, "1.1", status), None)

    def test_successful_probes_are_dropped(self):
        f = main.QuietProbeFilter()
        assert not f.filter(self._record("GET", "/api/status", 200))
        assert not f.filter(self._record("GET", "/api/health?x=1", 200))
        assert not f.filter(self._record("HEAD", "/healthz", 204))

    def test_failures_and_other_routes_are_kept(self):
        f = main.QuietProbeFilter()
        assert f.filter(self._record("GET", "/api/status", 503))
        assert f.filter(self._record("GET", "/api/photos", 200))
        assert f.filter(self._record("POST", "/api/status", 200))

    def test_unexpected_record_shape_is_kept(self):
        import logging

        f = main.QuietProbeFilter()
        assert f.filter(logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, "plain", None, None))

    def test_installed_on_uvicorn_access(self):
        import logging

        assert any(isinstance(x, main.QuietProbeFilter) for x in logging.getLogger("uvicorn.access").filters)


class TestEnsureSchema:
    def test_creates_the_tables_a_new_version_adds(self, app_settings):
        store.init_db()
        with store.get_conn() as conn:
            conn.execute("DROP TABLE person_aliases")
        main._ensure_schema()
        assert store.people_aliases() == {}

    def test_a_busy_database_does_not_stop_the_app(self, monkeypatch):
        def busy():
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(store, "init_db", busy)
        main._ensure_schema()
