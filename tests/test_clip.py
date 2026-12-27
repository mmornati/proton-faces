import sys
import types

import numpy as np
import pytest
from PIL import Image

import clip


def _rgb_image(size=(64, 64)):
    return Image.fromarray(
        np.full((size[1], size[0], 3), 128, dtype=np.uint8), mode="RGB"
    )


class TestPreprocess:
    def test_shape_and_dtype(self):
        out = clip._preprocess(_rgb_image())
        assert out.shape == (1, 3, 224, 224)
        assert out.dtype == np.float32

    def test_normalization(self):
        out = clip._preprocess(_rgb_image())
        # (128/255 - mean)/std applied per-channel
        expected = (128 / 255.0 - clip._MEAN) / clip._STD
        assert np.allclose(out[0, 0, 0, 0], expected[0], atol=1e-3)
        assert np.allclose(out[0, 1, 0, 0], expected[1], atol=1e-3)
        assert np.allclose(out[0, 2, 0, 0], expected[2], atol=1e-3)

    def test_resizes_larger_images(self):
        out = clip._preprocess(_rgb_image((400, 300)))
        assert out.shape == (1, 3, 224, 224)

    def test_handles_rgba_and_palette(self):
        rgba = Image.fromarray(np.full((10, 10, 4), 128, dtype=np.uint8), mode="RGBA")
        assert clip._preprocess(rgba).shape == (1, 3, 224, 224)
        pal = Image.new("P", (10, 10))
        assert clip._preprocess(pal).shape == (1, 3, 224, 224)


class TestL2Norm:
    def test_normalizes(self):
        v = np.array([3.0, 4.0], dtype=np.float32)
        out = clip._l2norm(v)
        assert np.isclose(np.linalg.norm(out), 1.0)
        assert np.allclose(out, [0.6, 0.8])

    def test_zero_vector(self):
        out = clip._l2norm(np.zeros(4, dtype=np.float32))
        assert not np.any(np.isnan(out))
        assert np.linalg.norm(out) == 0.0


class TestSessionOptions:
    def test_defaults_to_one_thread(self, monkeypatch):
        monkeypatch.delenv("ORT_INTRA_OP_THREADS", raising=False)
        so = clip._session_options(_FakeOrt())
        assert so.intra_op_num_threads == 1

    def test_reads_env_override(self, monkeypatch):
        monkeypatch.setenv("ORT_INTRA_OP_THREADS", "4")
        so = clip._session_options(_FakeOrt())
        assert so.intra_op_num_threads == 4

    def test_explicit_threads_wins(self, monkeypatch):
        monkeypatch.setenv("ORT_INTRA_OP_THREADS", "4")
        so = clip._session_options(_FakeOrt(), threads=2)
        assert so.intra_op_num_threads == 2

    def test_invalid_env_falls_back_to_one(self, monkeypatch):
        monkeypatch.setenv("ORT_INTRA_OP_THREADS", "lots")
        so = clip._session_options(_FakeOrt())
        assert so.intra_op_num_threads == 1

    def test_zero_or_negative_clamps_to_one(self, monkeypatch):
        monkeypatch.setenv("ORT_INTRA_OP_THREADS", "0")
        so = clip._session_options(_FakeOrt())
        assert so.intra_op_num_threads == 1


class _FakeOrt:
    class SessionOptions:
        def __init__(self):
            self.intra_op_num_threads = 0


class _FakeSession:
    def __init__(self, output):
        self._output = output
        self.run_calls = []

    def run(self, feeds, inputs):
        self.run_calls.append(inputs)
        return [self._output]


class _FakeTokenizer:
    class _Encoded:
        def __init__(self):
            self.ids = [49406, 1, 2, 3, 49407]

    def encode(self, text):
        return self._Encoded()


class TestWarmUp:
    def test_runs_dummy_vision_and_text(self, monkeypatch):
        vec = np.ones((1, 512), dtype=np.float32)
        vis = _FakeSession(vec)
        txt = _FakeSession(vec)
        monkeypatch.setattr(clip, "_load_vision", lambda: vis)
        monkeypatch.setattr(clip, "_load_text", lambda: (txt, _FakeTokenizer()))
        clip.warm_up()
        assert "pixel_values" in vis.run_calls[0]
        assert vis.run_calls[0]["pixel_values"].shape == (1, 3, 224, 224)
        assert "input_ids" in txt.run_calls[0]
        assert txt.run_calls[0]["input_ids"].shape == (1, len(_FakeTokenizer()._Encoded().ids))

    def test_load_failure_propagates(self, monkeypatch):
        def _boom():
            raise RuntimeError("no model")

        monkeypatch.setattr(clip, "_load_vision", _boom)
        with pytest.raises(RuntimeError):
            clip.warm_up()

    def test_text_warm_up_never_loads_the_vision_encoder(self, monkeypatch):
        def _boom():
            raise AssertionError("vision encoder loaded by the text warm-up")

        txt = _FakeSession(np.ones((1, 512), dtype=np.float32))
        monkeypatch.setattr(clip, "_load_vision", _boom)
        monkeypatch.setattr(clip, "_load_text", lambda: (txt, _FakeTokenizer()))
        clip.warm_up_text()
        assert "input_ids" in txt.run_calls[0]


