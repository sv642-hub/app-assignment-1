"""Canary releases: which requests a model's canary answers.

A canary is a second version of one model, from the same catalog as its
releases (releases.py), that answers a share of requests. The share is set
per model; the canary state is saved with the model's release history.

The split is decided per request from a hash of the request ID, so it can be
repeated from a saved request. There is no login or session, so one customer's
requests can land on different versions. Each request picks its versions once,
when it starts, so a request in flight keeps them while an operator changes
the canary.
"""

import hashlib
from collections import deque
from uuid import UUID

BUCKETS = 100


def canary_bucket(request_id: UUID) -> int:
    """A bucket from 0 to 99, fixed for a request ID."""
    digest = hashlib.sha256(request_id.bytes).digest()
    return int.from_bytes(digest[:8], "big") % BUCKETS


def in_canary(bucket: int, percent: int) -> bool:
    """Whether a request in `bucket` goes to a canary with this share. Buckets
    below the share go to the canary, so raising it only moves stable
    requests over. Both models use the same bucket, so at the same share a
    request goes to both canaries or to neither."""
    return bucket < percent


class CanaryGuard:
    """A model's canary failure window, apart from the controller's window
    for that model. Canary calls count here and nowhere else, so a bad canary
    can be stopped without touching the version stable traffic uses."""

    def __init__(self, window: int, min_samples: int, threshold: float):
        """Use the monitor's window size, minimum samples and threshold."""
        self.window = window
        self.min_samples = min_samples
        self.threshold = threshold
        self.version: str | None = None
        self.outcomes: deque[bool] = deque(maxlen=window)
        self.tripped = False

    def reset(self) -> None:
        """Forget every outcome: a new or changed canary starts afresh."""
        self.version = None
        self.outcomes.clear()
        self.tripped = False

    def record(self, version: str, failed: bool) -> bool:
        """Count one canary call. True once, when the window first shows the
        canary failing (enough samples and the failure rate at the threshold)."""
        if version != self.version:
            self.reset()
            self.version = version
        if self.tripped:
            return False
        self.outcomes.append(failed)
        if len(self.outcomes) < self.min_samples:
            return False
        if sum(self.outcomes) / len(self.outcomes) < self.threshold:
            return False
        self.tripped = True
        return True
