"""Face detection + embedding via InsightFace (RetinaFace + ArcFace).

Runs on CPU. The buffalo_l model bundle provides detection, landmark
alignment and 512-d face embeddings.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import numpy as np

import telemetry
from config import settings

log = logging.getLogger("faces")

_lock = threading.Lock()
_app = None


def _load():
    global _app
    app = _app  # local: unload() may clear the global between test and return
    if app is not None:
        return app
    with _lock:
        if _app is not None:
            return _app
        start = time.perf_counter()
        from insightface.app import FaceAnalysis

        model_dir = Path(settings.models_dir) / "insightface"
        model_dir.mkdir(parents=True, exist_ok=True)

        # insightface >=2.0 forwards arbitrary kwargs (e.g. `sess_options`)
        # down to each model's onnxruntime.InferenceSession, so per-session
        # intra_op_num_threads could be set here if needed. We don't: thread
        # oversubscription is already bounded by OMP_NUM_THREADS=1 in compose
        # (the ORT build is OpenMP-backed), and that stays the single knob.
        app = FaceAnalysis(
            name="buffalo_l",
            allowed_modules=["detection", "recognition"],
            providers=["CPUExecutionProvider"],
            root=str(model_dir),
        )
        app.prepare(ctx_id=0, det_size=(640, 640))
        _app = app
        telemetry.record_model_load("insightface", time.perf_counter() - start)
        log.info("InsightFace buffalo_l loaded")
        return app


def unload() -> bool:
    """Drop the loaded FaceAnalysis so its memory can be returned. True if it was loaded."""
    global _app
    with _lock:
        loaded = _app is not None
        _app = None
    return loaded


def warm_up() -> None:
    """Pre-load the InsightFace sessions and force ONNX graph initialization.

    Runs a dummy detection pass on a zeroed 640x640 frame (the configured
    det_size) so the first /api/search/face after boot doesn't pay the model
    load inside the request. Call once per worker process at startup;
    failures propagate to the caller (the app logs + continues, keeping the
    lazy path as fallback).
    """
    app = _load()
    app.get(np.zeros((640, 640, 3), dtype=np.uint8))
    log.info("InsightFace warm-up done (detection)")


def detect_faces(image: np.ndarray) -> list[dict]:
    """Detect faces in a BGR numpy image (H,W,3).

    Returns a list of dicts:
      {bbox: [x1,y1,x2,y2] (pixels), confidence: float, embedding: np.ndarray (512,)}
    """
    app = _load()
    try:
        faces = app.get(image)
    except Exception as exc:  # pragma: no cover
        log.warning("face detection failed: %s", exc)
        return []
    out = []
    for f in faces:
        out.append(
            {
                "bbox": [float(f.bbox[0]), float(f.bbox[1]), float(f.bbox[2]), float(f.bbox[3])],
                "confidence": float(f.det_score),
                "embedding": f.normed_embedding.astype(np.float32),
            }
        )
    return out


def embed_query_face(image: np.ndarray) -> np.ndarray | None:
    """Embed a single query face image for 'who is this?' search.

    Returns the 512-d normalized embedding or None if no face found.
    """
    faces = detect_faces(image)
    if not faces:
        return None
    # Take the largest face as the query.
    largest = max(faces, key=lambda f: (f["bbox"][2] - f["bbox"][0]) * (f["bbox"][3] - f["bbox"][1]))
    return largest["embedding"]
