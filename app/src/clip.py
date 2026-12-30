"""CLIP image + text embeddings for object/scene semantic search.

Zero-shot text queries ("dog", "car", "Lille cathedral") are matched against
per-photo CLIP embeddings stored in the clips table.

Runs OpenAI CLIP ViT-B-32 through ONNX Runtime (no PyTorch dependency).
Models: Xenova/clip-vit-base-patch32 export (vision_model.onnx +
text_model.onnx + tokenizer.json), baked into the image at /models/clip.

Text queries go through the multilingual student model
sentence-transformers/clip-ViT-B-32-multilingual-v1 when it is present in
/models/mclip (DistilBERT ONNX + mean pooling + a 768->512 projection). It was
distilled into the same embedding space as the CLIP ViT-B-32 text encoder, so
"un chien sur la plage" lands next to "a dog on the beach" and the stored image
embeddings need no re-indexing. Set SEARCH_MULTILINGUAL=0 to use the English
CLIP text encoder instead; it is also the fallback when the files are missing.

SEARCH_MODEL=siglip2 switches to Google's SigLIP 2 ViT-B/16 (immich-app ONNX
export, in /models/siglip2): one natively multilingual model for both sides,
768-d vectors in a space of their own, so the library is re-embedded. Every
function below takes an optional ``model``; it defaults to the configured one.
"""
from __future__ import annotations

import json
import logging
import os
import string
import threading
import time

import numpy as np
from PIL import Image, ImageOps

import telemetry
from config import settings

log = logging.getLogger("clip")

# CLIP preprocessing constants (transformers CLIPFeatureExtractor defaults).
_MEAN = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
_STD = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)
_SIZE = 224
_SEQ = 77  # CLIP context length
_PAD_ID = 49407  # <|endoftext|>
_BOS_ID = 49406  # <|startoftext|>

_lock = threading.Lock()
_sess_vision = None
_sess_text = None
_tokenizer = None
_sess_mtext = None
_mtokenizer = None
_mproj = None  # (512, 768) projection of the multilingual student

_MSEQ = 128  # multilingual tokenizer truncation (queries are short)

# SigLIP 2 (ViT-B-16-SigLIP2__webli): squash-resize to 224, mean = std = 0.5;
# text lowercased without punctuation (open_clip "canonicalize"), Gemma
# tokens + <eos>, right-padded with id 0 to 64, fed as int32.
_SIG_SIZE = 224
_SIG_SEQ = 64
_SIG_PAD_ID = 0
_SIG_FILES = ("visual.onnx", "textual.onnx", "tokenizer.json")
_sess_svision = None
_sess_stext = None
_stokenizer = None
_PUNCT = str.maketrans("", "", string.punctuation)

EMBED_DIMS = {"clip": 512, "siglip2": 768}
_MCLIP_FILES = ("model.onnx", "tokenizer.json", "dense.safetensors")


def _model_dir():
    return settings.models_dir / "clip"


def _mclip_dir():
    return settings.models_dir / "mclip"


def _siglip_dir():
    return settings.models_dir / "siglip2"


def _model(model: str | None) -> str:
    return model or settings.search_model


def _siglip_session(name: str):
    import onnxruntime as ort

    return ort.InferenceSession(
        str(_siglip_dir() / name), sess_options=_session_options(ort), providers=["CPUExecutionProvider"],
    )


def _load_siglip_vision():
    global _sess_svision
    sess = _sess_svision  # local: unload() may clear the global between test and return
    if sess is not None:
        return sess
    with _lock:
        if _sess_svision is None:
            start = time.perf_counter()
            _sess_svision = _siglip_session("visual.onnx")
            telemetry.record_model_load("siglip2_vision", time.perf_counter() - start)
            log.info("SigLIP 2 image encoder loaded")
        return _sess_svision


def _load_tokenizer(path, max_length: int, pad: tuple[int, str] | None = None):
    """Truncates to ``max_length``; pads to it with ``pad`` = (id, token) when given."""
    from tokenizers import Padding, Tokenizer, Truncation

    tokenizer = Tokenizer.from_file(str(path))
    tokenizer.truncation = Truncation(max_length=max_length)
    tokenizer.padding = Padding(length=max_length, pad_id=pad[0], pad_token=pad[1]) if pad else None
    return tokenizer.compile()


