"""Text in photos: decoding and the two-pass logic. The models and OpenCV are not needed here."""
import numpy as np
import pytest
from PIL import Image

import ocr


def test_decode_merges_repeats_and_drops_blanks():
    characters = ["", "a", "b", " "]
    best = [1, 1, 0, 1, 3, 2, 0]
    probs = np.full((len(best), 4), 0.05)
    probs[np.arange(len(best)), best] = 0.8
    text, confidence = ocr._decode(probs, characters)
    assert text == "aa b"
    assert confidence == pytest.approx(0.8)


def test_decode_of_a_blank_line():
    probs = np.zeros((5, 3))
    probs[:, 0] = 1
    assert ocr._decode(probs, ["", "a", " "]) == ("", 0.0)


def _fake(monkeypatch, boxes, reads):
    ratios = []

    def detect(img, ratio):
        ratios.append(ratio)
        return boxes

    answers = iter(reads)
    monkeypatch.setattr(ocr, "_detect", detect)
    monkeypatch.setattr(ocr, "_cut", lambda img, box: img)
    monkeypatch.setattr(ocr, "_recognize", lambda line: next(answers))
    return ratios


def test_a_photo_without_text_stops_after_the_first_pass(monkeypatch):
    ratios = _fake(monkeypatch, [], [])
    assert ocr.read_text(Image.new("RGB", (512, 384))) == ""
    assert ratios == [1.0]


def test_text_is_read_on_an_enlarged_photo_and_unsure_lines_dropped(monkeypatch):
    ratios = _fake(monkeypatch, ["box", "box"], [("Café de l'Été", 0.9), ("lIl1", 0.3)])
    assert ocr.read_words(Image.new("RGB", (512, 320))) == "cafe de l ete"
    assert ratios == [1.0, pytest.approx(1000 / 512)]


def test_a_panorama_is_not_enlarged_past_the_cap(monkeypatch):
    ratios = _fake(monkeypatch, ["box"], [("x", 0.9)])
    ocr.read_text(Image.new("RGB", (512, 100)))
    assert 512 * ratios[1] <= ocr._LONG_SIDE


def test_available_needs_both_files(app_settings, monkeypatch, tmp_path):
    monkeypatch.setattr(app_settings, "models_dir", tmp_path)
    (tmp_path / "ocr").mkdir()
    (tmp_path / "ocr" / "det.onnx").touch()
    assert not ocr.available()
    (tmp_path / "ocr" / "rec.onnx").touch()
    assert ocr.available()
