#!/usr/bin/env python3
"""End-to-end smoke test: a real app server and a real browser.

Seeds a throw-away data dir (photos with thumbnails, a person with faces, an
archived photo, an admin), starts `app/src/main.py` without the ML models or a
bridge, and drives the SPA with Playwright (Chromium) on desktop and phone,
in English and in French. It fails on any uncaught page error, any 500, or a
view that does not render what it should. It catches what the unit tests
cannot: a broken script tag, a JS exception at startup, a route the SPA calls
that the API no longer serves.

    pip install -r requirements-dev.txt playwright && playwright install chromium
    python scripts/e2e_smoke.py
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "app" / "src"
ADMIN, PASSWORD = "admin", "smoke-pass-123"
PHOTOS = 40


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def seed(data_dir: Path) -> None:
    """Populate the data dir in a child process (config reads env at import)."""
    code = f"""
import sys
sys.path.insert(0, {str(SRC)!r})
import numpy as np
from PIL import Image
import auth, config, store
store.init_db()
store.upsert_photos([
    {{"uid": f"s{{i:02d}}", "name": f"s{{i}}.jpg", "media_type": "image/jpeg",
      "capture_time": 1_700_000_000 - i * 86_400 * 9, "sha1": f"h{{i}}", "albums": [], "size": 1,
      "duration_sec": None}} for i in range({PHOTOS})
])
config.settings.thumb_dir.mkdir(parents=True, exist_ok=True)
for i in range({PHOTOS}):
    store.set_photo_done(f"s{{i:02d}}", f"s{{i:02d}}.webp", (48.85, 2.35), "Paris, FR")
    Image.new("RGB", (96, 96), (i * 6 % 255, 90, 160)).save(config.settings.thumb_dir / f"s{{i:02d}}.webp", "WEBP")
store.set_archived("s01", True)
rng = np.random.default_rng(1)
pid = store.create_person("Anna", "s00")
for i in range(0, 6):
    v = rng.standard_normal(512).astype("float32")
    store.insert_face(f"s{{i:02d}}", pid, 0.9, [10, 10, 60, 60], (v / np.linalg.norm(v)).tobytes())
store.create_user(username={ADMIN!r}, password_hash=auth.hash_password({PASSWORD!r}), role="admin",
                  display_name="Admin")
"""
    subprocess.run([sys.executable, "-c", code], check=True, env={**os.environ, "DATA_DIR": str(data_dir)})


def start_server(data_dir: Path, port: int) -> subprocess.Popen:
    env = {
        **os.environ,
        "DATA_DIR": str(data_dir),
        "PORT": str(port),
        "SIGNING_SECRET": "e2e-smoke-not-a-secret",
        "BRIDGE_URL": "http://127.0.0.1:9",  # nothing listens: the UI must cope
        "WARM_MODELS": "0",
        "UVICORN_WORKERS": "1",
    }
    log = open(data_dir / "server.log", "w")  # noqa: SIM115 — closed with the process
    proc = subprocess.Popen([sys.executable, str(SRC / "main.py")], cwd=ROOT, env=env,
                            stdout=log, stderr=subprocess.STDOUT)
    deadline = time.time() + 60
    while time.time() < deadline:
        if proc.poll() is not None:
            raise SystemExit(f"server exited early:\n{(data_dir / 'server.log').read_text()}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
                if r.status == 200:
                    return proc
        except OSError:
            time.sleep(0.5)
    proc.kill()
    raise SystemExit("server did not become healthy in 60 s")


def run_browser(base: str) -> list[str]:
    from playwright.sync_api import expect, sync_playwright

    failures: list[str] = []

    def check(cond: bool, what: str) -> None:
        if not cond:
            failures.append(what)

    with sync_playwright() as pw:
        # PF_E2E_CHROMIUM points at an existing Chromium when the matching one is not installed.
        browser = pw.chromium.launch(executable_path=os.environ.get("PF_E2E_CHROMIUM") or None)
        scenarios = [
            ("desktop-en", {"viewport": {"width": 1280, "height": 900}, "locale": "en-US"}),
            ("phone-fr", {**pw.devices["iPhone 13"], "locale": "fr-FR"}),
        ]
        for name, ctx_opts in scenarios:
            ctx = browser.new_context(**ctx_opts)
            page = ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e, errors=errors: errors.append(f"pageerror: {e}"))
            # 502-504 are the expected answers of the indexer/bridge proxies here (neither runs).
            page.on("response", lambda r, errors=errors: r.status >= 500 and r.status not in (502, 503, 504)
                    and errors.append(f"{r.status} {r.url}"))
            fr = name.endswith("-fr")

            page.goto(base)
            page.fill("#login-username", ADMIN)
            page.fill("#login-password", PASSWORD)
            page.keyboard.press("Enter")
            cards = page.locator("#view .card img[data-uid]")
            expect(cards.first).to_be_visible(timeout=15_000)
            uids = cards.evaluate_all("els => els.map(e => e.dataset.uid)")
            check(len(uids) == PHOTOS - 1, f"{name}: grid shows {len(uids)} photos, expected {PHOTOS - 1}")
            check("s01" not in uids, f"{name}: archived photo is in the grid")

            people_nav = page.locator('nav a[data-view="people"]')
            check((people_nav.inner_text().strip() == ("Personnes" if fr else "People")),
                  f"{name}: People nav label is {people_nav.inner_text().strip()!r}")

            cards.first.click()
            expect(page.locator("#dclose")).to_be_visible(timeout=5_000)
            page.click("#dclose")
            expect(page.locator("#detail")).not_to_have_class("open", timeout=5_000)

            people_nav.click()
            expect(page.locator(".person").first).to_be_visible(timeout=10_000)
            check("Anna" in page.locator("#view").inner_text(), f"{name}: Anna missing from People")

            page.locator('nav a[data-view="photos"]').click()
            expect(cards.first).to_be_visible(timeout=10_000)
            page.click("#btn-filter")
            expect(page.locator("#filterpanel")).to_be_visible(timeout=5_000)
            page.click("#btn-filter")

            if name.startswith("desktop"):
                page.click("#btn-admin")
                expect(page.locator("#adminmodalbody")).to_be_visible(timeout=10_000)
                page.keyboard.press("Escape")

            page.wait_for_timeout(500)
            failures.extend(f"{name}: {e}" for e in errors)
            ctx.close()
        browser.close()
    return failures


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="pf-e2e-") as tmp:
        data_dir = Path(tmp)
        seed(data_dir)
        port = _free_port()
        proc = start_server(data_dir, port)
        try:
            failures = run_browser(f"http://127.0.0.1:{port}/")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        if failures:
            print("E2E smoke FAILED:")
            for f in failures:
                print("  -", f)
            print("--- server log (tail) ---")
            print("\n".join((data_dir / "server.log").read_text().splitlines()[-40:]))
            return 1
    print("E2E smoke passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