def _load_siglip_text():
    global _sess_stext, _stokenizer
    sess, tokenizer = _sess_stext, _stokenizer
    if sess is not None and tokenizer is not None:
        return sess, tokenizer
    with _lock:
        if _sess_stext is None:
            start = time.perf_counter()
            _stokenizer = _load_tokenizer(_siglip_dir() / "tokenizer.json", _SIG_SEQ, (_SIG_PAD_ID, "<pad>"))
            _sess_stext = _siglip_session("textual.onnx")
            telemetry.record_model_load("siglip2_text", time.perf_counter() - start)
            log.info("SigLIP 2 text encoder loaded")
        return _sess_stext, _stokenizer


def _siglip_canonical(text: str) -> str:
    return " ".join(text.lower().translate(_PUNCT).split())


def _embed_text_siglip(text: str) -> np.ndarray:
    sess, tokenizer = _load_siglip_text()
    ids = np.array([tokenizer.encode(_siglip_canonical(text)).ids], dtype=np.int32)
    out = sess.run(None, {"text": ids})[0]
    return _l2norm(out).astype(np.float32)[0]


def _preprocess_siglip(img: Image.Image) -> np.ndarray:
    img = img.convert("RGB").resize((_SIG_SIZE, _SIG_SIZE), Image.Resampling.BICUBIC)
    arr = (np.asarray(img, dtype=np.float32) / 255.0 - 0.5) / 0.5
    return arr.transpose(2, 0, 1)[np.newaxis, ...]


