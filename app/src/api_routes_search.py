"""Search route handlers: text search and face similarity search.

Handlers are defined as module-level functions so they can be re-exported
from ``api.py`` (tests call them as ``api.api_search(...)`` etc.).
"""
from __future__ import annotations

import io
import logging

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile

import api  # noqa: E402  (intentional: see api_common docstring)
import telemetry
from auth import CurrentUser, require_user

log = logging.getLogger("api")

router = APIRouter()


@router.get("/api/search")
def api_search(q: str, limit: int = 60, offset: int = 0,
                person: list[int] | None = Query(None), place: str | None = None,
                tag: str | None = None, date_from: int | None = None, date_to: int | None = None,
                only_favorites: bool = False, sort: str = "relevance", detect_place: bool = True,
                user: CurrentUser = Depends(require_user)):
    """Semantic text search over photo captions, optionally within filters.

    A city of the library named in ``q`` ("maison willems") restricts the search to
    the photos taken there and the rest of ``q`` ranks them (``detect_place=false``
    turns this off; an explicit ``place`` filter wins). ``sort`` is ``relevance``,
    ``date_desc`` or ``date_asc``: the date orders sort the best matches by date.
    """
    import search_query

    q = (q or "").strip()
    if not q:
        raise HTTPException(400, "q required")
    if sort not in api.SEARCH_SORTS:
        raise HTTPException(400, f"sort must be one of {', '.join(api.SEARCH_SORTS)}")
    parsed = search_query.ParsedQuery(text=q)
    if detect_place and not place:
        parsed = search_query.parse(q, api._city_index())
    filters = api._photo_filters(person, place, tag, date_from, date_to, only_favorites, user.id)
    interpreted = {"place": parsed.city, "query": parsed.text} if parsed.city else None
    if parsed.city and not parsed.text:
        rows = api.photos_in_places(parsed.places, limit=api._clamp_search_limit(limit),
                                    offset=api._clamp_offset(offset), oldest_first=(sort == "date_asc"),
                                    **filters)
        out = api._search_results([(r["uid"], None, r) for r in rows], user.id)
        out["interpreted"] = interpreted
        return out
    model = api._serving_model()
    try:
        with telemetry.search_timer("text", "embed"):
            vec = api.embed_text(parsed.text, model)
    except Exception as exc:
        log.warning("clip text embed failed: %s", exc)
        raise HTTPException(503, "CLIP model unavailable")
    allowed = None
    if parsed.city:
        allowed = api.photo_uids_in_places(parsed.places, **filters)
    elif person or place or tag or date_from is not None or date_to is not None or only_favorites:
        allowed = api.filtered_photo_uids(**filters)
    with telemetry.search_timer("text", "match"):
        out = api._semantic_search(vec, limit, user.id, offset, allowed, sort, model)
    if interpreted:
        out["interpreted"] = interpreted
    return out


_pixel_cap_applied = False


def _apply_pixel_cap() -> None:
    """Set PIL's decompression-bomb ceiling once per process (not per request)."""
    global _pixel_cap_applied
    if _pixel_cap_applied:
        return
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = api.FACE_SEARCH_MAX_IMAGE_PIXELS
    _pixel_cap_applied = True


@router.post("/api/search/face")
def api_search_face(file: UploadFile = File(...),
                    limit: int = 50,
                    user: CurrentUser = Depends(require_user)):
    """Find photos containing a face similar to the uploaded image.

    Plain ``def`` on purpose: PIL decode, InsightFace inference and the
    face-matrix matmul are CPU-bound, so Starlette runs this handler on its
    threadpool instead of the event loop. The upload is read with a hard
    byte ceiling (F-09): at most ``FACE_SEARCH_MAX_UPLOAD_BYTES + 1`` bytes
    are ever materialised, so an oversized body is rejected before it is
    buffered in full.
    """
    raw = file.file.read(api.FACE_SEARCH_MAX_UPLOAD_BYTES + 1)
    if len(raw) > api.FACE_SEARCH_MAX_UPLOAD_BYTES:
        raise HTTPException(413, "upload too large")
    try:
        import numpy as np
        from PIL import Image
        _apply_pixel_cap()
        with Image.open(io.BytesIO(raw)) as img:
            w, h = img.size
            if w * h > api.FACE_SEARCH_MAX_IMAGE_PIXELS:
                raise HTTPException(413, "image too large")
            img.load()
            arr = np.asarray(img.convert("RGB"))
            bgr = arr[:, :, ::-1].copy()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"could not read image: {exc}")
    with telemetry.search_timer("face", "embed"):
        emb = api.embed_query_face(bgr)
    if emb is None:
        raise HTTPException(404, "no face found in image")
    with telemetry.search_timer("face", "match"):
        return api._face_similarity(emb, limit, user.id)
