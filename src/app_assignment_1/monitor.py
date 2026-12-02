"""In-memory failure monitor and controller for the backends.

Windows and disabled backends live in the gateway process. Each window sample
is saved through `Store` (`unsaved_samples`), and `restore` rebuilds the windows
and running cooldowns at startup, so with Postgres they survive a restart.
The gateway saves each intervention to its store (see store.py), which may be
Postgres; `unsaved` holds the ones it has not saved yet.
"""

import time
from collections import Counter, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal

from app_assignment_1.config import Settings
from app_assignment_1.schemas import (
    BackendMonitor,
    BackendName,
    ControllerRules,
    Intervention,
    InterventionAction,
    MonitorSample,
)

Outcome = Literal["ok", "format_failure", "call_error"]
DetectReason = Literal["timeout", "call_error", "format_failure", "failure"]
# Interventions that start or end a cooldown. Both kinds of enable clear the
# window; an operator enable also ends a running cooldown.
WINDOW_EVENTS = ("disabled", "re-enabled", "operator_enabled")
OPERATOR_ACTIONS = ("operator_disabled", "operator_enabled")
# What a restart reads back: each model's newest of each (Store.latest_interventions).
RESTORE_ACTIONS = tuple(dict.fromkeys(WINDOW_EVENTS + OPERATOR_ACTIONS))
OUTCOMES: tuple[Outcome, ...] = ("ok", "format_failure", "call_error")
DisabledFor = Literal["failure", "semantic"]
# Every semantic disable reason starts with this (see Gateway._semantic_reason),
# so a restart can tell a semantic disable from a failure one.
SEMANTIC_REASON = "intent differs from Jev's"


