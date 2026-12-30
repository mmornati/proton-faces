"""Search route handlers: text search and face similarity search.

Handlers are defined as module-level functions so they can be re-exported
from ``api.py`` (tests call them as ``api.api_search(...)`` etc.).
"""
from __future__ import annotations

import datetime as dt
import io
import logging

from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, UploadFile

import api  # noqa: E402  (intentional: see api_common docstring)
import store
import telemetry
from auth import CurrentUser, require_role, require_user

log = logging.getLogger("api")

router = APIRouter()


@router.get("/api/search")
def api_search(q: str = Query(..., max_length=300), limit: int = 60, offset: int = 0,
                person: list[int] | None = Query(None), place: str | None = None,
                tag: str | None = None, date_from: int | None = None, date_to: int | None = None,
                only_favorites: bool = False, sort: str = "relevance", detect_place: bool = True,
                detect_people: bool = True, detect_dates: bool = True, detect_text: bool = True, tz_offset: int = 0,
                kind: str | None = None,
                user: CurrentUser = Depends(require_user)):
    """Semantic text search over photo captions, optionally within filters.

    A city of the library named in ``q`` ("maison willems") restricts the search to
    the photos taken there and the rest of ``q`` ranks them (``detect_place=false``
    turns this off; an explicit ``place`` filter wins). Named people ("anna plage") and
    dates ("plage été 2022") are read the same way, with ``detect_people`` and
    ``detect_dates``; ``tz_offset`` is the browser's ``getTimezoneOffset()``. ``sort`` is ``relevance``,
    ``date_desc`` or ``date_asc``: the date orders sort the best matches by date.

    With ``OCR_ENABLED``, photos where every word left in ``q`` is written come first
    (``detect_text=false`` ranks by appearance only).
    """
    import search_query

    q = (q or "").strip()
    if not q:
        raise HTTPException(400, "q required")
    if sort not in api.SEARCH_SORTS:
        raise HTTPException(400, f"sort must be one of {', '.join(api.SEARCH_SORTS)}")
    tz_offset = max(-840, min(840, tz_offset))
    local_now = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=tz_offset)
    parsed = search_query.parse(
        q,
        api._city_index() if detect_place and not place else {},
        api._people_index() if detect_people and not person else {},
        local_now.date() if detect_dates and date_from is None and date_to is None else None,
    )
    if parsed.dates:
        date_from, date_to = parsed.dates.timestamps(tz_offset)
    filters = api._photo_filters(person, place, tag, date_from, date_to, only_favorites, user.id, kind=kind)
    filters["person_groups"] = [ids for _name, ids in parsed.people]
    interpreted = None
    if parsed.city or parsed.people or parsed.dates:
        interpreted = {"place": parsed.city, "query": parsed.text}
        if parsed.people:
            interpreted["people"] = [name for name, _ids in parsed.people]
        if parsed.dates:
            interpreted["dates"] = parsed.dates.label
    if interpreted and not parsed.text:
        page = {"limit": api._clamp_search_limit(limit), "offset": api._clamp_offset(offset),
                "oldest_first": sort == "date_asc", **filters}
        rows = api.photos_in_places(parsed.places, **page) if parsed.city else api.filtered_photos(**page)
        out = api._search_results([(r["uid"], None, r) for r in rows], user.id)
        out["interpreted"] = interpreted
        return out
    model = api._serving_model()
    try:
        with telemetry.search_timer("text", "embed"):
            api.note_model_use()
            vec = api.embed_text(parsed.text, model)
    except Exception as exc:
        log.warning("clip text embed failed: %s", exc)
        raise HTTPException(503, "CLIP model unavailable")
    allowed = None
    if parsed.city:
        allowed = api.photo_uids_in_places(parsed.places, **filters)
    elif (person or parsed.people or place or tag or kind or only_favorites
          or date_from is not None or date_to is not None):
        allowed = api.filtered_photo_uids(**filters)
    with telemetry.search_timer("text", "match"):
        written = None
        if detect_text and api.settings.ocr_enabled:
            written = store.photos_with_words(search_query.written_words(parsed.text))
            if allowed is not None:
                written &= allowed
        out = api._semantic_search(vec, limit, user.id, offset, allowed, sort, model, first=written)
    if written:
        interpreted = {**(interpreted or {"place": None, "query": parsed.text}), "text": parsed.text}
    if interpreted:
        out["interpreted"] = interpreted
    return out


SAVED_SEARCHES_MAX = 100
_SAVED_TEXT_FIELDS = ("q", "place", "tag", "kind", "from", "to")


@router.get("/api/searches")
def api_saved_searches(user: CurrentUser = Depends(require_user)):
    """The user's saved searches."""
    searches = store.saved_searches(user.id)
    names = {p["id"]: p["name"] for p in store.people_by_ids([i for s in searches for i in s["query"]["people"]])}
    for s in searches:
        s["query"]["people"] = [{"id": i, "name": names.get(i)} for i in s["query"]["people"]]
    return {"searches": searches}


@router.post("/api/searches")
def api_save_search(body: dict = Body(...), user: CurrentUser = Depends(require_role("write"))):
    """Save a search (text and filters) under a name; the same name replaces it."""
    name, query = body.get("name"), body.get("query")
    if not isinstance(name, str) or not name.strip() or len(name) > 80:
        raise HTTPException(400, "name required (80 characters at most)")
    if not isinstance(query, dict):
        raise HTTPException(400, "query required")
    clean: dict = {}
    for field in _SAVED_TEXT_FIELDS:
        value = query.get(field) or ""
        if not isinstance(value, str) or len(value) > 300:
            raise HTTPException(400, f"invalid {field}")
        clean[field] = value
    people = query.get("people") or []
    if not isinstance(people, list) or not all(type(p) is int for p in people):
        raise HTTPException(400, "invalid people")
    clean["people"] = people[:store.FILTER_MAX_PEOPLE]
    clean["fav"] = bool(query.get("fav"))
    if not any(clean.values()):
        raise HTTPException(400, "empty search")
    existing = store.saved_searches(user.id)
    if len(existing) >= SAVED_SEARCHES_MAX and name.strip() not in {s["name"] for s in existing}:
        raise HTTPException(409, "too many saved searches")
    return {"id": store.save_search(user.id, name.strip(), clean)}


@router.delete("/api/searches/{search_id}")
def api_delete_saved_search(search_id: int, user: CurrentUser = Depends(require_role("write"))):
    if not store.delete_saved_search(user.id, search_id):
        raise HTTPException(404, "saved search not found")
    return {"ok": True}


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
        api.note_model_use()
        emb = api.embed_query_face(bgr)
    if emb is None:
        raise HTTPException(404, "no face found in image")
    with telemetry.search_timer("face", "match"):
        return api._face_similarity(emb, limit, user.id)