class TestSplitLoading:
    """Each process loads only the encoder it uses."""

    def test_embed_text_does_not_load_vision(self, monkeypatch):
        def _boom():
            raise AssertionError("vision encoder loaded for a text query")

        txt = _FakeSession(np.ones((1, 512), dtype=np.float32))
        monkeypatch.setattr(clip, "_load_vision", _boom)
        monkeypatch.setattr(clip, "_load_text", lambda: (txt, _FakeTokenizer()))
        assert clip.embed_text("a beach").shape == (512,)

    def test_embed_image_does_not_load_text(self, monkeypatch):
        def _boom():
            raise AssertionError("text encoder loaded for an image")

        vis = _FakeSession(np.ones((1, 512), dtype=np.float32))
        monkeypatch.setattr(clip, "_load_vision", lambda: vis)
        monkeypatch.setattr(clip, "_load_text", _boom)
        assert clip.embed_pil(_rgb_image()).shape == (512,)


class TestEmbed:
    @pytest.fixture
    def fake_sessions(self, monkeypatch):
        vec = np.ones((1, 512), dtype=np.float32) * 3.0
        vis = _FakeSession(vec)
        txt = _FakeSession(vec)
        monkeypatch.setattr(clip, "_load_vision", lambda: vis)
        monkeypatch.setattr(clip, "_load_text", lambda: (txt, _FakeTokenizer()))
        return vis, txt

    def test_embed_image_returns_normalized(self, fake_sessions, tmp_path):
        p = tmp_path / "a.jpg"
        _rgb_image().save(p, format="JPEG")
        out = clip.embed_image(str(p))
        assert out is not None
        assert out.shape == (512,)
        assert out.dtype == np.float32
        assert np.isclose(np.linalg.norm(out), 1.0)

    def test_embed_pil_feeds_pixel_values(self, fake_sessions):
        vis, _ = fake_sessions
        out = clip.embed_pil(_rgb_image())
        assert out is not None
        assert np.isclose(np.linalg.norm(out), 1.0)
        assert "pixel_values" in vis.run_calls[0]
        assert vis.run_calls[0]["pixel_values"].shape == (1, 3, 224, 224)

    def test_embed_text_feeds_input_ids(self, fake_sessions):
        _, txt = fake_sessions
        out = clip.embed_text("a beach")
        assert out is not None
        assert np.isclose(np.linalg.norm(out), 1.0)
        assert "input_ids" in txt.run_calls[0]

    def test_missing_file_returns_none(self, fake_sessions, tmp_path):
        assert clip.embed_image(str(tmp_path / "nope.jpg")) is None


class _MeanSession:
    """Fake vision session: output depends on pixel contents per row.

    Each row's embedding is the flattened-mean of its normalized pixels
    tiled to 512-d, so two different images produce distinguishable vectors
    and batch output == stacked per-image output.
    """

    def __init__(self):
        self.run_calls = []

    def run(self, feeds, inputs):
        self.run_calls.append(inputs)
        pv = inputs["pixel_values"]
        means = pv.mean(axis=(1, 2, 3))  # (N,)
        return [np.tile(means[:, None], (1, 512))]


class TestEmbedBatch:
    @pytest.fixture
    def fake_sessions(self, monkeypatch):
        vis = _MeanSession()
        txt = _FakeSession(np.ones((1, 512), dtype=np.float32) * 3.0)
        monkeypatch.setattr(clip, "_load_vision", lambda: vis)
        monkeypatch.setattr(clip, "_load_text", lambda: (txt, _FakeTokenizer()))
        return vis, txt

    def test_empty_returns_none(self, fake_sessions):
        assert clip.embed_batch([]) is None

    def test_stacked_tensor_single_session_run(self, fake_sessions):
        vis, _ = fake_sessions
        out = clip.embed_batch([_rgb_image(), _rgb_image(), _rgb_image()])
        assert out is not None
        assert out.shape == (3, 512)
        assert out.dtype == np.float32
        assert len(vis.run_calls) == 1
        feats = vis.run_calls[0]["pixel_values"]
        assert feats.shape == (3, 3, 224, 224)

    def test_rows_normalized(self, fake_sessions):
        out = clip.embed_batch([_rgb_image(), _rgb_image(size=(100, 80))])
        assert np.allclose(np.linalg.norm(out, axis=-1), 1.0)

    def test_matches_embed_pil_per_image(self, fake_sessions):
        a = _rgb_image((96, 64))
        b = _rgb_image((48, 128))
        batch = clip.embed_batch([a, b])
        assert batch is not None
        assert np.allclose(batch[0], clip.embed_pil(a), atol=1e-5)
        assert np.allclose(batch[1], clip.embed_pil(b), atol=1e-5)