def multilingual_enabled() -> bool:
    """True when text queries should use the multilingual encoder.

    On by default (SEARCH_MULTILINGUAL=1) whenever its files are present, so a
    dev setup without them keeps working on the English encoder.
    """
    if os.environ.get("SEARCH_MULTILINGUAL", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    d = _mclip_dir()
    return all((d / f).is_file() for f in _MCLIP_FILES)


def _read_safetensors_matrix(path) -> np.ndarray:
    """Read the single float32 tensor of a safetensors file without the library.

    Format: 8-byte little-endian header length, a JSON header, then raw data.
    """
    with open(path, "rb") as fh:
        n = int.from_bytes(fh.read(8), "little")
        header = json.loads(fh.read(n))
        data = fh.read()
    tensors = {k: v for k, v in header.items() if k != "__metadata__"}
    if len(tensors) != 1:
        raise ValueError(f"expected one tensor in {path}, found {len(tensors)}")
    (meta,) = tensors.values()
    if meta["dtype"] != "F32":
        raise ValueError(f"unsupported dtype {meta['dtype']} in {path}")
    start, end = meta["data_offsets"]
    return np.frombuffer(data[start:end], dtype="<f4").reshape(meta["shape"]).astype(np.float32)


def _session_options(ort, threads: int | None = None):
    """Build ORT SessionOptions with a bounded intra-op thread pool.

    Each InferenceSession otherwise spawns one thread per physical core,
    so N sessions on a multi-core box oversubscribe the CPU. Default 1
    thread keeps the indexer's WORKERS + CLIP sessions from fighting for
    cores; override with ORT_INTRA_OP_THREADS.
    """
    so = ort.SessionOptions()
    so.intra_op_num_threads = threads if threads is not None else _intra_op_threads()
    return so


def _intra_op_threads() -> int:
    raw = os.environ.get("ORT_INTRA_OP_THREADS", "1")
    try:
        return max(1, int(raw))
    except ValueError:
        log.warning("ORT_INTRA_OP_THREADS=%r is not an int; using 1", raw)
        return 1


def _load_vision():
    """The image encoder. The indexer needs only this one."""
    global _sess_vision
    sess = _sess_vision
    if sess is not None:
        return sess
    with _lock:
        if _sess_vision is not None:
            return _sess_vision
        start = time.perf_counter()
        import onnxruntime as ort

        vision_path = _model_dir() / "vision_model.onnx"
        _sess_vision = ort.InferenceSession(
            str(vision_path),
            sess_options=_session_options(ort),
            providers=["CPUExecutionProvider"],
        )
        telemetry.record_model_load("clip_vision", time.perf_counter() - start)
        log.info("CLIP ONNX loaded (%s)", vision_path.name)
        return _sess_vision


def _load_text():
    """The text encoder and its tokenizer. The API needs only these."""
    global _sess_text, _tokenizer
    sess, tokenizer = _sess_text, _tokenizer
    if sess is not None and tokenizer is not None:
        return sess, tokenizer
    with _lock:
        if _sess_text is not None:
            return _sess_text, _tokenizer
        start = time.perf_counter()
        import onnxruntime as ort

        clip_dir = _model_dir()
        text_path = clip_dir / "text_model.onnx"
        _tokenizer = _load_tokenizer(clip_dir / "tokenizer.json", _SEQ, (_PAD_ID, "<|endoftext|>"))
        _sess_text = ort.InferenceSession(
            str(text_path),
            sess_options=_session_options(ort),
            providers=["CPUExecutionProvider"],
        )
        telemetry.record_model_load("clip_text", time.perf_counter() - start)
        log.info("CLIP ONNX loaded (%s)", text_path.name)
        return _sess_text, _tokenizer


def _load_mtext():
    """The multilingual text encoder: ONNX session, tokenizer, projection."""
    global _sess_mtext, _mtokenizer, _mproj
    loaded = _sess_mtext, _mtokenizer, _mproj
    if all(x is not None for x in loaded):
        return loaded
    with _lock:
        if _sess_mtext is not None:
            return _sess_mtext, _mtokenizer, _mproj
        start = time.perf_counter()
        import onnxruntime as ort

        d = _mclip_dir()
        tokenizer = _load_tokenizer(d / "tokenizer.json", _MSEQ)
        proj = _read_safetensors_matrix(d / "dense.safetensors")
        sess = ort.InferenceSession(
            str(d / "model.onnx"),
            sess_options=_session_options(ort),
            providers=["CPUExecutionProvider"],
        )
        _mtokenizer, _mproj, _sess_mtext = tokenizer, proj, sess
        telemetry.record_model_load("clip_text_multilingual", time.perf_counter() - start)
        log.info("multilingual CLIP text encoder loaded")
        return _sess_mtext, _mtokenizer, _mproj


def _embed_text_multilingual(text: str) -> np.ndarray:
    sess, tokenizer, proj = _load_mtext()
    enc = tokenizer.encode(text)
    ids = np.array([enc.ids], dtype=np.int64)
    mask = np.array([enc.attention_mask], dtype=np.int64)
    feed = {"input_ids": ids, "attention_mask": mask}
    names = {i.name for i in sess.get_inputs()}
    hidden = sess.run(None, {k: v for k, v in feed.items() if k in names})[0]  # (1, T, 768)
    m = mask[..., None].astype(np.float32)
    pooled = (hidden * m).sum(axis=1) / np.maximum(m.sum(axis=1), 1e-9)  # mean pooling
    out = pooled @ proj.T  # (1, 512), same space as CLIP text_embeds
    return _l2norm(out).astype(np.float32)[0]


def unload() -> bool:
    """Drop the loaded sessions so their memory can be returned. True if any was loaded.

    A call already running on another thread keeps its own reference to the
    session and finishes normally; the next call reloads.
    """
    global _sess_vision, _sess_text, _tokenizer, _sess_mtext, _mtokenizer, _mproj
    global _sess_svision, _sess_stext, _stokenizer
    with _lock:
        loaded = any(x is not None for x in (_sess_vision, _sess_text, _sess_mtext, _sess_svision, _sess_stext))
        _sess_svision = None
        _sess_stext = None
        _stokenizer = None
        _sess_vision = None
        _sess_text = None
        _tokenizer = None
        _sess_mtext = None
        _mtokenizer = None
        _mproj = None
    return loaded


def warm_up_text(model: str | None = None) -> None:
    """Pre-load the text encoder and force ONNX graph initialization.

    The API only ever embeds search queries, so this is all it warms: the
    image encoder (the larger of the two) stays unloaded there. Call once
    per worker process at startup; failures propagate to the caller (the
    app logs + continues, keeping the lazy path as fallback).
    """
    if _model(model) == "siglip2":
        _embed_text_siglip("a beach")
        log.info("SigLIP 2 warm-up done (text)")
        return
    if multilingual_enabled():
        _embed_text_multilingual("a beach")
        log.info("CLIP warm-up done (multilingual text)")
        return
    sess_text, tokenizer = _load_text()
    input_ids = np.asarray([tokenizer.encode("a beach").ids], dtype=np.int64)
    sess_text.run(None, {"input_ids": input_ids})
    log.info("CLIP ONNX warm-up done (text)")


def warm_up() -> None:
    """Pre-load both encoders (vision + text)."""
    if settings.search_model == "siglip2":
        _load_siglip_vision().run(None, {"image": np.zeros((1, 3, _SIG_SIZE, _SIG_SIZE), dtype=np.float32)})
        warm_up_text()
        return
    sess_vision = _load_vision()
    pixel_values = np.zeros((1, 3, _SIZE, _SIZE), dtype=np.float32)
    sess_vision.run(None, {"pixel_values": pixel_values})
    warm_up_text()


def _preprocess(img: Image.Image) -> np.ndarray:
    """RGB image -> normalized [1, 3, 224, 224] float32 tensor."""
    img = img.convert("RGB")
    img = ImageOps.fit(
        img, (_SIZE, _SIZE), method=Image.Resampling.BICUBIC, centering=(0.5, 0.5)
    )
    arr = np.asarray(img, dtype=np.float32) / 255.0
    arr = (arr - _MEAN) / _STD
    arr = arr.transpose(2, 0, 1)  # HWC -> CHW
    return arr[np.newaxis, ...]


def _l2norm(v: np.ndarray) -> np.ndarray:
    norm = np.linalg.norm(v, axis=-1, keepdims=True)
    return v / np.maximum(norm, 1e-12)


def embed_image(path: str) -> np.ndarray | None:
    """Embed a local image file into a normalized 512-d CLIP vector."""
    try:
        img = Image.open(path).convert("RGB")
    except Exception as exc:  # pragma: no cover
        log.warning("could not open %s: %s", path, exc)
        return None
    return embed_pil(img)


def embed_batch(images: list[Image.Image], model: str | None = None) -> np.ndarray | None:
    """Normalized (N, 512) CLIP vectors for N images in a single session.run.

    ONNX CPU inference batches cheaply: with intra_op=1 the matmul reuses
    per-core work across the batch, so the indexer embeds several photos per
    session call instead of paying the per-call overhead N times (issue #98).
    """
    if not images:
        return None
    if _model(model) == "siglip2":
        sess = _load_siglip_vision()  # the export takes one image per run
        out = np.concatenate([sess.run(None, {"image": _preprocess_siglip(img)})[0] for img in images], axis=0)
        return _l2norm(out).astype(np.float32)
    sess = _load_vision()
    pixel_values = np.concatenate([_preprocess(img) for img in images], axis=0)  # (N,3,224,224)
    out = sess.run(None, {"pixel_values": pixel_values})[0]  # image_embeds (N,512)
    return _l2norm(out).astype(np.float32)


def embed_pil(img: Image.Image, model: str | None = None) -> np.ndarray | None:
    out = embed_batch([img], model)
    return None if out is None else out[0]


def embed_text(text: str, model: str | None = None) -> np.ndarray:
    """Embed a free-text query into a normalized vector of ``model``'s space.

    CLIP: any language when the multilingual encoder is installed, English
    otherwise. SigLIP 2 is multilingual on its own.
    """
    if _model(model) == "siglip2":
        return _embed_text_siglip(text)
    if multilingual_enabled():
        return _embed_text_multilingual(text)
    sess, tokenizer = _load_text()
    ids = tokenizer.encode(text).ids
    input_ids = np.array([ids], dtype=np.int64)
    out = sess.run(None, {"input_ids": input_ids})[0]  # text_embeds
    return _l2norm(out).astype(np.float32)[0]
