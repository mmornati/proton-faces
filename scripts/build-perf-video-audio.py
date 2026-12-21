#!/usr/bin/env python3
"""Build the French and English voice-over of website/video/performance.html.

Every scene line is spoken with Kokoro (kokoro-onnx, Apache 2.0 weights), the
lines are laid end to end with a short pause, and the scene lengths are written
to website/video/perf/timings.js so the canvas follows the voice.

    pip install kokoro-onnx soundfile
    curl -LO https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx
    curl -LO https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin
    python scripts/build-perf-video-audio.py --models .

Needs ffmpeg on PATH for the MP3 encode.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import soundfile as sf
from kokoro_onnx import Kokoro

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "website" / "video" / "perf"

# Scene id, shortest length on screen (s), French line, English line.
# Figures were measured on 21 Dec 2026 from the same Mac and Chrome, against
# a library of 80,290 photos (Proton Faces on an Intel N100 at home).
SCENES = [
    ("intro", 7.0,
     "Quatre-vingt mille photos. Vingt-sept ans de souvenirs, chiffrés de bout en bout sur Proton Drive. "
     "Mais au quotidien, à quelle vitesse peut-on vraiment s'en servir ?",
     "Eighty thousand photos. Twenty-seven years of memories, end-to-end encrypted on Proton Drive. "
     "But day to day, how fast can you actually use them?"),
    ("privacy", 6.0,
     "Pour cette démo, chaque photo et chaque nom est flouté. Les chiffres, eux, sont mesurés pour de vrai, "
     "dans le même navigateur.",
     "For this demo, every photo and every name is blurred. The numbers are real, measured in the same browser."),
    ("open", 9.0,
     "Ouvrir la bibliothèque. Sur Proton Drive, les premières vignettes arrivent après trois secondes et demie. "
     "Proton Faces remplit l'écran en une seconde et demie.",
     "Opening the library. On Proton Drive, the first thumbnails show up after three and a half seconds. "
     "Proton Faces fills the screen in a second and a half."),
    ("jump", 10.0,
     "Remonter loin dans le temps. Proton Drive doit télécharger et déchiffrer chaque vignette : "
     "quatre à sept secondes de cases grises. Avec Proton Faces, un clic sur l'année, "
     "et tout est là en moins d'une demi-seconde.",
     "Going far back in time. Proton Drive has to download and decrypt every thumbnail: "
     "four to seven seconds of grey boxes. With Proton Faces, one click on the year, "
     "and it is all there in under half a second."),
    ("search", 10.0,
     "Chercher « plage ». Proton Drive ne cherche que dans les noms de fichiers, et seulement après une indexation "
     "locale. Proton Faces comprend ce que montre la photo : toutes les plages de vingt ans de vacances, "
     "en moins d'un dixième de seconde.",
     "Searching for “beach”. Proton Drive only searches file names, and only after indexing everything locally. "
     "Proton Faces understands what is in the picture: every beach from twenty years of holidays, "
     "in under a tenth of a second."),
    ("faces", 10.0,
     "Et surtout, les visages. Cent quarante-quatre mille visages détectés, regroupés en onze mille personnes. "
     "Les treize mille photos d'une même personne s'ouvrent en quatre dixièmes de seconde.",
     "And above all, faces. A hundred and forty-four thousand faces found, grouped into eleven thousand people. "
     "All thirteen thousand photos of one person open in four tenths of a second."),
    ("albums", 6.5,
     "Les quatre cent cinquante-trois albums Proton sont là aussi, "
     "avec les lieux, les doublons et les souvenirs du jour.",
     "All four hundred and fifty-three Proton albums are there too, with places, duplicates and on-this-day memories."),
    ("score", 8.0,
     "En résumé : deux à quinze fois plus rapide, et des fonctions que Proton Drive n'a pas encore.",
     "In short: two to fifteen times faster, plus features Proton Drive does not have yet."),
    ("outro", 8.0,
     "Proton garde vos photos chiffrées. Proton Faces, hébergé chez vous, vous aide à les retrouver.",
     "Proton keeps your photos encrypted. Proton Faces, hosted at home, helps you find them again."),
]

VOICES = {"fr": ("ff_siwis", "fr-fr", 1.0), "en": ("af_heart", "en-us", 1.0)}
LEAD = 0.45   # silence before each line, inside its scene
TAIL = 0.75   # silence after each line before the next scene


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", type=Path, default=Path("."), help="folder with kokoro-v1.0.onnx and voices-v1.0.bin")
    args = ap.parse_args()
    k = Kokoro(str(args.models / "kokoro-v1.0.onnx"), str(args.models / "voices-v1.0.bin"))
    OUT.mkdir(parents=True, exist_ok=True)
    timings: dict = {}
    for li, lang in enumerate(("fr", "en")):
        voice, code, speed = VOICES[lang]
        sr = 24000
        track: list[np.ndarray] = []
        scenes = []
        for sid, min_d, *lines in SCENES:
            line = lines[li]
            samples, sr = k.create(line, voice=voice, speed=speed, lang=code)
            spoken = len(samples) / sr
            d = round(max(min_d, LEAD + spoken + TAIL), 2)
            pad_before = np.zeros(int(LEAD * sr), dtype=np.float32)
            pad_after = np.zeros(int(round(d * sr)) - len(pad_before) - len(samples), dtype=np.float32)
            track += [pad_before, samples.astype(np.float32), pad_after]
            scenes.append({"id": sid, "d": d, "say": [LEAD, round(LEAD + spoken, 2)], "text": line})
        audio = np.concatenate(track)
        peak = float(np.max(np.abs(audio))) or 1.0
        audio = audio * (0.89 / peak)
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "vo.wav"
            sf.write(wav, audio, sr)
            subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(wav), "-ac", "1", "-b:a", "96k",
                            str(OUT / f"vo-{lang}.mp3")], check=True)
        timings[lang] = scenes
        print(lang, round(len(audio) / sr, 1), "s")
    (OUT / "timings.js").write_text(
        "/* Generated by scripts/build-perf-video-audio.py: scene lengths follow the voice-over. */\n"
        "window.PERF_TIMINGS = " + json.dumps(timings, ensure_ascii=False, indent=1) + ";\n", encoding="utf-8")


if __name__ == "__main__":
    main()
