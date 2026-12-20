#!/usr/bin/env python3
"""Compare CLIP and SigLIP 2 text search on your own library, without switching.

Runs inside the app image (which bakes both models) against a read-only copy
of the data volume. It embeds a random sample of thumbnails with SigLIP 2,
ranks the same sample with the CLIP vectors already in the database, and
writes, for each query, the top results of both models side by side
(index.html + JPEG contact sheets) plus timings and memory in report.json.

    docker run --rm --cpus 2 -e SEARCH_MODEL=siglip2 -e DATA_DIR=/tmp/pf -e MODELS_DIR=/models \\
      -v /path/to/data:/library:ro -v /tmp/pf-compare:/out \\
      -v "$PWD/scripts/compare_search_models.py:/compare.py:ro" \\
      ghcr.io/mmornati/proton-faces-app:<tag> python /compare.py --library /library --out /out

Nothing is written to the library: the database is opened read-only.
"""
from __future__ import annotations

import argparse
import html
import json
import random
import resource
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app" / "src"))
sys.path.insert(0, "/app/src")

DEFAULT_QUERIES = [
    "maison", "chien", "plage", "gâteau d'anniversaire", "neige", "voiture",
    "enfants qui jouent", "coucher de soleil", "montagne", "sapin de noël",
]


def rss_mb() -> int:
    return int(Path("/proc/self/status").read_text().split("VmRSS:")[1].split()[0]) // 1024


def contact_sheet(paths: list[Path], dest: Path, cell: int = 180, cols: int = 6) -> None:
    from PIL import Image, ImageOps

    rows = max(1, (len(paths) + cols - 1) // cols)
    sheet = Image.new("RGB", (cols * cell, rows * cell), (20, 20, 20))
    for i, p in enumerate(paths):
        try:
            with Image.open(p) as im:
                tile = ImageOps.fit(im.convert("RGB"), (cell - 4, cell - 4))
            sheet.paste(tile, ((i % cols) * cell + 2, (i // cols) * cell + 2))
        except OSError:
            pass
    sheet.save(dest, quality=85)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--library", type=Path, required=True, help="data volume (index.sqlite3 + thumbs/)")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--sample", type=int, default=3000)
    ap.add_argument("--top", type=int, default=12)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--query", action="append", help="query to compare (repeatable)")
    args = ap.parse_args()

    import clip

    args.out.mkdir(parents=True, exist_ok=True)
    report: dict = {"rss_start_mb": rss_mb()}
    db = sqlite3.connect(f"file:{args.library / 'index.sqlite3'}?mode=ro&immutable=1", uri=True)
    rows = db.execute(
        "SELECT p.uid, p.thumb_path, p.place, c.embedding FROM photos p JOIN clips c ON c.photo_uid = p.uid "
        "WHERE p.status='done' AND p.hidden=0 AND p.archived=0 AND p.thumb_path IS NOT NULL AND p.thumb_path != ''"
    ).fetchall()
    random.Random(args.seed).shuffle(rows)
    rows = rows[: args.sample]
    report["library_photos_with_clip"] = db.execute("SELECT COUNT(*) FROM clips").fetchone()[0]
    report["sample"] = len(rows)

    from PIL import Image

    uids, paths, clip_vecs, sig_vecs = [], [], [], []
    t0 = time.perf_counter()
    for uid, thumb, _place, emb in rows:
        path = args.library / "thumbs" / thumb
        try:
            with Image.open(path) as im:
                vec = clip.embed_pil(im.convert("RGB"), "siglip2")
        except OSError:
            continue
        uids.append(uid)
        paths.append(path)
        clip_vecs.append(np.frombuffer(emb, dtype=np.float32))
        sig_vecs.append(vec)
        if len(uids) % 250 == 0:
            print(f"embedded {len(uids)}/{len(rows)}", flush=True)
    secs = time.perf_counter() - t0
    report["siglip2_sec_per_photo"] = round(secs / max(1, len(uids)), 3)
    report["estimated_full_reembed_hours"] = round(
        report["library_photos_with_clip"] * report["siglip2_sec_per_photo"] / 3600, 1)
    report["rss_after_vision_mb"] = rss_mb()
    C, S = np.stack(clip_vecs), np.stack(sig_vecs)

    queries = args.query or DEFAULT_QUERIES
    clip.embed_text("warm-up", "clip")
    before = rss_mb()
    clip.embed_text("warm-up", "siglip2")
    report["siglip2_text_encoder_rss_mb"] = rss_mb() - before
    t0 = time.perf_counter()
    for q in queries:
        clip.embed_text(q, "siglip2")
    report["siglip2_query_sec"] = round((time.perf_counter() - t0) / len(queries), 3)

    page = ["<!doctype html><meta charset=utf-8><title>CLIP vs SigLIP 2</title>",
            "<style>body{font:14px system-ui;background:#111;color:#eee;margin:20px}"
            "img{max-width:100%}.row{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:28px}</style>",
            f"<h1>CLIP vs SigLIP 2 — {len(uids)} random photos of your library</h1>"]
    for i, q in enumerate(queries):
        tops = {}
        for name, mat in (("clip", C), ("siglip2", S)):
            order = np.argsort(-(mat @ clip.embed_text(q, name)))[: args.top]
            sheet = args.out / f"q{i:02d}_{name}.jpg"
            contact_sheet([paths[j] for j in order], sheet)
            tops[name] = sheet.name
        page.append(f"<h2>{html.escape(q)}</h2><div class=row>"
                    f"<div><b>Actuel (CLIP)</b><br><img src='{tops['clip']}'></div>"
                    f"<div><b>SigLIP 2</b><br><img src='{tops['siglip2']}'></div></div>")
    (args.out / "index.html").write_text("\n".join(page), encoding="utf-8")
    report["peak_rss_mb"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    (args.out / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
