"""Chaos runs: start a simulated fault for a set time and measure the recovery.

A run wraps `Gateway.set_fault` with a timer and a record. It keeps its own
timeline of events, on one clock, instead of reading history back, because
history misses two things the measurements need: a model that crosses the
failure threshold while the controller keeps it as the last backend, and
requests that end in a 503. See docs/CHAOS_SCREEN.md for the definitions.

Runs live in gateway memory (the last 20) and are lost on a restart. One run at
a time; every run ends on its own, clearing every simulated fault.
"""

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import count

from loguru import logger

from app_assignment_1.schemas import (
    BackendName,
    ChaosOverview,
    ChaosScenario,
    FaultRequest,
    FaultRun,
    Intervention,
    RunEvent,
    RunEventKind,
    RunSettings,
)

SMALL: BackendName = "qwen3-1.7b"
LARGE: BackendName = "qwen3-4b"
RECENT_RUNS = 20
# Interventions that take a model out, as opposed to log lines.
ACTIONS = ("disabled", "rolled_back")


@dataclass(frozen=True)
class Scenario:
    """A fault a run starts. `faults` are (model, kind, rate) triples."""

    id: str
    ref: str
    title: str
    expected: str
    faults: tuple[tuple[BackendName, str, float], ...]
    needs_baseline: bool = False

    @property
    def faulted_models(self) -> list[BackendName]:
        """The models this scenario breaks, without repeats."""
        return list(dict.fromkeys(model for model, _, _ in self.faults))


# From docs/CHAOS_SCENARIOS.md, by the same ids. Only faults the mocks can set.
CATALOG: tuple[Scenario, ...] = (
    Scenario(
        "no_fault",
        "A1",
        "No fault (baseline)",
        "Nothing is injected. Any intervention is a false one.",
        (),
    ),
    Scenario(
        "small_outage",
        "B1",
        "Small model down",
        "Calls to the 1.7B fail and fall back to the 4B; after about 5 failed"
        " calls the controller disables the 1.7B. Customers see no apology.",
        ((SMALL, "outage", 1),),
    ),
    Scenario(
        "small_bad_format",
        "B2",
        "Small model malformed",
        "The 1.7B's replies fail the format check, so customers see the apology"
        " until the controller disables it after about 5 calls.",
        ((SMALL, "bad_format", 1),),
    ),
    Scenario(
        "small_label_swap",
        "B3",
        "Small model wrong intents",
        "Replies are well formed but name the wrong intent. Only the semantic"
        " monitor sees it (needs a baseline, and actions on to disable).",
        ((SMALL, "label_swap", 1),),
        needs_baseline=True,
    ),
    Scenario(
        "large_outage",
        "B4",
        "Large model down",
        "Like the small outage the other way round: complex messages fall back"
        " to the 1.7B and the controller disables the 4B.",
        ((LARGE, "outage", 1),),
    ),
    Scenario(
        "large_bad_format",
        "B5",
        "Large model malformed",
        "Like the small model's bad format, on the 4B and complex messages.",
        ((LARGE, "bad_format", 1),),
    ),
    Scenario(
        "small_partial",
        "C2",
        "Small model 30% malformed",
        "Below the 50% threshold: usually no action, but a run can trip it."
        " Shows what the monitor misses.",
        ((SMALL, "bad_format", 0.3),),
    ),
    Scenario(
        "both_down",
        "D1",
        "Both models down",
        "Every request gets a 503. The first model to trip is disabled and the"
        " other is kept as the last one; recovery stays blank.",
        ((SMALL, "outage", 1), (LARGE, "outage", 1)),
    ),
    Scenario(
        "both_malformed",
        "D2",
        "Both models malformed",
        "No 503s, but every reply is the apology. One model is disabled, the"
        " other kept; recovery stays blank.",
        ((SMALL, "bad_format", 1), (LARGE, "bad_format", 1)),
    ),
)


class RunError(Exception):
    """A run could not start."""


class RunActive(RunError):
    """A run is already active."""


class UnknownScenario(RunError):
    """No scenario has that id."""


class ScenarioUnavailable(RunError):
    """The scenario cannot run on this gateway; the message says why."""


class NoActiveRun(Exception):
    """There is no run to stop."""


