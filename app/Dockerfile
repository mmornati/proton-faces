# proton-faces app image.
#
# ML model weights are baked in at build time so the container has no
# runtime download step: InsightFace buffalo_l + OpenCLIP ViT-B-32 + SigLIP 2.
#
# Python version: the newest one onnxruntime ships wheels for. onnxruntime
# has no source distribution, so a base image newer than its wheels fails at
# `pip install` (3.15 did, with onnxruntime 1.32.0 offering cp311-cp314
# only). Dependabot is told to hold the base image in .github/dependabot.yml;
# bump both together. Everything else in requirements*.txt already has
# cp315 or abi3 wheels, or builds from source (reverse_geocoder).

# Two stages: the builder compiles wheels (reverse_geocoder's Cython
# extension needs build-essential) and downloads + verifies the models; the
# runtime image only receives the virtualenv and /models, so compilers, curl
# and unzip never ship. The base is pinned by digest (Dependabot bumps it);
# both stages must use the same one so compiled extensions match the runtime.
FROM python:3.14-slim@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0 AS builder

# onnxruntime wheels need libgomp1 (also for the warm-up run below);
# build-essential compiles reverse_geocoder; curl downloads the baked CLIP
# models; unzip extracts the pinned buffalo_l release asset.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libgomp1 libglib2.0-0 build-essential curl unzip \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH

WORKDIR /app

COPY requirements.txt requirements-core.txt requirements-ml.txt .
RUN pip install --no-cache-dir -r requirements.txt

# --- bake in ML models ---
# Models live at /models in the image (MODELS_DIR env below); the data volume
# holds only thumbnails + SQLite, not model weights.
#
# Supply-chain hardening (issue #50): every downloaded artifact is pinned to an
# immutable revision (HF commit SHA / GitHub release asset) and verified against
# the checksums in models.sha256 via `sha256sum -c` below. A checksum mismatch
# fails the build, so a tampered or swapped asset can never be baked in.
COPY models.sha256 ./

# CLIP ViT-B-32 (OpenAI weights) via ONNX — Xenova export of
# openai/clip-vit-base-patch32. Same weights as the open_clip 'openai'
# pretrained set, so existing CLIP embeddings stay in the same space.
# Pinned to commit d15189d7028b43f1d3e65039190477f6af591c2a (not mutable
# `main`); verified against models.sha256.
# Download once at build time; baked into /models/clip.
RUN mkdir -p /models/clip \
    && curl -fsSL -o /models/clip/vision_model.onnx \
        https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/d15189d7028b43f1d3e65039190477f6af591c2a/onnx/vision_model.onnx \
    && curl -fsSL -o /models/clip/text_model.onnx \
        https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/d15189d7028b43f1d3e65039190477f6af591c2a/onnx/text_model.onnx \
    && curl -fsSL -o /models/clip/tokenizer.json \
        https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/d15189d7028b43f1d3e65039190477f6af591c2a/tokenizer.json \
    && python - <<'PY'
import numpy as np
import onnxruntime as ort
from tokenizers import Padding, Tokenizer, Truncation
# warm up both sessions with a dummy input
vis = ort.InferenceSession("/models/clip/vision_model.onnx", providers=["CPUExecutionProvider"])
txt = ort.InferenceSession("/models/clip/text_model.onnx", providers=["CPUExecutionProvider"])
tok = Tokenizer.from_file("/models/clip/tokenizer.json")
tok.truncation = Truncation(max_length=77)
tok.padding = Padding(length=77, pad_id=49407, pad_token="<|endoftext|>")
tok = tok.compile()
pix = np.zeros((1, 3, 224, 224), dtype=np.float32)
_ = vis.run(None, {"pixel_values": pix})[0]
ids = np.array([tok.encode("a beach").ids], dtype=np.int64)
_ = txt.run(None, {"input_ids": ids})[0]
print("clip onnx models baked")
PY

# Multilingual text encoder for search (French, German, Italian, Spanish… —
# 50+ languages): sentence-transformers/clip-ViT-B-32-multilingual-v1, a
# DistilBERT student distilled into the CLIP ViT-B-32 text space, so it reuses
# the image embeddings above. int8-quantised ONNX export (135 MB; scores match
# the fp32 export to 3 decimals) + its mean-pool -> 768x512 projection weights.
# Pinned to commit 58edf8cada9e398793dca955574a48cbb7f18be2; verified against
# models.sha256. Disable at runtime with SEARCH_MULTILINGUAL=0.
RUN mkdir -p /models/mclip \
    && curl -fsSL -o /models/mclip/model.onnx \
        https://huggingface.co/sentence-transformers/clip-ViT-B-32-multilingual-v1/resolve/58edf8cada9e398793dca955574a48cbb7f18be2/onnx/model_qint8_arm64.onnx \
    && curl -fsSL -o /models/mclip/tokenizer.json \
        https://huggingface.co/sentence-transformers/clip-ViT-B-32-multilingual-v1/resolve/58edf8cada9e398793dca955574a48cbb7f18be2/tokenizer.json \
    && curl -fsSL -o /models/mclip/dense.safetensors \
        https://huggingface.co/sentence-transformers/clip-ViT-B-32-multilingual-v1/resolve/58edf8cada9e398793dca955574a48cbb7f18be2/2_Dense/model.safetensors

