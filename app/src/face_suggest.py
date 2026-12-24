"""Which named person does each unnamed cluster look like?

One mean embedding per person blurs a face that aged or changes with the light:
a child at 2 and at 10 averages to neither. Each named person is described here
by a few prototypes, and a cluster is suggested for the closest one only when it
is clearly closer than the runner-up. Suggestions are always confirmed by hand.
"""
from __future__ import annotations

import numpy as np

PROTOTYPES = 5
MIN_SIMILARITY = 0.50
MIN_MARGIN = 0.05
_ITERATIONS = 10


def _unit(a: np.ndarray) -> np.ndarray:
    return a / np.maximum(np.linalg.norm(a, axis=-1, keepdims=True), 1e-9)


def prototypes(faces: np.ndarray, k: int = PROTOTYPES) -> np.ndarray:
    """At most ``k`` unit vectors covering ``faces`` (spherical k-means, deterministic)."""
    if len(faces) <= k:
        return faces
    centers = [_unit(faces.mean(axis=0))]
    for _ in range(k - 1):
        centers.append(faces[np.argmin((faces @ np.stack(centers).T).max(axis=1))])
    out = np.stack(centers)
    for _ in range(_ITERATIONS):
        nearest = np.argmax(faces @ out.T, axis=1)
        out = np.stack([_unit(faces[nearest == j].mean(axis=0)) if (nearest == j).any() else out[j]
                        for j in range(len(out))])
    return out


def suggest(mat: np.ndarray, person_ids: list[int | None], photo_uids: list[str], named: set[int],
            means: tuple[np.ndarray, np.ndarray]) -> dict[int, list[tuple[int, float]]]:
    """{named person id: [(unnamed cluster id, similarity), …]}, best first.

    A cluster that shares a photo with the person is dropped: nobody appears twice
    in one photo.
    """
    owner = np.array([-1 if p is None else p for p in person_ids], dtype=np.int64)
    order = np.argsort(owner, kind="stable")
    ids, starts = np.unique(owner[order], return_index=True)
    rows = {int(i): r for i, r in zip(ids, np.split(order, starts[1:]))}
    people = sorted(p for p in named if p in rows)
    pids, cluster_means = means
    keep = ~np.isin(pids, np.fromiter(named, dtype=np.int64, count=len(named)))
    clusters, cluster_means = pids[keep], cluster_means[keep]
    if not people or not len(clusters):
        return {}
    protos = [prototypes(np.asarray(mat[rows[p]], dtype=np.float32)) for p in people]
    offsets = np.cumsum([0] + [len(p) for p in protos[:-1]])
    scores = np.maximum.reduceat(cluster_means @ np.concatenate(protos).T, offsets, axis=1)
    best = scores.argmax(axis=1)
    top = scores[np.arange(len(clusters)), best]
    second = np.partition(scores, -2, axis=1)[:, -2] if len(people) > 1 else np.zeros(len(clusters))
    photos: dict[int, set[str]] = {}
    out: dict[int, list[tuple[int, float]]] = {}
    for i in np.flatnonzero((top >= MIN_SIMILARITY) & (top - second >= MIN_MARGIN)):
        person, cluster = people[best[i]], int(clusters[i])
        if cluster not in rows:
            continue
        if person not in photos:
            photos[person] = {photo_uids[j] for j in rows[person]}
        if any(photo_uids[j] in photos[person] for j in rows[cluster]):
            continue
        out.setdefault(person, []).append((cluster, float(top[i])))
    for found in out.values():
        found.sort(key=lambda c: -c[1])
    return out
