"""Structural regression guards for the api.py aggregator + api_routes_*
split (issue #108).

The split relies on two invariants that a future refactor could easily
break silently: every route handler function must still be reachable as
``api.<name>`` (tests, and some handlers themselves, call through that
namespace), and the route table itself must not gain/lose/rename an
endpoint by accident. Both were checked by hand during the #108 code
review (a manual decorator-by-decorator diff against the pre-split
monolith); these tests mechanize that check so it runs on every PR.
"""

from fastapi.routing import APIRoute, APIRouter

import api


def _iter_api_routes():
    """Flatten api.app's routes down to (methods, path, endpoint) triples,
    recursing through however FastAPI currently represents an included
    APIRouter (an internal detail that has changed across FastAPI versions)."""
    seen: set[int] = set()

    def _walk(routes):
        for route in routes:
            if id(route) in seen:
                continue
            seen.add(id(route))
            if isinstance(route, APIRoute):
                yield frozenset(route.methods or ()), route.path, route.endpoint
                continue
            inner_router = getattr(route, "original_router", None)
            if isinstance(inner_router, APIRouter):
                yield from _walk(inner_router.routes)
                continue
            nested = getattr(route, "routes", None)
            if nested:
                yield from _walk(nested)

    yield from _walk(api.app.routes)


# Locked from the route table as of the #108 split + follow-up fix PR.
# A change here should be a deliberate, reviewed edit — not a side effect
# of a module refactor silently dropping, duplicating, or renaming a route.
EXPECTED_ROUTES = {
    ("DELETE", "/api/admin/backups/{name}"),
    ("DELETE", "/api/admin/users/{user_id}"),
    ("GET", "/api/admin/backups"),
    ("GET", "/api/admin/bridge/cache"),
    ("GET", "/api/admin/overview"),
    ("GET", "/api/admin/schedule"),
    ("GET", "/api/admin/sync"),
    ("GET", "/api/admin/users"),
    ("GET", "/api/albums"),
    ("GET", "/api/albums/{album_uid}/photos"),
    ("GET", "/api/auth/limits"),
    ("GET", "/api/auth/me"),
    ("GET", "/api/bridge_health"),
    ("GET", "/api/duplicates"),
    ("GET", "/api/faces/unassigned"),
    ("GET", "/api/faces/{face_id}/crop"),
    ("GET", "/api/faces/{face_id}/suggest"),
    ("GET", "/api/health"),
    ("GET", "/api/map"),
    ("GET", "/api/memories"),
    ("GET", "/api/people"),
    ("GET", "/api/people/duplicates"),
    ("GET", "/api/people/suggested-merges"),
    ("GET", "/api/people/name-suggestions"),
    ("POST", "/api/people/{person_id}/reject"),
    ("GET", "/api/people/{person_id}/cover"),
    ("GET", "/api/people/{person_id}/faces"),
    ("GET", "/api/people/{person_id}/map"),
    ("GET", "/api/people/{person_id}/photos"),
    ("GET", "/api/people/{person_id}/similar"),
    ("GET", "/api/photos"),
    ("GET", "/api/photos/anchors"),
    ("GET", "/api/photos/archived"),
    ("POST", "/api/photos/bulk"),
    ("GET", "/api/people/merges"),
    ("POST", "/api/people/merges/{merge_id}/undo"),
    ("POST", "/api/people/{person_id}/split"),
    ("GET", "/api/photos/{uid}"),
    ("GET", "/api/photos/{uid}/faces"),
    ("GET", "/api/photos/{uid}/full"),
    ("GET", "/api/photos/{uid}/meta"),
    ("GET", "/api/photos/{uid}/tags"),
    ("GET", "/api/photos/{uid}/thumb"),
    ("GET", "/api/places"),
    ("GET", "/api/search"),
    ("GET", "/api/stats"),
    ("GET", "/api/status"),
    ("GET", "/api/tags"),
    ("GET", "/api/kinds"),
    ("GET", "/api/searches"),
    ("POST", "/api/searches"),
    ("DELETE", "/api/searches/{search_id}"),
    ("PATCH", "/api/admin/users/{user_id}"),
    ("PATCH", "/api/photos/{uid}"),
    ("POST", "/api/admin/backup"),
    ("POST", "/api/admin/backups/prune"),
    ("POST", "/api/admin/bridge/cache/clear"),
    ("POST", "/api/admin/checks"),
    ("POST", "/api/admin/db/compact"),
    ("POST", "/api/admin/people/gc-empty"),
    ("POST", "/api/admin/people/prune-small"),
    ("POST", "/api/admin/sync/trigger"),
    ("POST", "/api/admin/users"),
    ("POST", "/api/admin/users/{user_id}/2fa/disable"),
    ("POST", "/api/admin/users/{user_id}/logout"),
    ("POST", "/api/auth/2fa/confirm"),
    ("POST", "/api/auth/2fa/disable"),
    ("POST", "/api/auth/2fa/setup"),
    ("POST", "/api/auth/2fa/verify"),
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/logout"),
    ("POST", "/api/auth/password"),
    ("POST", "/api/auth/refresh"),
    ("POST", "/api/faces/{face_id}/person"),
    ("POST", "/api/faces/{face_id}/unassign"),
    ("POST", "/api/people/{person_id}/cover"),
    ("POST", "/api/people/{person_id}/name"),
    ("PUT", "/api/people/{person_id}/aliases"),
    ("POST", "/api/people/{source_id}/merge"),
    ("POST", "/api/people/{target_id}/merge_all"),
    ("POST", "/api/people/{target_id}/merge_all_similar"),
    ("POST", "/api/search/face"),
    ("POST", "/api/sign"),
    ("PUT", "/api/admin/schedule"),
    ("PUT", "/api/admin/sync"),
    ("PUT", "/api/photos/{uid}/tags"),
}