class TestMultilingual:
    @staticmethod
    def _write_safetensors(path, arr):
        import json as _json

        data = arr.astype("<f4").tobytes()
        header = _json.dumps({"linear.weight": {"dtype": "F32", "shape": list(arr.shape),
                                                "data_offsets": [0, len(data)]}}).encode()
        path.write_bytes(len(header).to_bytes(8, "little") + header + data)

    def _install(self, tmp_path, monkeypatch):
        d = tmp_path / "mclip"
        d.mkdir()
        for f in ("model.onnx", "tokenizer.json"):
            (d / f).write_bytes(b"x")
        self._write_safetensors(d / "dense.safetensors", np.eye(4, dtype=np.float32)[:2])
        monkeypatch.setattr(clip, "_mclip_dir", lambda: d)
        return d

    def test_disabled_without_files(self, tmp_path, monkeypatch):
        monkeypatch.setattr(clip, "_mclip_dir", lambda: tmp_path / "missing")
        assert clip.multilingual_enabled() is False

    def test_enabled_with_files_and_env_off_switch(self, tmp_path, monkeypatch):
        self._install(tmp_path, monkeypatch)
        monkeypatch.delenv("SEARCH_MULTILINGUAL", raising=False)
        assert clip.multilingual_enabled() is True
        monkeypatch.setenv("SEARCH_MULTILINGUAL", "0")
        assert clip.multilingual_enabled() is False

    def test_reads_safetensors_matrix(self, tmp_path):
        m = np.arange(6, dtype=np.float32).reshape(2, 3)
        p = tmp_path / "w.safetensors"
        self._write_safetensors(p, m)
        assert np.array_equal(clip._read_safetensors_matrix(p), m)

    def test_safetensors_rejects_other_dtypes(self, tmp_path):
        import json as _json

        header = _json.dumps({"w": {"dtype": "F16", "shape": [1], "data_offsets": [0, 2]}}).encode()
        p = tmp_path / "w.safetensors"
        p.write_bytes(len(header).to_bytes(8, "little") + header + b"\0\0")
        with pytest.raises(ValueError):
            clip._read_safetensors_matrix(p)

    def test_embed_text_mean_pools_masked_tokens_then_projects(self, tmp_path, monkeypatch):
        self._install(tmp_path, monkeypatch)
        monkeypatch.delenv("SEARCH_MULTILINGUAL", raising=False)

        class _Enc:
            ids = [5, 6, 0]
            attention_mask = [1, 1, 0]

        class _Tok:
            def encode(self, text):
                return _Enc()

        class _Inp:
            def __init__(self, name):
                self.name = name

        class _Sess:
            def get_inputs(self):
                return [_Inp("input_ids"), _Inp("attention_mask")]

            def run(self, _out, feed):
                assert set(feed) == {"input_ids", "attention_mask"}
                # token vectors (4-d): the padded third token must be ignored
                return [np.array([[[1, 0, 0, 0], [3, 0, 2, 0], [100, 100, 100, 100]]], dtype=np.float32)]

        proj = np.array([[1, 0, 0, 0], [0, 0, 1, 0]], dtype=np.float32)  # keep dims 0 and 2
        monkeypatch.setattr(clip, "_load_mtext", lambda: (_Sess(), _Tok(), proj))
        v = clip.embed_text("un chien")
        # mean of first two tokens = [2, 0, 1, 0] -> projected [2, 1] -> normalized
        assert v.dtype == np.float32
        assert np.allclose(v, np.array([2, 1]) / np.sqrt(5))

    def test_embed_text_falls_back_to_english_encoder(self, tmp_path, monkeypatch):
        monkeypatch.setattr(clip, "_mclip_dir", lambda: tmp_path / "missing")

        class _Enc:
            ids = [1, 2]

        class _Tok:
            def encode(self, text):
                return _Enc()

        class _Sess:
            def run(self, _out, feed):
                return [np.array([[0.0, 2.0]], dtype=np.float32)]

        monkeypatch.setattr(clip, "_load_text", lambda: (_Sess(), _Tok()))
        assert np.allclose(clip.embed_text("a dog"), [0.0, 1.0])


