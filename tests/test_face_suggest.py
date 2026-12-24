from __future__ import annotations

import numpy as np

import face_suggest as fs


def _near(base, noise, seed):
    v = base + noise * np.random.default_rng(seed).standard_normal(512) / np.sqrt(512)
    return (v / np.linalg.norm(v)).astype(np.float32)


def _axis(i):
    v = np.zeros(512, dtype=np.float32)
    v[i] = 1
    return v


def _library():
    """Person 1 has two very different looks (axes 0 and 1); person 2 is on axis 2."""
    faces = [(1, f"a{i}", _near(_axis(i % 2), 0.3, i)) for i in range(20)]
    faces += [(2, f"b{i}", _near(_axis(2), 0.3, 100 + i)) for i in range(10)]
    faces += [(10, "c1", _near(_axis(1), 0.3, 200)), (11, "c2", _near(_axis(5), 0.3, 201)),
              (12, "a1", _near(_axis(1), 0.3, 202)), (13, "c3", _near(_axis(0) + _axis(2), 0.1, 203))]
    return faces


def _suggest(faces, named=frozenset({1, 2})):
    pids = [f[0] for f in faces]
    mat = np.stack([f[2] for f in faces])
    ids = np.unique(pids)
    means = np.stack([fs._unit(mat[np.array(pids) == i].mean(axis=0)) for i in ids])
    return fs.suggest(mat, pids, [f[1] for f in faces], set(named), (ids, means))


def test_prototypes_cover_both_looks_where_the_mean_does_not():
    faces = np.stack([f[2] for f in _library() if f[0] == 1])
    protos = fs.prototypes(faces)
    assert protos.shape == (fs.PROTOTYPES, 512)
    assert np.allclose(np.linalg.norm(protos, axis=1), 1, atol=1e-5)
    assert min((protos @ _axis(0)).max(), (protos @ _axis(1)).max()) > 0.9 > fs._unit(faces.mean(axis=0)) @ _axis(0)


def test_suggests_lookalike_but_not_stranger_same_photo_or_ambiguous():
    out = _suggest(_library())
    assert [c for c, _ in out[1]] == [10] and 2 not in out


def test_nothing_named_or_no_cluster():
    assert _suggest(_library(), named=()) == {}
    assert _suggest([f for f in _library() if f[0] < 3]) == {}


def test_unassigned_faces_and_a_single_named_person():
    faces = _library()
    pids = [None if f[0] == 11 else f[0] for f in faces]
    mat = np.stack([f[2] for f in faces])
    out = fs.suggest(mat, pids, [f[1] for f in faces], {1}, (np.array([10]), faces[30][2][None]))
    assert [c for c, _ in out[1]] == [10]