def test_route_table_snapshot():
    actual = {
        (method, path)
        for methods, path, _ in _iter_api_routes()
        for method in methods
    }
    missing = EXPECTED_ROUTES - actual
    extra = actual - EXPECTED_ROUTES
    assert not missing, f"routes dropped or renamed: {sorted(missing)}"
    assert not extra, f"new routes not yet reviewed into EXPECTED_ROUTES: {sorted(extra)}"


def test_every_route_handler_is_reexported():
    """Every function backing an app route must be reachable as api.<name>
    — tests (and some handlers) call through that namespace, and it's the
    contract the api.py docstring advertises for the whole split."""
    unreachable = []
    for _methods, path, endpoint in _iter_api_routes():
        if endpoint is None:
            continue
        name = endpoint.__name__
        if getattr(api, name, None) is not endpoint:
            unreachable.append((path, name))
    assert not unreachable, f"route handlers not re-exported from api.py: {unreachable}"



def test_metadata_panel_escapes_values():
    """The photo metadata table must escape every value that is not an
    explicitly pre-built HTML pill (audit 2026-09: `m.name` is the Proton
    filename, controllable by whoever shared the photo)."""
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / "app" / "src" / "static" / "app.js").read_text()
    assert '<td class="v">${v}</td>' not in src
    assert '<td class="v">${html ? v : escv(v)}</td>' in src



def _spa_sources():
    from pathlib import Path

    static = Path(__file__).resolve().parent.parent / "app" / "src" / "static"
    # The markup and the application script are grepped together: most
    # assertions are about behaviour, wherever it lives.
    spa = (static / "index.html").read_text() + "\n" + (static / "app.js").read_text()
    return spa, (static / "sw.js").read_text()


def test_spa_refresh_shares_parsed_body_not_response():
    """Concurrent 401s must share one parsed refresh result (audit B-10)."""
    html, _ = _spa_sources()
    expected = "}).then(async (r) => {\n      if (!r.ok) throw new Error(\"refresh failed\");\n      return r.json();"
    assert expected in html
    assert "const r = await _refreshInflight;" not in html


def test_spa_face_search_is_authenticated():
    html, _ = _spa_sources()
    assert 'fetch("/api/search/face"' not in html
    assert 'api("/api/search/face", { method: "POST", body: fd })' in html


def test_spa_grid_listeners_are_delegated():
    html, _ = _spa_sources()
    assert "_bindGridDelegation(el)" in html
    assert 'el.querySelectorAll(".starbtn").forEach' not in html


def test_service_worker_never_caches_failed_shell():
    _, sw = _spa_sources()
    # Only a real 200 for the app's own entry point may become the shell.
    assert 'if (resp.ok && resp.type === "basic" && url.pathname === "/")' in sw
    assert 'const VERSION = "pf-shell-v14"' in sw


def test_service_worker_thumb_cache_is_bounded_and_signed_only():
    html, sw = _spa_sources()
    # Only unexpired signed thumbnail requests are answered from the cache.
    assert "if (THUMB_PATH.test(url.pathname) && _signedAndUnexpired(url))" in sw
    assert "/thumb$/" in sw and "/full" not in sw.split("THUMB_PATH =")[1].split("\n")[0]
    assert "const THUMB_CACHE_MAX = 4000;" in sw
    assert 'resp.ok && resp.status === 200 && resp.type === "basic"' in sw
    # The activate step keeps it; logout wipes every cache, this one included.
    assert "k !== VERSION && k !== THUMB_CACHE" in sw
    assert "caches.keys().then((ks) => Promise.all(ks.map((k) => caches.delete(k))))" in html