class _SigFakeTokenizer:
    def __init__(self):
        self.seen = []

    def encode(self, text):
        self.seen.append(text)

        class _E:
            ids = [7, 8, 1] + [0] * 61
        return _E()


class _SigFakeSession:
    def __init__(self, dim=768):
        self.feeds = []
        self.dim = dim

    def run(self, _out, feed):
        self.feeds.append(feed)
        (arr,) = feed.values()
        return [np.full((arr.shape[0], self.dim), 2.0, dtype=np.float32)]


class TestSiglip2:
    def test_preprocess_squashes_to_224_and_centers(self):
        out = clip._preprocess_siglip(_rgb_image((400, 100)))
        assert out.shape == (1, 3, 224, 224) and out.dtype == np.float32
        assert np.allclose(out[0, :, 0, 0], (128 / 255.0 - 0.5) / 0.5, atol=1e-3)

    def test_canonical_text(self):
        assert clip._siglip_canonical("  Gâteau d'Anniversaire, à la PLAGE ! ") == "gâteau danniversaire à la plage"

    def test_embed_text_routes_to_siglip(self, monkeypatch):
        sess, tok = _SigFakeSession(), _SigFakeTokenizer()
        monkeypatch.setattr(clip, "_sess_stext", sess)
        monkeypatch.setattr(clip, "_stokenizer", tok)
        vec = clip.embed_text("Une Maison!", "siglip2")
        assert tok.seen == ["une maison"]
        ids = sess.feeds[0]["text"]
        assert ids.dtype == np.int32 and ids.shape == (1, 64)
        assert vec.shape == (768,) and np.isclose(np.linalg.norm(vec), 1.0)

    def test_default_model_follows_settings(self, monkeypatch):
        sess, tok = _SigFakeSession(), _SigFakeTokenizer()
        monkeypatch.setattr(clip, "_sess_stext", sess)
        monkeypatch.setattr(clip, "_stokenizer", tok)
        monkeypatch.setattr(clip.settings, "search_model", "siglip2")
        assert clip.embed_text("chien").shape == (768,)

    def test_embed_batch_runs_one_image_per_call(self, monkeypatch):
        sess = _SigFakeSession()
        monkeypatch.setattr(clip, "_sess_svision", sess)
        out = clip.embed_batch([_rgb_image(), _rgb_image((30, 90))], "siglip2")
        assert out.shape == (2, 768)
        assert [f["image"].shape for f in sess.feeds] == [(1, 3, 224, 224)] * 2
        assert clip.embed_pil(_rgb_image(), "siglip2").shape == (768,)

    def test_unload_drops_siglip_sessions(self, monkeypatch):
        monkeypatch.setattr(clip, "_sess_svision", object())
        monkeypatch.setattr(clip, "_sess_stext", object())
        assert clip.unload() is True
        assert clip._sess_svision is None and clip._sess_stext is None

    def test_warm_up_text_siglip(self, monkeypatch):
        sess, tok = _SigFakeSession(), _SigFakeTokenizer()
        monkeypatch.setattr(clip, "_sess_stext", sess)
        monkeypatch.setattr(clip, "_stokenizer", tok)
        clip.warm_up_text("siglip2")
        assert tok.seen == ["a beach"]


class TestLoadTokenizer:
    """The unit-test env has no tokenizers wheel: stub the 1.x API surface."""

    @pytest.fixture
    def loaded(self, monkeypatch):
        class _Tokenizer:
            truncation = None
            padding = "from tokenizer.json"

            @classmethod
            def from_file(cls, path):
                tok = cls()
                tok.path = path
                return tok

            def compile(self):
                return ("compiled", self)

        module = types.ModuleType("tokenizers")
        module.Tokenizer = _Tokenizer
        module.Truncation = lambda **kw: kw
        module.Padding = lambda **kw: kw
        monkeypatch.setitem(sys.modules, "tokenizers", module)

    def test_pads_and_truncates_to_the_same_length(self, loaded, tmp_path):
        state, tok = clip._load_tokenizer(tmp_path / "tokenizer.json", 77, (49407, "<|endoftext|>"))
        assert state == "compiled"
        assert tok.path == str(tmp_path / "tokenizer.json")
        assert tok.truncation == {"max_length": 77}
        assert tok.padding == {"length": 77, "pad_id": 49407, "pad_token": "<|endoftext|>"}

    def test_without_pad_clears_the_file_default(self, loaded, tmp_path):
        _, tok = clip._load_tokenizer(tmp_path / "tokenizer.json", 128)
        assert tok.truncation == {"max_length": 128}
        assert tok.padding is None