@dataclass
class _Run:
    """The live record of one run."""

    id: str
    scenario: Scenario
    started: float
    started_at: datetime
    duration: float
    faulted: list[BackendName]
    starting_disabled: list[BackendName]
    settings: RunSettings
    events: list[RunEvent] = field(default_factory=list)
    ended: float | None = None
    end_reason: str | None = None
    replies: int = 0
    format_failed: int = 0
    unavailable: int = 0
    detection: float | None = None
    intervention: float | None = None
    recovery: float | None = None
    false_interventions: int = 0
    semantic: dict[str, str] = field(default_factory=dict)


class ChaosRuns:
    """Starts, times and measures chaos runs. The gateway feeds it through
    the hooks below; each does nothing while no run is active."""

    def __init__(
        self,
        clock: Callable[[], float],
        set_fault: Callable[[FaultRequest], object],
        clear: Callable[[], None],
        settings: Callable[[], RunSettings],
        disabled: Callable[[], list[BackendName]],
        mocked: Callable[[], bool],
        jev_mocked: Callable[[], bool] = lambda: True,
    ):
        """Take the gateway's clock and the few things a run needs from it."""
        self.clock = clock
        self._set_fault = set_fault
        self._clear = clear
        self._settings = settings
        self._disabled = disabled
        self._mocked = mocked
        self._jev_mocked = jev_mocked
        self.active: _Run | None = None
        self.finished: deque[FaultRun] = deque(maxlen=RECENT_RUNS)
        self._ids = count(1)
        self._timer: asyncio.Task[None] | None = None

    # ----- the scenarios -----

    def scenarios(self) -> list[ChaosScenario]:
        """The scenario list, each marked available or not on this gateway."""
        result = []
        baseline = self._settings().semantic_baseline
        for item in CATALOG:
            reason = None
            if not self._mocked():
                reason = "Faults need the mock Qwen models."
            elif item.needs_baseline and not self._jev_mocked():
                # The semantic monitor only scores when Jev and the model are
                # both mocks or both real, and the models here are mocks.
                reason = "Needs the mock Jev, so the semantic monitor can score."
            elif item.needs_baseline and baseline is None:
                reason = (
                    "Needs a semantic baseline"
                    " (APP_SEMANTIC_BASELINE_DISAGREEMENT_RATE)."
                )
            result.append(
                ChaosScenario(
                    id=item.id,
                    ref=item.ref,
                    title=item.title,
                    expected=item.expected,
                    faulted_models=item.faulted_models,
                    available=reason is None,
                    unavailable_reason=reason,
                )
            )
        return result

    def overview(self) -> ChaosOverview:
        """Everything the screen needs in one read."""
        return ChaosOverview(
            scenarios=self.scenarios(),
            active=self._snapshot(self.active) if self.active else None,
            runs=list(reversed(self.finished)),
        )

    # ----- start and stop -----

    def start(self, scenario_id: str, duration: float) -> FaultRun:
        """Clear any fault, set the scenario's, and start the timer."""
        if self.active is not None:
            raise RunActive(self.active.id)
        scenario = next((s for s in CATALOG if s.id == scenario_id), None)
        if scenario is None:
            raise UnknownScenario(scenario_id)
        listed = next(s for s in self.scenarios() if s.id == scenario_id)
        if not listed.available:
            raise ScenarioUnavailable(listed.unavailable_reason or "unavailable")
        self._clear()
        for model, fault, rate in scenario.faults:
            self._set_fault(FaultRequest(model=model, fault=fault, rate=rate))  # type: ignore[arg-type]
        run = _Run(
            id=f"run-{next(self._ids):04d}",
            scenario=scenario,
            started=self.clock(),
            started_at=datetime.now(UTC),
            duration=duration,
            faulted=scenario.faulted_models,
            starting_disabled=self._disabled(),
            settings=self._settings(),
        )
        self.active = run
        self._add(run, "fault_started", None, scenario.title)
        self._timer = asyncio.get_running_loop().create_task(
            self._expire(run, duration)
        )
        logger.info("Chaos run {} started: {}", run.id, scenario.id)
        return self._snapshot(run)

    def stop(self) -> FaultRun:
        """End the active run now."""
        if self.active is None:
            raise NoActiveRun
        return self._end(self.active, "stopped")

    async def _expire(self, run: _Run, duration: float) -> None:
        """End the run after its duration, unless it was stopped first."""
        await asyncio.sleep(duration)
        if self.active is run:
            self._end(run, "duration")

    def _end(self, run: _Run, reason: str) -> FaultRun:
        """Clear every fault and move the run to the finished list."""
        self._clear()
        run.ended = self.clock()
        run.end_reason = reason
        self._add(run, "fault_ended", None, reason)
        self.active = None
        timer, self._timer = self._timer, None
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()
        snapshot = self._snapshot(run)
        self.finished.append(snapshot)
        logger.info("Chaos run {} ended: {}", run.id, reason)
        return snapshot

    # ----- hooks the gateway calls -----

    def unhealthy(self, model: BackendName, reason: str) -> None:
        """The monitor has a model over its failure threshold. The first one on
        a faulted model is the run's detection, whether or not the controller
        then acts."""
        run = self.active
        if run is None:
            return
        seen = any(e.kind == "unhealthy" and e.model == model for e in run.events)
        if seen:
            return
        event = self._add(run, "unhealthy", model, reason)
        if model in run.faulted and run.detection is None:
            run.detection = event.seconds

    def semantic_status(self, model: BackendName, status: str) -> None:
        """A model's semantic status, after each scored reply. Changes are
        recorded; only a change to `above_baseline` counts as detection."""
        run = self.active
        if run is None or run.semantic.get(model) == status:
            return
        run.semantic[model] = status
        event = self._add(run, "semantic_status", model, status)
        if (
            status == "above_baseline"
            and model in run.faulted
            and run.detection is None
        ):
            run.detection = event.seconds

    def intervention(self, item: Intervention) -> None:
        """A controller action. A disable or rollback of a faulted model is the
        run's intervention time; of any other model, a false intervention."""
        run = self.active
        if run is None:
            return
        event = self._add(
            run, "intervention", item.backend, f"{item.action}: {item.reason}"
        )
        if item.action not in ACTIONS:
            return
        if item.backend in run.faulted:
            if run.intervention is None:
                run.intervention = event.seconds
        else:
            run.false_interventions += 1

    def reply(self, model: BackendName, passed: bool) -> None:
        """A reply the customer got. "Customers served again" is the first
        passing reply from a model that is not faulted, counting only replies
        after the controller has taken a faulted model out: before that, the
        faulted model is still serving and a reply from the other model says
        nothing about recovery. It is not the doc's "back after the clear"."""
        run = self.active
        if run is None:
            return
        run.replies += 1
        if not passed:
            run.format_failed += 1
        if (
            passed
            and run.recovery is None
            and run.detection is not None
            and run.intervention is not None
            and model not in run.faulted
        ):
            run.recovery = self._add(
                run, "recovered", model, "first passing reply after the intervention"
            ).seconds

    def unavailable_reply(self) -> None:
        """A request ended in a 503. These leave no saved request, so the run
        counts them here."""
        if self.active is not None:
            self.active.unavailable += 1

    # ----- records -----

    def _add(
        self, run: _Run, kind: RunEventKind, model: BackendName | None, detail: str
    ) -> RunEvent:
        """Add an event stamped from the run's clock."""
        seconds = max(0.0, self.clock() - run.started)
        event = RunEvent(
            at=run.started_at + timedelta(seconds=seconds),
            seconds=round(seconds, 2),
            kind=kind,
            model=model,
            detail=detail,
        )
        run.events.append(event)
        return event

    def _snapshot(self, run: _Run) -> FaultRun:
        """The API form of a run, live or finished."""
        ended = run.ended is not None
        return FaultRun(
            id=run.id,
            scenario=run.scenario.id,
            state="ended" if ended else "active",
            started_at=run.started_at,
            ended_at=(
                run.started_at + timedelta(seconds=run.ended - run.started)
                if run.ended is not None
                else None
            ),
            duration_seconds=run.duration,
            end_reason=run.end_reason,  # type: ignore[arg-type]
            faulted_models=run.faulted,
            starting_disabled=run.starting_disabled,
            settings=run.settings,
            events=list(run.events),
            replies=run.replies,
            format_failed=run.format_failed,
            unavailable=run.unavailable,
            failed_replies=run.format_failed + run.unavailable,
            detection_seconds=run.detection,
            intervention_seconds=run.intervention,
            recovery_seconds=run.recovery,
            false_interventions=run.false_interventions,
        )