def test_spa_face_layer_is_off_by_default_and_persisted():
    """Face boxes are opt-in (issue #197): never drawn unless the user toggled
    them on, and the choice is remembered per device."""
    html, _ = _spa_sources()
    assert 'let _faceLayerOn = false;' in html
    assert 'localStorage.getItem(FACE_LAYER_KEY) === "1"' in html
    assert 'if (_faceLayerOn) loadFaceBoxes(uid);' in html
    assert 'img.onload = () => loadFaceBoxes(uid);' not in html


def test_spa_viewer_has_slideshow_and_swipe():
    html, _ = _spa_sources()
    needles = ('id="dplay"', 'id="btn-play"', 'id="show"', "function startSlideshow(", '_wireDetailSwipe($("#dslide"))')
    for needle in needles:
        assert needle in html, needle


def test_spa_mobile_detail_image_is_contained_not_cropped():
    """`object-fit: cover` crops the photo and misaligns the percentage-based face boxes."""
    static = __import__("pathlib").Path(__file__).resolve().parent.parent / "app" / "src" / "static"
    css = (static / "css" / "design-system.css").read_text()
    assert "#detailimgwrap img { width: 100%; max-height: 52vh; object-fit: cover; }" not in css


def test_phone_shell_keeps_every_view_reachable():
    """Every view hidden from the phone tab bar must be offered by the More
    sheet (audit 2026-11: Duplicates, Unassigned, the account menu and
    search-by-example were simply display:none on phones)."""
    html, sw = _spa_sources()
    static = __import__("pathlib").Path(__file__).resolve().parent.parent / "app" / "src" / "static"
    css = (static / "css" / "design-system.css").read_text()
    for view in ("favorites", "archive", "tags", "duplicates", "unassigned"):
        assert f'#rail nav a[data-view="{view}"]' in css
        assert f'data-go="{view}"' in html
    for act in ("face", "theme", "status", "admin", "account"):
        assert f'data-act="{act}"' in html
    assert "safe-area-inset-top" in css.split("@media (max-width: 940px)")[1]
    assert '"./qrcode.js"' in sw


def test_service_worker_is_network_first_for_static_assets():
    """A cached stylesheet must never be served ahead of the network: after a
    deploy it paired the new page with the previous CSS (audit 2026-11)."""
    _, sw = _spa_sources()
    assert "return cached || freshen" not in sw
    assert ".catch(() => caches.match(request))" in sw


def test_grid_month_headings_are_escaped_and_skip_ranked_results():
    """Month headings only make sense for time-ordered lists: ranked search
    results carry a score and get none, unless the search is sorted by date."""
    html, _ = _spa_sources()
    assert 'if ((p.score == null || _searchByDate()) && p.capture_time)' in html
    assert 'const label = esc(_MONTH_FMT.format(d));' in html
    assert 'aria-haspopup="dialog" title="Jump to another month">${label}<svg' in html
    assert 'data-ym="${ym}">${label}</h3>' in html


def test_french_ui_layer_is_loaded_cached_and_switchable():
    """The translation layer loads before the SPA script, is part of the
    offline shell, and the account menu offers the language switch."""
    html, sw = _spa_sources()
    static = __import__("pathlib").Path(__file__).resolve().parent.parent / "app" / "src" / "static"
    i18n = (static / "i18n.js").read_text()
    assert html.index('<script src="i18n.js"></script>') < html.index('<script src="app.js"></script>')
    assert '"./i18n.js"' in sw
    assert 'id="um-lang"' in html and "pfI18n.setLang" in html
    assert 'localStorage.getItem("pf.lang")' in i18n
    assert "MutationObserver" in i18n and '"data-noi18n"' in i18n


def test_spa_has_no_inline_scripts_or_handlers():
    """script-src is 'self' only (no 'unsafe-inline'): an inline <script> block
    or an on*= attribute would be blocked by the browser and break the UI."""
    import re
    from pathlib import Path

    static = Path(__file__).resolve().parent.parent / "app" / "src" / "static"
    html = (static / "index.html").read_text()
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html) == []
    for name in ("index.html", "app.js", "i18n.js"):
        src = (static / name).read_text()
        assert re.findall(r"<[a-zA-Z][^>]*\son[a-z]+\s*=", src) == [], name
        assert "javascript:" not in src, name
    for asset in ("./app.js", "./theme-init.js", "./i18n.js"):
        assert f'"{asset}"' in (static / "sw.js").read_text()
