import asyncio
import os
import sys
import tempfile
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
APP_SRC = TESTS_DIR.parent / "app" / "src"

# config.Settings() reads env at import time and computes db_path/data_dir once.
# Point them at a throwaway session dir BEFORE anything imports config.
_SESSION_DATA = Path(tempfile.mkdtemp(prefix="proton-faces-test-"))
os.environ["DATA_DIR"] = str(_SESSION_DATA)
os.environ["MODELS_DIR"] = str(_SESSION_DATA / "models")
# Non-demo runs fail closed without SIGNING_SECRET (see auth._signing_secret);
# give the suite a stable test secret so signed-URL tests exercise the
# explicit-secret path.
os.environ["SIGNING_SECRET"] = "test-signing-secret-0123456789abcdef0123456789abcdef"
# Tests don't install the ML deps (onnxruntime/insightface) and have empty
# model dirs; skip the per-worker model warm-up in the app lifespan.
os.environ["WARM_MODELS"] = "0"

if str(APP_SRC) not in sys.path:
    sys.path.insert(0, str(APP_SRC))

import auth  # noqa: E402
import bridge_client  # noqa: E402
import cluster  # noqa: E402
import config  # noqa: E402
import faces  # noqa: E402
import full_cache  # noqa: E402
import geocode  # noqa: E402
import model_idle  # noqa: E402
import store  # noqa: E402
import telemetry  # noqa: E402


@pytest.fixture
def app_settings(monkeypatch, tmp_path):
    """Point every settings path (incl. db_path, computed once at import) at tmp_path."""
    data_dir = tmp_path / "data"
    dirs = {
        "data_dir": data_dir,
        "work_dir": data_dir / "work",
        "thumb_dir": data_dir / "thumbs",
        "crops_dir": data_dir / "crops",
        "full_cache_dir": data_dir / "fullcache",
        "backup_dir": data_dir / "_backups",
        "models_dir": data_dir / "models",
    }
    for name, path in dirs.items():
        path.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(config.settings, name, path)
    db_path = data_dir / "index.sqlite3"
    monkeypatch.setattr(config.settings, "db_path", db_path)
    return config.settings


@pytest.fixture
def tmp_db(app_settings):
    """Fresh initialised database at tmp_path. Mutates config.settings.db_path."""
    store.init_db()
    return app_settings.db_path


@pytest.fixture(autouse=True)
def _reset_module_state():
    """Clear module-level caches/singletons after every test."""
    yield
    store._embedding_cache = None
    store._embedding_cache_ts = 0.0
    store._embedding_cache_refreshing = False
    store._person_means_cache = None
    store._person_means_cache_ts = 0.0
    store._person_means_matrix = None
    store._sign_epoch_cache = None
    full_cache._last_evict_ts = 0.0
    store._close_local_conns()
    auth._signing_secret.__dict__.pop("_ephemeral", None)
    auth._login_attempts = {}
    auth._ip_attempts = {}
    auth._shared_pruned_at = 0.0
    auth._reauth_attempts = {}
    cluster._person_means = None
    cluster._person_means_stack = None
    cluster._person_means_refreshing = False
    cluster._person_means_ts = 0.0
    cluster._cluster_cursor = 0
    bridge_client._bridge = None
    try:
        import indexer

        indexer._sidcar_seen_generation = None
        indexer._last_work_ts = 0.0
        indexer._clip_backfill_failed.clear()
        indexer._clip_backfill_running = False
        indexer._ocr_failed.clear()
        indexer._sidcar_clip_dirty = False
    except ImportError:
        pass
    bridge_client._async_client = None
    telemetry.shutdown()
    faces._app = None
    model_idle._last_use_ts = 0.0
    geocode._rg = None
    try:
        import clip

        clip._sess_vision = None
        clip._sess_text = None
        clip._tokenizer = None
        clip._sess_mtext = None
        clip._mtokenizer = None
        clip._mproj = None
        clip._sess_svision = None
        clip._sess_stext = None
        clip._stokenizer = None
    except ImportError:
        pass
    try:
        import api
        import api_state

        api._dups_cache = None
        api._suggested_cache.clear()
        api._name_suggestions_cache = None
        api._photo_dups_cache = None
        api._anchors_cache = None
        api._people_cache.clear()
        api_state._people_cache.clear()
        api._stats_cache = None
        api._clip_cache = None
        api._clip_cache_model = None
        import api_common
        api_common._serving_model_cache = None
        api_common._city_index_cache = None
        api_common._people_index_cache = None
        api._bridge_health_cache = None
        api._indexer_proxy_cache = None
        api._indexer_proxy_client = None
        api._full_semaphore = asyncio.Semaphore(api._FULL_SEMAPHORE_MAX)
        api._full_res_failure_ts.clear()
    except ImportError:
        pass
    try:
        import disk_usage

        disk_usage._dirsize_cache = {}
        disk_usage._dirsize_refreshing = set()
    except ImportError:
        pass
    try:
        import sidecar
        sidecar.reset_state()
    except ImportError:
        pass
