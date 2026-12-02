"""Fitting the linear probe on real activations, and choosing its layer.

`probe.train_probe` is plain Python and far too slow for Qwen3-1.7B's 2,048
features on thousands of examples. `fit_probe` fits the same model, logistic
regression, with numpy and an L2 penalty, and returns a `LinearProbe` on the
raw features, so `run_gate` scores dev exactly as before.

`choose_layer` picks the layer and penalty by stratified cross-validation
AUROC on the training set only, never on dev (docs/PROBE.md, "Proposed
decisions").

Needs numpy (the dev group and the probe extra). Nothing here runs in the
gateway.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from app_assignment_1.probe import LinearProbe, auroc

# Penalties tried by `choose_layer`, on the mean log loss of standardized
# features. Fixed before any real run.
L2_GRID: tuple[float, ...] = (1e-3, 1e-2, 1e-1, 1.0)
FOLDS = 5
SEED = 0
STEPS = 500

Matrix = NDArray[np.float64]


def fit_probe(
    features: Sequence[Sequence[float]] | Matrix,
    labels: Sequence[bool],
    l2: float = 1e-2,
    steps: int = STEPS,
) -> LinearProbe:
    """Fit L2-penalized logistic regression; return it on the raw features.

    Features are standardized with the training mean and spread, fitted by
    Nesterov-accelerated gradient descent with a step from the loss's
    smoothness bound, then folded back so `LinearProbe.logit` takes the raw
    vector. The bias is not penalized.
    """
    x = np.asarray(features, dtype=np.float64)
    y = np.asarray(labels, dtype=np.float64)
    if x.ndim != 2 or len(x) == 0:
        raise ValueError("Training needs at least one example.")
    if len(x) != len(y):
        raise ValueError("Features and labels must have the same length.")
    if len(set(labels)) < 2:
        raise ValueError("Training needs both correct and wrong examples.")
    if not np.isfinite(x).all():
        raise ValueError("Probe features must be finite numbers.")
    if l2 <= 0:
        raise ValueError("l2 must be above zero.")
    mean = x.mean(axis=0)
    spread = x.std(axis=0)
    spread[spread == 0] = 1.0
    z = np.hstack([(x - mean) / spread, np.ones((len(x), 1))])
    penalty = np.ones(z.shape[1])
    penalty[-1] = 0.0
    # The log loss's gradient is Lipschitz with constant ||Z||^2 / (4n).
    step = 1.0 / (_top_eigenvalue(z) / (4 * len(z)) + l2)
    weights = np.zeros(z.shape[1])
    previous = weights
    for index in range(steps):
        look = weights + index / (index + 3) * (weights - previous)
        error = _sigmoid(z @ look) - y
        gradient = z.T @ error / len(z) + l2 * penalty * look
        previous, weights = weights, look - step * gradient
    scaled = weights[:-1] / spread
    bias = float(weights[-1] - scaled @ mean)
    return LinearProbe(tuple(float(w) for w in scaled), bias)


def _top_eigenvalue(z: Matrix, rounds: int = 50) -> float:
    """Largest eigenvalue of Z^T Z, by power iteration from a fixed start."""
    vector = np.ones(z.shape[1]) / np.sqrt(z.shape[1])
    value = 1.0
    for _ in range(rounds):
        product = z.T @ (z @ vector)
        value = float(np.linalg.norm(product))
        if value == 0:
            return 1.0
        vector = product / value
    return value


def _sigmoid(values: Matrix) -> Matrix:
    """Logistic function, safe for large inputs."""
    result: Matrix = np.exp(-np.logaddexp(0.0, -values))
    return result


def logits(probe: LinearProbe, features: Matrix) -> list[float]:
    """The probe's logits for many rows at once (same as `probe.logit`)."""
    weights = np.asarray(probe.weights, dtype=np.float64)
    values = np.asarray(features, dtype=np.float64) @ weights + probe.bias
    return [float(v) for v in values]


def stratified_folds(labels: Sequence[bool], folds: int, seed: int) -> list[int]:
    """Assign each example to a fold, spreading each class evenly."""
    if folds < 2:
        raise ValueError("Cross-validation needs at least 2 folds.")
    rng = np.random.default_rng(seed)
    assignment = [0] * len(labels)
    for value in (True, False):
        members = [i for i, label in enumerate(labels) if label == value]
        if len(members) < folds:
            raise ValueError(f"Each class needs at least {folds} examples.")
        for position, index in enumerate(rng.permutation(members)):
            assignment[int(index)] = position % folds
    return assignment


def cross_val_auroc(
    features: Matrix,
    labels: Sequence[bool],
    l2: float,
    folds: int = FOLDS,
    seed: int = SEED,
    steps: int = STEPS,
) -> float:
    """Mean held-out AUROC over stratified folds of the training set."""
    assignment = stratified_folds(labels, folds, seed)
    x = np.asarray(features, dtype=np.float64)
    scores = []
    for fold in range(folds):
        train = [i for i, f in enumerate(assignment) if f != fold]
        held = [i for i, f in enumerate(assignment) if f == fold]
        probe = fit_probe(x[train], [labels[i] for i in train], l2, steps)
        scores.append(auroc(logits(probe, x[held]), [labels[i] for i in held]))
    return float(np.mean(scores))


@dataclass(frozen=True)
class Choice:
    """The layer and penalty `choose_layer` picked, and every score it saw."""

    layer: int
    l2: float
    auroc: float
    table: dict[str, float]  # "layer/l2" -> mean held-out AUROC


def choose_layer(
    features_by_layer: Mapping[int, Matrix],
    labels: Sequence[bool],
    l2_grid: Sequence[float] = L2_GRID,
    folds: int = FOLDS,
    seed: int = SEED,
    steps: int = STEPS,
) -> Choice:
    """Pick the layer and penalty with the best cross-validated AUROC.

    Uses the training set only. Ties go to the earlier layer, then the
    larger penalty, so the choice is repeatable.
    """
    if not features_by_layer:
        raise ValueError("No layers to choose from.")
    table: dict[str, float] = {}
    best: tuple[float, int, float] | None = None
    for layer in sorted(features_by_layer):
        for l2 in sorted(l2_grid, reverse=True):
            score = cross_val_auroc(
                features_by_layer[layer], labels, l2, folds, seed, steps
            )
            table[f"{layer}/{l2:g}"] = score
            if best is None or score > best[0]:
                best = (score, layer, l2)
    if best is None:
        raise ValueError("l2_grid is empty.")
    return Choice(layer=best[1], l2=best[2], auroc=best[0], table=table)
