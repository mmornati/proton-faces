"""Text written in photos (signs, tickets, screenshots), for search. Off unless OCR_ENABLED=1.

PP-OCRv6 small (Apache-2.0) in two ONNX files at /models/ocr: a detector that
outlines the lines of text and a recognizer that reads each one. The pre- and
post-processing follow the reference pipeline (RapidOCR), reduced to what search
needs and to OpenCV, which insightface already brings in.

Most photos hold no text, so a first detection at thumbnail size rules them out
cheaply and only the others are enlarged and read.
"""
from __future__ import annotations

import logging
import math
import threading
import time

import numpy as np

import telemetry
from config import settings
from search_query import text_words

log = logging.getLogger("ocr")

FILES = ("det.onnx", "rec.onnx")
MIN_CONFIDENCE = 0.6
MAX_CHARS = 4000
_MAX_LINES = 200
# The enlarged pass: at least this short a side, without letting a panorama grow
# past the long one. The detector's memory follows its input: 736 px finds 2 %
# more words than 640 but peaks at 1 GB instead of 560 MB.
_SHORT_SIDE = 640
_LONG_SIDE = 1000
_PIXEL_THRESHOLD = 0.3
_BOX_THRESHOLD = 0.5
_UNCLIP = 1.6
_REC_HEIGHT = 48
_REC_MIN_RATIO = 320 / 48
_REC_MAX_RATIO = 25

_lock = threading.Lock()
_sess_det = None
_sess_rec = None
_characters: list[str] | None = None


def available() -> bool:
    return all((settings.models_dir / "ocr" / f).is_file() for f in FILES)


def _load():
    global _sess_det, _sess_rec, _characters
    with _lock:
        if _characters is None:
            import onnxruntime as ort

            from clip import _session_options

            def session(name: str):
                options = _session_options(ort)
                # Every image has its own size: the arena would keep the largest of each.
                options.enable_cpu_mem_arena = False
                return ort.InferenceSession(str(settings.models_dir / "ocr" / name), sess_options=options,
                                            providers=["CPUExecutionProvider"])

            start = time.perf_counter()
            _sess_det, _sess_rec = session("det.onnx"), session("rec.onnx")
            listed = _sess_rec.get_modelmeta().custom_metadata_map["character"].splitlines()
            _characters = ["", *listed, " "]
            telemetry.record_model_load("ocr", time.perf_counter() - start)
            log.info("OCR models loaded")
        return _sess_det, _sess_rec, _characters


def _normalized(img: np.ndarray) -> np.ndarray:
    return ((img.astype(np.float32) / 255 - 0.5) / 0.5).transpose(2, 0, 1)


def _detect(img: np.ndarray, ratio: float) -> list[np.ndarray]:
    """Corners (clockwise from top left) of each line of text, in the pixels of ``img``."""
    import cv2

    h, w = img.shape[:2]
    size = [max(32, round(side * ratio / 32) * 32) for side in (w, h)]
    sess = _load()[0]
    heat = sess.run(None, {sess.get_inputs()[0].name: _normalized(cv2.resize(img, size))[None]})[0][0, 0]
    mask = cv2.dilate((heat > _PIXEL_THRESHOLD).astype(np.uint8), np.ones((2, 2), np.uint8))
    contours = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)[-2]
    boxes = []
    for contour in contours[:1000]:
        center, (bw, bh), angle = cv2.minAreaRect(contour)
        if min(bw, bh) < 3:
            continue
        corners = cv2.boxPoints((center, (bw, bh), angle))
        x0, y0 = np.maximum(np.floor(corners.min(0)).astype(int), 0)
        x1, y1 = np.ceil(corners.max(0)).astype(int) + 1
        region = heat[y0:y1, x0:x1]
        inside = np.zeros(region.shape, np.uint8)
        cv2.fillPoly(inside, [(corners - (x0, y0)).astype(np.int32)], 1)
        if cv2.mean(region, inside)[0] < _BOX_THRESHOLD:
            continue
        grow = 2 * bw * bh * _UNCLIP / (2 * (bw + bh))
        corners = cv2.boxPoints((center, (bw + grow, bh + grow), angle))
        corners = np.clip(corners * (w / size[0], h / size[1]), 0, (w, h))
        by_x = corners[np.argsort(corners[:, 0], kind="stable")]
        left, right = by_x[:2], by_x[2:]
        (tl, bl), (tr, br) = left[np.argsort(left[:, 1])], right[np.argsort(right[:, 1])]
        boxes.append(np.float32([tl, tr, br, bl]))
    boxes.sort(key=lambda b: (b[0][1], b[0][0]))
    return boxes[:_MAX_LINES]


def _cut(img: np.ndarray, box: np.ndarray) -> np.ndarray | None:
    import cv2

    w = int(max(np.linalg.norm(box[0] - box[1]), np.linalg.norm(box[2] - box[3])))
    h = int(max(np.linalg.norm(box[0] - box[3]), np.linalg.norm(box[1] - box[2])))
    if w < 3 or h < 3:
        return None
    flat = cv2.getPerspectiveTransform(box, np.float32([[0, 0], [w, 0], [w, h], [0, h]]))
    line = cv2.warpPerspective(img, flat, (w, h), borderMode=cv2.BORDER_REPLICATE, flags=cv2.INTER_CUBIC)
    return np.rot90(line) if h >= 1.5 * w else line


def _decode(probs: np.ndarray, characters: list[str]) -> tuple[str, float]:
    """Best text of one line (CTC: repeats merged, class 0 is "no character") and its mean confidence."""
    best = probs.argmax(1)
    keep = best != 0
    keep[1:] &= best[1:] != best[:-1]
    if not keep.any():
        return "", 0.0
    return "".join(characters[i] for i in best[keep]), float(probs.max(1)[keep].mean())


def _recognize(line: np.ndarray) -> tuple[str, float]:
    import cv2

    _, sess, characters = _load()
    h, w = line.shape[:2]
    width = int(_REC_HEIGHT * min(max(_REC_MIN_RATIO, w / h), _REC_MAX_RATIO))
    fitted = min(width, math.ceil(_REC_HEIGHT * w / h))
    padded = np.zeros((1, 3, _REC_HEIGHT, width), np.float32)
    padded[0, :, :, :fitted] = _normalized(cv2.resize(line, (fitted, _REC_HEIGHT)))
    return _decode(sess.run(None, {sess.get_inputs()[0].name: padded})[0][0], characters)


def read_text(image) -> str:
    """The text written in a PIL image, one line per line of text; "" when there is none."""
    img = np.asarray(image.convert("RGB"))[:, :, ::-1]
    if not _detect(img, 1.0):
        return ""
    short, long = sorted(img.shape[:2])
    lines = []
    for box in _detect(img, max(1.0, min(_SHORT_SIDE / short, _LONG_SIDE / long))):
        line = _cut(img, box)
        if line is not None:
            text, confidence = _recognize(line)
            if confidence >= MIN_CONFIDENCE:
                lines.append(text)
    return "\n".join(lines)[:MAX_CHARS]


def read_words(image) -> str:
    """The words written in a PIL image, as ``store.set_photo_words`` keeps them."""
    return " ".join(text_words(read_text(image)))
