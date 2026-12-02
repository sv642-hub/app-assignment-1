"""The numpy probe fit and the layer choice by cross-validation."""

import random

import numpy as np
import pytest

from app_assignment_1.probe import auroc, train_probe
from app_assignment_1.probe_fit import (
    choose_layer,
    cross_val_auroc,
    fit_probe,
    logits,
    stratified_folds,
)


def signal_data(n=200, size=6, strength=2.0, seed=1):
    """Feature 2 carries the label; the rest are noise on different scales."""
    rng = random.Random(seed)
    labels = [i % 2 == 0 for i in range(n)]
    rows = []
    for label in labels:
        row = [rng.gauss(0, 1) * (10**k) for k in range(size)]
        row[2] += strength * (1 if label else -1) * 100
        rows.append(row)
    return rows, labels


def noise(n=200, size=6, seed=2):
    rng = random.Random(seed)
    return [[rng.gauss(0, 1) for _ in range(size)] for _ in range(n)]


def test_fit_separates_a_signal_on_raw_features():
    rows, labels = signal_data()
    probe = fit_probe(rows, labels)
    assert auroc([probe.logit(r) for r in rows], labels) > 0.95
    # The probe works on the raw vector: the folded-back weight on the
    # signal is the largest after scaling by each feature's spread.
    spread = np.asarray(rows).std(axis=0)
    assert int(np.argmax(np.abs(np.asarray(probe.weights)) * spread)) == 2


def test_fit_agrees_with_the_plain_trainer_on_order():
    rows, labels = signal_data(n=60, size=3)
    small = [[value / 1000 for value in row] for row in rows]
    fast = fit_probe(small, labels, l2=1e-4)
    slow = train_probe(small, labels)
    fast_scores = [fast.logit(r) for r in small]
    slow_scores = [slow.logit(r) for r in small]
    assert auroc(fast_scores, labels) >= auroc(slow_scores, labels) - 0.02


def test_batch_logits_match_the_probe():
    rows, labels = signal_data(n=40)
    probe = fit_probe(rows, labels)
    batch = logits(probe, np.asarray(rows))
    assert batch == pytest.approx([probe.logit(r) for r in rows], rel=1e-9)


def test_constant_feature_does_not_break_the_fit():
    rows, labels = signal_data(n=40)
    rows = [[*row, 5.0] for row in rows]
    probe = fit_probe(rows, labels)
    assert all(np.isfinite(probe.weights))


def test_stronger_penalty_shrinks_the_weights():
    rows, labels = signal_data(n=80)
    loose = fit_probe(rows, labels, l2=1e-3)
    tight = fit_probe(rows, labels, l2=10.0)
    assert np.linalg.norm(tight.weights) < np.linalg.norm(loose.weights)


@pytest.mark.parametrize(
    ("rows", "labels", "l2", "match"),
    [
        ([], [], 0.1, "at least one"),
        ([[1.0], [2.0]], [True], 0.1, "same length"),
        ([[1.0], [2.0]], [True, True], 0.1, "both"),
        ([[1.0], [float("nan")]], [True, False], 0.1, "finite"),
        ([[1.0], [2.0]], [True, False], 0.0, "l2"),
    ],
)
def test_fit_rejects_bad_input(rows, labels, l2, match):
    with pytest.raises(ValueError, match=match):
        fit_probe(rows, labels, l2)


def test_folds_spread_each_class_and_repeat():
    labels = [True] * 23 + [False] * 12
    folds = stratified_folds(labels, 5, seed=0)
    assert folds == stratified_folds(labels, 5, seed=0)
    for value, total in ((True, 23), (False, 12)):
        counts = [
            sum(
                1
                for f, label in zip(folds, labels, strict=True)
                if f == k and label == value
            )
            for k in range(5)
        ]
        assert sum(counts) == total
        assert max(counts) - min(counts) <= 1


def test_folds_need_enough_of_each_class():
    with pytest.raises(ValueError, match="at least 5"):
        stratified_folds([True] * 10 + [False] * 4, 5, seed=0)
    with pytest.raises(ValueError, match="2 folds"):
        stratified_folds([True, False], 1, seed=0)


def test_cross_validation_scores_held_out_rows():
    rows, labels = signal_data()
    assert cross_val_auroc(np.asarray(rows), labels, 1e-2) > 0.9
    # Pure noise stays near chance when scored on rows it did not train on.
    assert abs(cross_val_auroc(np.asarray(noise()), labels, 1e-2) - 0.5) < 0.15


def test_choose_layer_picks_the_layer_with_the_signal():
    rows, labels = signal_data()
    by_layer = {
        4: np.asarray(noise(seed=3)),
        8: np.asarray(rows),
        12: np.asarray(noise()),
    }
    choice = choose_layer(by_layer, labels, l2_grid=(1e-2, 1.0), steps=200)
    assert choice.layer == 8
    assert choice.auroc == max(choice.table.values())
    expected = {f"{layer}/{l2:g}" for layer in (4, 8, 12) for l2 in (1e-2, 1.0)}
    assert set(choice.table) == expected


def test_choose_layer_breaks_ties_toward_the_earlier_layer():
    rows, labels = signal_data()
    same = np.asarray(rows)
    choice = choose_layer({12: same, 4: same}, labels, l2_grid=(1e-2,), steps=100)
    assert choice.layer == 4


def test_choose_layer_needs_layers_and_penalties():
    rows, labels = signal_data(n=20)
    with pytest.raises(ValueError, match="No layers"):
        choose_layer({}, labels)
    with pytest.raises(ValueError, match="l2_grid"):
        choose_layer({1: np.asarray(rows)}, labels, l2_grid=())
