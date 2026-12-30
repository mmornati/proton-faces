from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

import api
import clip
import faces
import model_idle


@pytest.fixture
def calls(monkeypatch):
    seen = []
    monkeypatch.setattr(model_idle.settings, "model_idle_unload_sec", 900)
    monkeypatch.setattr(clip, "unload", lambda: seen.append("clip") or True)
    monkeypatch.setattr(faces, "unload", lambda: seen.append("faces") or True)
    monkeypatch.setattr(model_idle, "trim_heap", lambda: seen.append("trim"))
    return seen


def test_releases_once_after_the_idle_limit(calls):
    model_idle._last_use_ts = 1000.0
    assert model_idle.release_if_idle(now=1899.0) is False
    assert calls == []
    assert model_idle.release_if_idle(now=1901.0) is True
    assert calls == ["clip", "faces", "trim"]
    assert model_idle.release_if_idle(now=9999.0) is False


def test_a_search_restarts_the_clock(calls, monkeypatch):
    model_idle._last_use_ts = 1000.0
    monkeypatch.setattr(model_idle.time, "monotonic", lambda: 1800.0)
    model_idle.note_use()
    assert model_idle.release_if_idle(now=1901.0) is False
    assert calls == []


def test_a_search_during_the_release_is_not_forgotten(calls, monkeypatch):
    monkeypatch.setattr(clip, "unload", lambda: model_idle.note_use() or True)
    model_idle._last_use_ts = 1000.0
    assert model_idle.release_if_idle(now=1901.0) is True
    assert model_idle._last_use_ts > 0


def test_nothing_before_any_use_nor_when_disabled(calls, monkeypatch):
    assert model_idle.release_if_idle(now=10**9) is False
    monkeypatch.setattr(model_idle.settings, "model_idle_unload_sec", 0)
    model_idle._last_use_ts = 1.0
    assert model_idle.release_if_idle(now=10**9) is False
    assert model_idle.start() is None
    assert calls == []


def test_the_thread_releases_and_survives_an_error(monkeypatch):
    done = threading.Event()
    results = iter([RuntimeError("boom"), None])

    def _release():
        r = next(results, None)
        if r is not None:
            raise r
        done.set()

    monkeypatch.setattr(model_idle.settings, "model_idle_unload_sec", 900)
    monkeypatch.setattr(model_idle, "_CHECK_SEC", 0.01)
    monkeypatch.setattr(model_idle, "release_if_idle", _release)
    stop = model_idle.start()
    try:
        assert done.wait(5)
    finally:
        stop.set()


@pytest.mark.parametrize("local_indexer", [False, True])
def test_the_app_watches_only_without_a_local_indexer(monkeypatch, local_indexer):
    stop, started = threading.Event(), []
    monkeypatch.setattr(api, "_indexer_is_local", lambda: local_indexer)
    monkeypatch.setattr(api.model_idle, "start", lambda: started.append(1) or stop)
    with TestClient(api.app):
        assert started == ([] if local_indexer else [1])
        assert not stop.is_set()
    assert stop.is_set() is not local_indexer


def test_warm_up_starts_the_clock(monkeypatch):
    monkeypatch.setattr(api.settings, "warm_models", True)
    monkeypatch.setattr(api.clip, "warm_up_text", lambda *_a: None)
    monkeypatch.setattr(api.faces, "warm_up", lambda: None)
    api.warm_models()
    assert model_idle._last_use_ts > 0


def test_a_loader_never_returns_a_half_released_model(monkeypatch):
    """unload() clears the session, then the tokenizer: a reader in between must reload."""
    monkeypatch.setattr(clip, "_sess_stext", object())
    monkeypatch.setattr(clip, "_stokenizer", None)
    monkeypatch.setattr(clip, "_lock", _UnloadedOnEnter())
    monkeypatch.setattr(clip, "_load_tokenizer", lambda *_a: "tokenizer")
    monkeypatch.setattr(clip, "_siglip_session", lambda _name: "session")
    assert clip._load_siglip_text() == ("session", "tokenizer")


class _UnloadedOnEnter:
    """The lock as a reader gets it: once the concurrent unload() has finished."""

    def __enter__(self):
        clip._sess_stext = clip._stokenizer = None

    def __exit__(self, *_exc):
        return False
