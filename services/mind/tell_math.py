"""Deterministic standardization, clustering, and descriptions of numeric tells."""
from dataclasses import dataclass
from math import exp

import numpy as np
from numpy.typing import NDArray

from core.alive_config import TellSettings

Array = NDArray[np.float64]
FEATURE_WORDS = (
    ('slower keystrokes', 'closer keystrokes'),
    ('more uneven typing', 'steadier typing'),
    ('longer bursts', 'shorter bursts'),
    ('more corrections', 'fewer corrections'),
    ('faster typing', 'slower typing'),
    ('longer pauses', 'shorter pauses'),
    ('longer longest pause', 'shorter longest pause'),
    ('faster mouse movement', 'slower mouse movement'),
    ('more mouse direction changes', 'steadier mouse movement'),
    ('more clicks', 'fewer clicks'),
    ('many app switches', 'few app switches'),
    ('switching among more apps', 'switching among fewer apps'),
    ('longer in each window', 'less time in each window'),
    ('more scrolling', 'less scrolling'),
)


def ew_update(sample: Array, mean: Array, variance: Array, alpha: float) -> tuple[Array, Array]:
    delta = sample - mean
    return mean + alpha * delta, (1 - alpha) * (variance + alpha * delta**2)


def standardize(sample: Array, mean: Array, variance: Array, config: TellSettings) -> Array:
    scale = np.maximum(np.sqrt(variance), config.baseline_floors)
    return np.clip((sample - mean) / scale, -config.z_clip, config.z_clip)


def rms_distances(samples: Array, centers: Array) -> Array:
    return np.sqrt(np.mean((samples[:, None] - centers[None, :])**2, axis=2))


def _starts(data: Array, count: int, rng: np.random.Generator) -> Array:
    centers = [data[rng.integers(len(data))]]
    while len(centers) < count:
        weights = np.min(rms_distances(data, np.asarray(centers))**2, axis=1)
        total = weights.sum()
        if total == 0:
            break
        centers.append(data[rng.choice(len(data), p=weights / total)])
    return np.asarray(centers)


def _numpy_fit(data: Array, centers: Array, iterations: int) -> tuple[float, NDArray[np.intp]]:
    labels = np.full(len(data), -1)
    for _ in range(iterations):
        updated = rms_distances(data, centers).argmin(axis=1)
        if np.array_equal(updated, labels):
            break
        labels = updated
        for index in range(len(centers)):
            members = data[labels == index]
            if len(members):
                centers[index] = members.mean(axis=0)
    distances = rms_distances(data, centers)
    return float(np.sum(distances.min(axis=1)**2)), distances.argmin(axis=1)


@dataclass(frozen=True)
class Shape:
    center: Array
    radius: float
    members: int
    example: int


def fit_shapes(data: Array, config: TellSettings, *, prefer_sklearn: bool = True) -> tuple[list[Shape], float, int]:
    count = min(config.clusters, len(np.unique(data, axis=0)))
    kmeans = None
    if prefer_sklearn:
        try:
            from sklearn.cluster import KMeans

            kmeans = KMeans(n_clusters=count, n_init=config.fit_restarts,
                            random_state=config.seed, max_iter=config.fit_iterations, tol=0.)
        except (ImportError, OSError, ValueError):
            pass  # The installed NumPy path also handles unavailable or incompatible optional wheels.
    if kmeans is not None:
        labels = kmeans.fit_predict(data)
    else:
        rng = np.random.default_rng(config.seed)
        _, labels = min((_numpy_fit(data, _starts(data, count, rng), config.fit_iterations)
                         for _ in range(config.fit_restarts)), key=lambda result: result[0])
    shapes, loss = [], 0.
    for index in range(count):
        members = np.flatnonzero(labels == index)
        if len(members) < config.cluster_min_windows:
            continue
        cluster = data[members]
        center = cluster.mean(axis=0)
        distances = rms_distances(cluster, center[None, :])[:, 0]
        radius = max(config.radius_floor, float(np.quantile(distances, config.radius_quantile)))
        shapes.append(Shape(center, radius, len(members), int(members[distances.argmin()])))
        loss += float(np.sum(distances**2))
    return shapes, loss, 2 if kmeans is not None else 1


def confidence(nearest: float, runner_up: float | None, radius: float, config: TellSettings) -> float:
    separation = 1. if runner_up is None else min(1., (runner_up - nearest) / config.ambiguity_scale)
    return exp(-0.5 * (nearest / radius)**2) * separation


def describe(vector: tuple[float, ...], config: TellSettings) -> str:
    strongest = sorted(range(len(vector)), key=lambda index: -abs(vector[index]))[:config.description_terms]
    phrases = [FEATURE_WORDS[index][int(vector[index] < 0)] for index in strongest
               if abs(vector[index]) >= config.description_z]
    return ' + '.join(phrases) or 'close to your usual input pattern'