class Controller:
    """Disables a backend whose recent failure rate crosses a threshold.

    A failure is a reply that fails the format check or a call that raises.

    Rules: a sliding window per backend, a minimum sample count before acting,
    a cooldown after which the backend is re-enabled with a fresh window, and an
    action limit that never disables the last usable backend.

    A model whose release was just deployed is watched (see releases.py). While
    it is, crossing the threshold rolls the release back instead: the model
    keeps serving on its rollback target, with a fresh window, so a rollback
    also works on the last usable model.
    """

    def __init__(
        self,
        names: Iterable[BackendName],
        settings: Settings,
        clock: Callable[[], float] = time.monotonic,
    ):
        """Set up one window and one cooldown per model, from the settings."""
        names = list(names)
        self.windows: dict[BackendName, deque[Outcome]] = {
            name: deque(maxlen=settings.monitor_window) for name in names
        }
        self.window = settings.monitor_window
        self.min_samples = settings.monitor_min_samples
        self.threshold = settings.monitor_failure_threshold
        self.cooldown = settings.controller_cooldown_seconds
        self.timeout_streak = settings.monitor_timeout_streak
        self.clock = clock
        # Timeouts in a row per model; any other outcome resets it. A hang
        # fills the window slowly (each call waits out its timeout), so a
        # streak disables the model before monitor_min_samples calls.
        self.timeouts: Counter[BackendName] = Counter()
        # When the current timeout streak's first call started. Kept apart
        # from the window, which evicts old calls while the streak goes on.
        self.streak_start: dict[BackendName, float | None] = {
            name: None for name in names
        }
        # When each call in a model's window started (None for an answer),
        # kept in step with the window, so a disable can report how long the
        # fault went undetected: from the earliest failure still in the window,
        # or from the start of the timeout streak when that tripped it.
        self.starts: dict[BackendName, deque[float | None]] = {
            name: deque(maxlen=settings.monitor_window) for name in names
        }
        # Called with a model's name, the reason and the seconds from the
        # first failure to the disable.
        self.on_detect: list[Callable[[BackendName, DetectReason, float], None]] = []
        # Called with a model's name and a reason each time a call leaves its
        # window over the failure threshold, before and whether or not the
        # controller then acts. `on_detect` fires only after a disable.
        self.on_unhealthy: list[Callable[[BackendName, str], None]] = []
        # Called with each intervention as it is logged.
        self.on_intervention: list[Callable[[Intervention], None]] = []
        self.disabled_until: dict[BackendName, float] = {}
        # Why each disabled model is out. One disabled only for wrong intents
        # still answers as a last resort (see `last_resort`).
        self.disabled_for: dict[BackendName, DisabledFor] = {}
        # Disabled by an operator: no cooldown, only an operator enables it.
        self.held: set[BackendName] = set()
        self.warned: set[BackendName] = set()
        self.log: deque[Intervention] = deque(maxlen=50)
        # Every intervention since start; the log above keeps only the latest.
        self.action_counts: Counter[tuple[str, BackendName]] = Counter()
        self.unsaved: list[Intervention] = []
        # New window samples, waiting for the gateway to save them, so the
        # windows can be rebuilt after a restart (see `restore`).
        self.unsaved_samples: list[MonitorSample] = []
        # Each model's release epoch, stamped on its samples (MonitorSample).
        self.epochs: dict[BackendName, int | None] = dict.fromkeys(self.windows)
        # Called with a model's name when its cooldown ends, so other monitors
        # can start that model's window again too.
        self.on_reenable: list[Callable[[BackendName], None]] = []
        # Models above the semantic baseline that could not be disabled, so
        # kept_last_backend is logged once per run, not on every reply.
        self.semantic_warned: set[BackendName] = set()
        # Models with a release under watch: calls counted since the deploy.
        # Never shorter than the evidence the checks need before they act:
        # the failure minimum, and the semantic minimum when that acts too.
        self.watch_samples = max(
            settings.release_watch_samples,
            settings.monitor_min_samples,
            settings.semantic_min_samples if settings.semantic_actions_enabled else 0,
        )
        self.watching: dict[BackendName, int] = {}
        # Roll a model back; return the version it serves now, or None if it
        # has nowhere to go. Set by the gateway.
        self.roll_back: Callable[[BackendName, str], str | None] | None = None
        # Called with a model's name and its count while watching, and when
        # the watch ends with the release confirmed.
        self.on_watched: list[Callable[[BackendName, int], None]] = []
        self.on_confirm: list[Callable[[BackendName], None]] = []

    def _clear_window(self, name: BackendName) -> None:
        """Empty a model's window and its timeout and hang tracking."""
        self.windows[name].clear()
        self.timeouts[name] = 0
        self.streak_start[name] = None
        self.starts[name].clear()

    def _note(
        self,
        name: BackendName,
        action: InterventionAction,
        reason: str,
        ago: float = 0,
    ) -> None:
        """Add an intervention to the unsaved list, `ago` seconds in the past."""
        at = datetime.now(UTC) - timedelta(seconds=ago)
        item = Intervention(at=at, backend=name, action=action, reason=reason)
        self.log.append(item)
        self.unsaved.append(item)
        self.action_counts[(action, name)] += 1
        for hook in self.on_intervention:
            hook(item)

    def operator_disable(self, name: BackendName, reason: str) -> None:
        """Hold a backend disabled until operator_enable. The caller checks that
        another backend stays usable."""
        if name in self.held:
            return
        self.held.add(name)
        self._note(name, "operator_disabled", reason)

    def operator_enable(self, name: BackendName, reason: str) -> None:
        """Lift an operator hold and any controller cooldown, with a fresh window."""
        if name not in self.held and name not in self.disabled_until:
            return
        self.held.discard(name)
        self.disabled_until.pop(name, None)
        self.disabled_for.pop(name, None)
        self._clear_window(name)
        self.warned.discard(name)
        self.semantic_warned.discard(name)
        # Like a re-enable at the end of a cooldown: the semantic window
        # starts again too.
        for reset in self.on_reenable:
            reset(name)
        self._clear_kept(name)
        self._note(name, "operator_enabled", reason)

    def watch(self, name: BackendName) -> None:
        """Start watching a new release, with a fresh window: calls to the
        version before it say nothing about this one."""
        self.watching[name] = 0
        self._clear_window(name)
        self.warned.discard(name)
        self.semantic_warned.discard(name)

    def unwatch(self, name: BackendName) -> None:
        """End a watch after a rollback, with a fresh window for the version
        the model serves now."""
        self.watching.pop(name, None)
        self._clear_window(name)
        self.warned.discard(name)
        self.semantic_warned.discard(name)

    def _count_watch(self, name: BackendName) -> None:
        """Count one request toward the watch of a new release."""
        if name not in self.watching:
            return
        if self.watching[name] >= self.watch_samples:
            return
        self.watching[name] += 1
        count = self.watching[name]
        for hook in self.on_watched:
            hook(name, count)

    def finish_call(self, name: BackendName) -> None:
        """After every check on one call, the semantic one included: confirm
        a watched release that has served its watch below the threshold.
        Confirming here, not in `record`, gives the semantic check on the
        last call of the watch its chance to roll back."""
        count = self.watching.get(name)
        if count is None or count < self.watch_samples or self._failing(name):
            return
        del self.watching[name]
        for confirm in self.on_confirm:
            confirm(name)

    def _roll_back(self, name: BackendName, reason: str) -> str | None:
        """Roll back a watched release. None if there is nowhere to go, and
        the usual disable rules apply."""
        if self.roll_back is None:
            return None
        version = self.roll_back(name, reason)
        if version is None:
            return None
        # The gateway's release hook has already called unwatch.
        self.watching.pop(name, None)
        self._note(name, "rolled_back", f"back to {version}; {reason}")
        return f"rolled back {name} to {version}: {reason}"

    def is_disabled(self, name: BackendName) -> bool:
        # Check the cooldown first, so one that ended under a hold still logs.
        """Return True while the model is cooling down or held off."""
        cooling = self._cooling_down(name)
        return cooling or name in self.held

    def _cooling_down(self, name: BackendName) -> bool:
        """Return True during a cooldown, and log when one has ended."""
        until = self.disabled_until.get(name)
        if until is None:
            return False
        now = self.clock()
        if now < until:
            return True
        # Re-enabling happens on the next check; log when the cooldown ended.
        del self.disabled_until[name]
        self.disabled_for.pop(name, None)
        self._clear_window(name)
        for reset in self.on_reenable:
            reset(name)
        self._clear_kept(name)
        self._note(name, "re-enabled", "cooldown elapsed; window reset", now - until)
        return False

    def _clear_kept(self, back: BackendName) -> None:
        """`back` is usable again: start the window again of any other model
        kept as the last backend while it was out. That window holds what
        failed while nothing else could answer, not what the model does now.
        If it still fails, it fills again and the usual rule disables it."""
        for other in self.warned - {back}:
            self.windows[other].clear()
            self.warned.discard(other)

    def record(
        self, name: BackendName, failed: bool, can_disable: bool, own_route: bool = True
    ) -> str | None:
        """Record one reply's format check; return the action taken, if any.
        Only calls on the model's own route count toward a release's watch:
        the semantic check sees only those, so rerouted calls alone must not
        confirm a release."""
        outcome: Outcome = "format_failure" if failed else "ok"
        return self._record(name, outcome, can_disable, own_route)

    def record_error(
        self,
        name: BackendName,
        can_disable: bool,
        own_route: bool = True,
        timed_out: bool = False,
        call_seconds: float = 0,
    ) -> str | None:
        """Record one call that raised; return the action taken, if any.
        `call_seconds` is how long the call ran, so a hang's first failure is
        dated from when that call started."""
        return self._record(
            name, "call_error", can_disable, own_route, timed_out, call_seconds
        )

    def _record(
        self,
        name: BackendName,
        outcome: Outcome,
        can_disable: bool,
        own_route: bool,
        timed_out: bool = False,
        call_seconds: float = 0,
    ) -> str | None:
        # A cooldown that has ended is processed before this sample counts, so
        # a reply from a call still in flight is not cleared by the re-enable.
        # A restart then agrees: the re-enable is dated when the cooldown
        # ended, and this sample is after it.
        """Add an outcome to the window and disable the model if it is failing."""
        self._cooling_down(name)
        window = self.windows[name]
        window.append(outcome)
        self.starts[name].append(
            None if outcome == "ok" else self.clock() - call_seconds
        )
        if timed_out:
            began = self.clock() - call_seconds
            first = self.streak_start[name]
            # Hung calls can finish out of order: keep the earliest start.
            self.streak_start[name] = began if first is None else min(first, began)
            self.timeouts[name] += 1
        else:
            self.timeouts[name] = 0
            self.streak_start[name] = None
        self.unsaved_samples.append(
            MonitorSample(
                at=datetime.now(UTC),
                model=name,
                monitor="failure",
                outcome=outcome,
                epoch=self.epochs[name],
            )
        )
        failures = sum(item != "ok" for item in window)
        rate = failures / len(window)
        window_trips = len(window) >= self.min_samples and rate >= self.threshold
        streak = self.timeouts[name] >= self.timeout_streak
        if not window_trips and not streak:
            self.warned.discard(name)
            if own_route:
                self._count_watch(name)
            return None
        for hook in self.on_unhealthy:
            hook(name, f"failure rate {rate:.0%} over last {len(window)} calls")
        if name in self.disabled_until and name not in self.watching:
            return None
        errors = window.count("call_error")
        kind = (
            "format failure"
            if not errors
            else "call error"
            if errors == failures
            else "failure"
        )
        reason = f"{kind} rate {rate:.0%} over last {len(window)} calls"
        detect: DetectReason = (
            "format_failure"
            if not errors
            else "call_error"
            if errors == failures
            else "failure"
        )
        if streak and not window_trips:
            reason = f"{self.timeouts[name]} timeouts in a row; {reason}"
        if streak:
            detect = "timeout"
        if name in self.watching:
            action = self._roll_back(name, reason)
            if action is not None:
                return action
            self.watching.pop(name, None)
            if name in self.disabled_until:
                return None
        return self._disable(name, reason, can_disable, self.warned, "failure", detect)

    def _failing(self, name: BackendName) -> bool:
        """Return True when the window's failure share reaches the threshold."""
        window = self.windows[name]
        failures = sum(item != "ok" for item in window)
        return bool(window) and failures / len(window) >= self.threshold

    def answering(self, name: BackendName) -> bool:
        """The model has calls in its window and its failure rate is below the
        threshold. An empty window, as after a re-enable, is not evidence."""
        return bool(self.windows[name]) and not self._failing(name)

    def erroring(self, name: BackendName) -> bool:
        """The model is failing and some of its failures are calls that raised.
        Such a model gives no reply at all, where one that only fails the
        format check still gives an apology."""
        return self._failing(name) and "call_error" in self.windows[name]

    def swap_out(self, name: BackendName, other: BackendName) -> str | None:
        """`name` fails on calls that raise but is the last model, because
        `other`, which still gives replies, was disabled first. Bring `other`
        back and disable `name` instead, so customers get an apology, not a
        503. Does nothing unless `name` is over the threshold with enough
        calls, and `other` is out only for format failures."""
        window = self.windows[name]
        if (
            len(window) < self.min_samples
            or not self.erroring(name)
            or name in self.disabled_until
            or other not in self.disabled_until
            or other in self.held
            or self.disabled_for.get(other) != "failure"
            or "call_error" in self.windows[other]
        ):
            return None
        del self.disabled_until[other]
        self.disabled_for.pop(other, None)
        self.windows[other].clear()
        for reset in self.on_reenable:
            reset(other)
        self._note(other, "re-enabled", f"{name} fails on calls; window reset")
        failures = sum(item != "ok" for item in window)
        reason = (
            f"call error rate {failures / len(window):.0%} "
            f"over last {len(window)} calls"
        )
        return self._disable(name, reason, True, self.warned, "failure")

    def last_resort(self, name: BackendName) -> bool:
        """The model is disabled only because its intents differ from Jev's.
        The gateway still calls it when no other model answers: a reply with a
        possibly wrong intent is better than a 503. Its own failure rate does
        not matter, as for an enabled model that is the last one left: a model
        that answers some calls beats a certain 503, and excluding it would
        freeze its window until the cooldown ends. A model an operator holds
        is never a last resort."""
        return (
            name not in self.held
            and self.is_disabled(name)
            and self.disabled_for.get(name) == "semantic"
        )

    def record_semantic(
        self, name: BackendName, reason: str | None, can_disable: bool
    ) -> str | None:
        """Act on the semantic monitor: `reason` is set while the model is
        above the baseline, None otherwise. Return the action taken, if any."""
        if reason is None:
            self.semantic_warned.discard(name)
            return None
        if name in self.watching:
            action = self._roll_back(name, reason)
            if action is not None:
                return action
            self.watching.pop(name, None)
        if name in self.disabled_until:
            return None
        return self._disable(
            name, reason, can_disable, self.semantic_warned, "semantic"
        )

    def _disable(
        self,
        name: BackendName,
        reason: str,
        can_disable: bool,
        warned: set[BackendName],
        kind: DisabledFor,
        detect: DetectReason | None = None,
    ) -> str | None:
        """Disable the model, or roll back a release being watched, and log why."""
        if not can_disable:
            # Log once per run above the threshold, not on every failing request.
            if name not in warned:
                warned.add(name)
                self._note(name, "kept_last_backend", reason)
            return None
        warned.discard(name)
        self.disabled_until[name] = self.clock() + self.cooldown
        self.disabled_for[name] = kind
        self._note(name, "disabled", reason)
        if detect == "timeout":
            # A streak disable is dated from the first call of the streak, not
            # from an older failure in the window, and not from the window's
            # oldest call: a short window has evicted the streak's start.
            started = self.streak_start[name]
        else:
            failed_at = [t for t in self.starts[name] if t is not None]
            started = min(failed_at) if failed_at else None
        if detect is not None and started is not None:
            for hook in self.on_detect:
                hook(name, detect, max(0.0, self.clock() - started))
        return f"disabled {name}: {reason}"

    def restore(
        self,
        interventions: Sequence[Intervention],
        samples: Sequence[MonitorSample],
        now: datetime,
        resets: Mapping[BackendName, datetime] | None = None,
    ) -> dict[BackendName, datetime | None]:
        """Rebuild the windows, cooldowns and operator holds after a restart.

        A cooldown still running when the gateway stopped resumes for the time
        left, unless an operator ended it. A re-enable, by the controller or an
        operator, clears a model's window, so only samples after the last one
        go back in, or after the end of a cooldown that ended while it was
        stopped. `resets` gives other times a model's window was cleared, such
        as a release deploy or rollback; the latest of all of them wins. A
        model whose last operator action was a disable is held again. A
        resumed cooldown keeps its reason, failure or semantic, so a semantic
        disable is still a last resort.
        `interventions` are oldest first, and only the newest of each action
        per model matters, so `Store.latest_interventions(RESTORE_ACTIONS)` is
        enough. `samples` are oldest first. Returns each model's cutoff: its
        window starts after that time, or from the oldest sample for None.
        """
        cutoffs: dict[BackendName, datetime | None] = {}
        for name, window in self.windows.items():
            events = [
                i
                for i in interventions
                if i.backend == name and i.action in WINDOW_EVENTS
            ]
            cutoff: datetime | None = None
            if events:
                last = events[-1]
                left = self.cooldown - (now - last.at).total_seconds()
                if last.action == "disabled" and left > 0:
                    self.disabled_until[name] = self.clock() + left
                    self.disabled_for[name] = (
                        "semantic"
                        if last.reason.startswith(SEMANTIC_REASON)
                        else "failure"
                    )
                    enabled = [e for e in events if e.action != "disabled"]
                    cutoff = enabled[-1].at if enabled else None
                elif last.action == "disabled":
                    # The cooldown ended while the gateway was stopped. Live,
                    # the re-enable at its end clears the window, which drops
                    # samples from calls still running during the cooldown.
                    cutoff = last.at + timedelta(seconds=self.cooldown)
                else:
                    cutoff = last.at
            reset = (resets or {}).get(name)
            if reset is not None and (cutoff is None or reset > cutoff):
                cutoff = reset
            holds = [
                i.action
                for i in interventions
                if i.backend == name and i.action in OPERATOR_ACTIONS
            ]
            if holds and holds[-1] == "operator_disabled":
                self.held.add(name)
            outcomes = [
                s.outcome
                for s in samples
                if s.model == name
                and s.monitor == "failure"
                and (cutoff is None or s.at > cutoff)
            ]
            window.clear()
            window.extend(o for o in outcomes if o in OUTCOMES)
            # Keep the start times in step with the window. A restored sample
            # has only a wall-clock time, so it gets no start: restored
            # failures do not count toward detection time, which understates it
            # rather than inventing one.
            self.starts[name].clear()
            self.starts[name].extend(None for _ in window)
            self.timeouts[name] = 0
            self.streak_start[name] = None
            cutoffs[name] = cutoff
        return cutoffs

    def rules(self) -> ControllerRules:
        """Return the controller's thresholds for `/v1/health`."""
        return ControllerRules(
            window=self.window,
            min_samples=self.min_samples,
            failure_threshold=self.threshold,
            cooldown_seconds=self.cooldown,
        )

    def stats(self) -> list[BackendMonitor]:
        """Return each model's window, state and cooldown for `/v1/health`."""
        result = []
        for name, window in self.windows.items():
            disabled = self._cooling_down(name)
            format_failures = window.count("format_failure")
            call_errors = window.count("call_error")
            failures = format_failures + call_errors
            result.append(
                BackendMonitor(
                    name=name,
                    samples=len(window),
                    format_failures=format_failures,
                    call_errors=call_errors,
                    failure_rate=round(failures / len(window), 2) if window else None,
                    disabled_by_controller=disabled,
                    disabled_for=self.disabled_for.get(name) if disabled else None,
                    answering=self.answering(name),
                    disabled_by_operator=name in self.held,
                    disabled_for_seconds=(
                        round(self.disabled_until[name] - self.clock(), 1)
                        if disabled
                        else None
                    ),
                )
            )
        return result