# SigLIP 2 ViT-B/16 (Google, webli) for SEARCH_MODEL=siglip2: natively
# multilingual image + text encoders in their own 768-d space. ONNX export by
# immich-app, pinned to commit 5f3fc29104ebcf51e9d893af57604badd51a3ea6 and
# verified against models.sha256. The text encoder's int8 step comes after the
# checksum check below.
RUN mkdir -p /models/siglip2 \
    && curl -fsSL -o /models/siglip2/visual.onnx \
        https://huggingface.co/immich-app/ViT-B-16-SigLIP2__webli/resolve/5f3fc29104ebcf51e9d893af57604badd51a3ea6/visual/model.onnx \
    && curl -fsSL -o /models/siglip2/textual.fp32.onnx \
        https://huggingface.co/immich-app/ViT-B-16-SigLIP2__webli/resolve/5f3fc29104ebcf51e9d893af57604badd51a3ea6/textual/model.onnx \
    && curl -fsSL -o /models/siglip2/tokenizer.json \
        https://huggingface.co/immich-app/ViT-B-16-SigLIP2__webli/resolve/5f3fc29104ebcf51e9d893af57604badd51a3ea6/textual/tokenizer.json

# PP-OCRv6 small (PaddleOCR, Apache-2.0) for OCR_ENABLED=1: a text detector and
# a recognizer covering 50 languages, 31 MB together. Taken from the ONNX export
# inside the RapidOCR wheel on PyPI (the package itself is not installed: it
# pulls a second OpenCV build); verified against models.sha256.
RUN mkdir -p /models/ocr \
    && curl -fsSL -o /tmp/rapidocr.whl \
        https://files.pythonhosted.org/packages/95/6b/9867b4316ef83931a631470c9a79145a4f1206866085363b012b7bf58c75/rapidocr-3.10.1-py3-none-any.whl \
    && unzip -p /tmp/rapidocr.whl rapidocr/models/PP-OCRv6_det_small.onnx > /models/ocr/det.onnx \
    && unzip -p /tmp/rapidocr.whl rapidocr/models/PP-OCRv6_rec_small.onnx > /models/ocr/rec.onnx \
    && rm /tmp/rapidocr.whl

# InsightFace buffalo_l. The upstream `ensure_available` auto-download points at
# an http://d1gsb2o3ihr2l5.cloudfront.net URL that no longer resolves (DNS
# failure), and is not checksum-verifiable. Instead we pull the immutable
# v0.7 GitHub release asset, verify it against models.sha256, and unzip it into
# the exact layout FaceAnalysis expects: /models/insightface/models/buffalo_l/.
# Pre-placing the ONNX files there makes `ensure_available` return early, so the
# runtime never attempts its own (non-verifiable) download.
ENV INSIGHTFACE_HOME=/models/insightface
RUN mkdir -p /models/insightface/models/buffalo_l \
    && curl -fsSL -o /models/insightface/models/buffalo_l.zip \
        https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip

# Verify every baked model asset against the pinned checksums. Runs after all
# downloads; a mismatch aborts the build (issue #50). The checksum file uses
# paths relative to /models, so verify from there.
RUN cd /models && sha256sum -c /app/models.sha256

# SigLIP 2's text encoder is 1.1 GB, mostly its 256k-token Gemma vocabulary
# table. Quantizing only that table (the Gather op) to int8 halves its RAM in
# every app worker with no measurable loss (same retrieval scores on our
# French benchmark); quantizing the whole model costs ~10 points, so the
# matmuls stay fp32. onnx comes with insightface.
RUN python - <<'PY'
from onnxruntime.quantization import QuantType, quantize_dynamic
quantize_dynamic("/models/siglip2/textual.fp32.onnx", "/models/siglip2/textual.onnx",
                 weight_type=QuantType.QInt8, op_types_to_quantize=["Gather"])
PY
RUN rm /models/siglip2/textual.fp32.onnx \
    && python - <<'PY'
import numpy as np
import onnxruntime as ort
vis = ort.InferenceSession("/models/siglip2/visual.onnx", providers=["CPUExecutionProvider"])
txt = ort.InferenceSession("/models/siglip2/textual.onnx", providers=["CPUExecutionProvider"])
assert vis.run(None, {"image": np.zeros((1, 3, 224, 224), np.float32)})[0].shape == (1, 768)
assert txt.run(None, {"text": np.zeros((1, 64), np.int32)})[0].shape == (1, 768)
print("siglip2 onnx models baked")
PY

# Extract buffalo_l into the layout FaceAnalysis expects, then drop the zip.
RUN unzip -o /models/insightface/models/buffalo_l.zip -d /models/insightface/models/buffalo_l/ \
    && rm /models/insightface/models/buffalo_l.zip

FROM python:3.14-slim@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0

# Runtime-only system deps: onnxruntime wheels need libgomp1; ffmpeg extracts
# video poster frames and reads durations via ffprobe.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libgomp1 libglib2.0-0 ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /models /models
ENV PATH=/opt/venv/bin:$PATH
ENV INSIGHTFACE_HOME=/models/insightface

WORKDIR /app
COPY src ./src
WORKDIR /app/src

ENV DATA_DIR=/data
ENV MODELS_DIR=/models
ENV BRIDGE_URL=http://proton-bridge:8090
ENV PORT=8080

EXPOSE 8080

# A fresh named volume inherits the ownership of its mount point in the
# image. Without this directory the volume is created root-owned and the
# UID 1000 process dies on its first mkdir — the demo profile has no bridge
# container to initialise the volume first.
RUN mkdir -p /data && chown 1000:1000 /data

USER 1000:1000

CMD ["python", "main.py"]