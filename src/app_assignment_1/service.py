"""Gateway flow; requests, their Jev assessments and interventions go to a Store."""

import asyncio
import re
import time
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import perf_counter
from typing import Any, Literal
from uuid import UUID, uuid4

from loguru import logger
from pydantic import TypeAdapter, ValidationError

from app_assignment_1.backends import Backend, MockBackend
from app_assignment_1.breaker import CircuitBreaker
from app_assignment_1.config import Settings, settings_version
from app_assignment_1.intents import load_intents
from app_assignment_1.labels import UNKNOWN, load_labels
from app_assignment_1.logs import add_tokens
from app_assignment_1.metrics import GatewayMetrics
from app_assignment_1.monitor import RESTORE_ACTIONS, SEMANTIC_REASON, Controller
from app_assignment_1.no_match import no_match_reply
from app_assignment_1.records import JevAssessment, ReplyCheck, check_call
from app_assignment_1.release import (
    CanaryGuard,
    Release,
    ReleaseChange,
    ReleaseSource,
    VersionConfig,
    load_versions,
    pick_version,
)
from app_assignment_1.releases import Releases, load_catalog
from app_assignment_1.router import (
    JevAnswer,
    JevResult,
    MockJevRouter,
    ReplyCheckResult,
    Router,
    RuleRouter,
)
from app_assignment_1.schemas import (
    KEPT_REASON_MARKER,
    BackendConfig,
    BackendErrorCode,
    BackendName,
    BackendReply,
    ChatResponse,
    FaultRequest,
    JevFaultConfig,
    JevFaultRequest,
    JevUsage,
    ModelRelease,
    ModelUsage,
    PolicyCard,
    ReleaseEvent,
    ReplyCheckUsage,
    RoutingDecision,
    Trace,
)
from app_assignment_1.semantic import SemanticMonitor, score
from app_assignment_1.store import MemoryStore, RevisionTaken, Store
from app_assignment_1.vllm import BackendCallError, BackendOutputError

# Called as a request moves on: (stage, details). See Gateway.chat.
ProgressCallback = Callable[[str, dict[str, Any]], None]
QUESTIONS: tuple[Literal["route", "intent"], ...] = ("route", "intent")
MAX_REPLY_LENGTH = 4000
# Release changes read at startup to find each model's last deploy or rollback.
# Enough of the intervention log to find each model's last disable and
# re-enable when restoring after a restart.
# For a recognized intent that has no policy card. The backend sends an empty
# reply for these; the gateway never shows generated text for them.
UNCARDED_REPLY = (
    "I recognized your banking question, but this demo does not cover that "
    "topic yet, so I can't give policy details. This is a fictional bank demo."
)


def check_reply(reply: str) -> list[str]:
    """Return the problems found in a reply, from metrics.TEXT_PROBLEMS."""
    errors = []
    if not reply.strip():
        errors.append("empty_reply")
    if len(reply) > MAX_REPLY_LENGTH:
        errors.append("reply_too_long")
    if re.search(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", reply):
        errors.append("unfilled_placeholder")
    return errors


class BackendUnavailable(Exception):
    """No configured backend is available or able to answer."""


class CanaryNotSaved(Exception):
    """The store did not save a release change, so it was not applied."""


class CanaryOutcomeUnknown(Exception):
    """A release save failed and the store could not be read to check it. The
    change may have been saved; the gateway reloads on the next chance."""


class DeadlineExceeded(BackendUnavailable):
    """The request deadline cut short the alternate backend's attempt."""


class LastUsableBackend(Exception):
    """An operator asked to disable the only backend still answering."""


class NotAMock(Exception):
    """A fault was asked for on a backend that is not a mock."""


def backend_error_code(exc: Exception) -> BackendErrorCode:
    """Name a failed backend call. TimeoutError covers the vLLM client's
    BackendTimeoutError and the gateway's own per-attempt budget."""
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, BackendCallError | ConnectionError):
        return "call_failed"
    if isinstance(exc, BackendOutputError | ValidationError):
        return "invalid_output"
    return "other"


class ReleaseNotSaved(Exception):
    """An operator's release change could not be saved, so it was not made."""


class ReleaseSaveUnknown(Exception):
    """The save failed and could not be read back. The change was not made;
    the release the model kept waits to be saved as a newer change. Until
    that save works, a restart may serve the change."""


class ReleasesNotLoaded(Exception):
    """The saved releases could not be read, so the next revision is unknown
    and no release change can be made yet."""


# How often an operator change is planned again when the controller changes
# the same model during its save.
MAX_RELEASE_REPLANS = 5


def _jev_error_type(exc: Exception) -> str:
    """A short code for a failed Jev call. Never the exception's message."""
    if isinstance(exc, TimeoutError):
        return "timeout"
    code = getattr(exc, "error_type", None)
    if isinstance(code, str) and code:
        return code
    if isinstance(exc, ValidationError):
        return "invalid_result"
    return "router_error"


def _agreement(first: str | None, second: str | None) -> str:
    if first is None or second is None:
        return "no_signal"
    return "agree" if first == second else "disagree"


def _assessment(
    call: dict[str, Any],
    question: Literal["route", "intent"],
    answer: JevAnswer,
    option_order: list[str] | None = None,
) -> JevAssessment:
    if answer.error_type is not None:
        return JevAssessment(
            **call,
            question=question,
            status="error",
            error_type=answer.error_type,
            option_order=option_order,
        )
    return JevAssessment(
        **call,
        question=question,
        status="ok",
        choice=answer.choice,
        confidence=answer.confidence,
        probabilities=answer.probabilities,
        option_order=option_order,
    )


@dataclass
class PendingCheck:
    """What the second Jev call needs. Lives in memory only until the call
    ends: the message and reply are never stored."""

    request_id: UUID
    message: str
    reply: str
    first: JevResult | None
    format_failed: bool
    # Set once the request's own save has finished, and whether it worked: a
    # check is saved only after its request, and never without it.
    saved: asyncio.Event = field(default_factory=asyncio.Event)
    request_saved: bool = False


@dataclass
class _Shaped:
    """A checked reply: what the customer gets, and why the check failed."""

    intent: str
    reply: str
    facts: list[str]
    format_errors: list[str]
    uncarded: bool


class Gateway:
    def __init__(
        self,
        settings: Settings,
        router: Router,
        backends: Sequence[Backend] | None = None,
        clock: Callable[[], float] = time.monotonic,
        store: Store | None = None,
    ):
        if settings.provider_mode == "real" and (
            backends is None or any(getattr(b, "mocked", True) for b in backends)
        ):
            # create_app builds the vLLM backends (real_backends.py).
            raise ValueError("APP_PROVIDER_MODE=real needs the real vLLM backends")
        self.router = router
        # Test doubles may leave these out; both real routers set them.
        self.jev_mocked: bool = getattr(router, "mocked", True)
        self.jev_option_set_version: str = getattr(
            router, "option_set_version", "unspecified"
        )
        self.jev_breaker = CircuitBreaker(
            settings.jev_breaker_failures, settings.jev_breaker_cooldown_seconds, clock
        )
        self.rule_router = RuleRouter(settings.rule_router_complex_min_words)
        self.request_deadline = settings.request_deadline_seconds
        self.alternate_reserve = settings.alternate_reserve_seconds
        self.escalation_enabled = settings.escalation_enabled
        self.escalation_threshold = settings.escalation_threshold
        self.jev_timeout = settings.jev_timeout_seconds
        self.attempt_timeout = settings.attempt_timeout_seconds
        self.jev_input_price = settings.jev_input_price_per_million_usd
        # Answered Jev calls and their tokens since start; see jev_usage().
        self.jev_answered_calls = 0
        self.jev_input_tokens = 0
        self.jev_output_tokens = 0
        # The second Jev call (reply check); see config.jev_reply_check_enabled.
        self.reply_check_enabled = settings.jev_reply_check_enabled
        if self.reply_check_enabled and not hasattr(router, "check_reply"):
            raise ValueError("APP_JEV_REPLY_CHECK_ENABLED needs a router that checks")
        self.reply_check_timeout = settings.jev_reply_check_timeout_seconds
        self.reply_check_max = settings.jev_reply_check_max_in_flight
        self.reply_check_answered = 0
        self.reply_check_input_tokens = 0
        self.reply_check_output_tokens = 0
        self.pending_checks: set[asyncio.Task[None]] = set()
        self.store = store or MemoryStore(settings.request_store_limit)
        # Each store write waits at most this long, so a database outage
        # delays a reply by seconds, not by the pool's 30-second default.
        self.store_timeout = settings.store_timeout_seconds
        self.save_lock = asyncio.Lock()
        self.sample_lock = asyncio.Lock()
        # Request saves still running after their request was cancelled. The
        # event loop keeps only weak references to tasks, so these keep them.
        self.pending_saves: set[asyncio.Task[None]] = set()
        intents = load_intents(settings.intents_path)
        self.cards = TypeAdapter(dict[str, PolicyCard]).validate_json(
            settings.policy_cards_path.read_text()
        )
        if set(self.cards) != {item.intent for item in intents}:
            raise ValueError("Policy cards must match the configured intents exactly")
        self.labels = load_labels(settings.labels_path)
        if not set(self.cards) <= self.labels.names:
            raise ValueError("Every intent with a policy card must be a label")
        # One backend pair per config version (release.py).
        self.version_backends: dict[str, list[Backend]] = {}
        if backends is None:
            self.versions = load_versions(settings.versions_path)
            for version in self.versions:
                path = version.backends_path or settings.backends_path
                configs = TypeAdapter(list[BackendConfig]).validate_json(
                    path.read_text()
                )
                self.version_backends[version.id] = [
                    MockBackend(c, intents, self.cards) for c in configs
                ]
        else:
            # Backends passed in (tests) are the only version.
            self.versions = [
                VersionConfig(
                    id=settings.stable_version,
                    description="Backends passed to the gateway.",
                )
            ]
            self.version_backends[settings.stable_version] = list(backends)
        expected = {("standard", "qwen3-1.7b"), ("complex", "qwen3-4b")}
        for pair in self.version_backends.values():
            if (
                len(pair) != 2
                or {(b.config.route, b.config.name) for b in pair} != expected
            ):
                raise ValueError(
                    "Configure exactly one standard 1.7b and one complex 4b backend"
                )
        # Usage, the monitor and the controller count per model name, so they
        # only see stable traffic: canary requests are left out (see
        # `canary_guard`). A bad canary cannot disable or roll back the model
        # that stable traffic depends on. Every version has the same two model
        # names (checked above).
        pair = next(iter(self.version_backends.values()))
        self.usage = {
            b.config.name: ModelUsage(
                name=b.config.name, attempted_calls=0, completed_calls=0, failed_calls=0
            )
            for b in pair
        }
        self.controller = Controller((b.config.name for b in pair), settings, clock)
        self.release = self.check_release(
            ReleaseChange(
                stable=settings.stable_version,
                canary=settings.canary_version,
                canary_percent=settings.canary_percent,
                reason="Initial release from settings",
            )
        )
        self.semantic = SemanticMonitor(
            (b.config.name for b in self.backends), settings
        )
        self.settings = settings
        self.settings_version = self._settings_version()
        if settings.semantic_actions_enabled:
            # A re-enabled model starts both windows again, or one old run of
            # disagreements would disable it on its next reply. With actions
            # off, the semantic report keeps its window across a cooldown.
            self.controller.on_reenable.append(self.semantic.reset)
        self.releases = Releases(
            self.backends,
            load_catalog(settings.releases_path),
            self.controller.watch_samples,
        )
        self.controller.roll_back = self.releases.roll_back
        self.controller.on_watched.append(self.releases.watched)
        self.controller.on_confirm.append(self.releases.confirm)
        self.releases.on_change.append(self._release_changed)
        # One operator release change at a time. The chat path never takes it.
        self.release_lock = asyncio.Lock()
        # Whether the saved releases have been read. Until then the revision
        # counter is unknown, so operator release changes are refused.
        self.releases_loaded = False
        self.release_source: ReleaseSource = "settings"
        self.canary_lock = asyncio.Lock()
        # The canary's own failure window. When it trips, only the canary is
        # rolled back; the controller never sees these requests.
        self.canary_guard = CanaryGuard(
            settings.monitor_window,
            settings.monitor_min_samples,
            settings.monitor_failure_threshold,
        )

        self.metrics = GatewayMetrics(self)
        self.controller.on_detect.append(
            lambda name, reason, seconds: self.metrics.fault_detection.labels(
                name, reason
            ).observe(seconds)
        )

    @property
    def backends(self) -> list[Backend]:
        """The stable version's backends: what /v1/health reports."""
        return self.version_backends[self.release.stable]

    def check_versions(self, change: ReleaseChange) -> None:
        """Raise ValueError if the change names a version not configured."""
        for version in (change.stable, change.canary):
            if version is not None and version not in self.version_backends:
                raise ValueError(f"Unknown version: {version}")

    def check_release(self, change: ReleaseChange) -> Release:
        """A release for `change`, in effect from now."""
        self.check_versions(change)
        return Release(**change.model_dump(), changed_at=datetime.now(UTC))

    async def _latest_saved_release(self) -> list[Release]:
        return await asyncio.wait_for(self.store.recent_releases(1), self.store_timeout)

    async def load_release(self) -> None:
        """Use the store's latest release, if it has one this gateway can run.

        Call after the store is open. If the store cannot be read, the release
        from settings stays in effect and `release_source` says so, so the
        operator can see that a saved release (a rollback, say) may be
        waiting. `ensure_release_loaded` retries.
        """
        try:
            saved = await self._latest_saved_release()
        except Exception as exc:
            logger.warning("Could not load the release ({})", type(exc).__name__)
            self.release_source = "settings_store_unreadable"
            return
        if not saved:
            self.release_source = "settings"
            return
        try:
            self.check_versions(saved[0])
        except ValueError:
            logger.warning(
                "The saved release names a version that is not configured; "
                "using the release from settings"
            )
            self.release_source = "settings"
            return
        self.release = saved[0]
        self.release_source = "store"

    async def ensure_release_loaded(self) -> None:
        """Retry the load if the store could not be read before."""
        if self.release_source != "settings_store_unreadable":
            return
        async with self.canary_lock:
            if self.release_source == "settings_store_unreadable":
                await self.load_release()

    async def set_release(self, change: ReleaseChange) -> Release:
        """Save a release change, then apply it. A change that is not saved
        is not applied, so a restart cannot undo it silently.

        A failed save may still have been committed (a timeout after the
        database wrote the row), so the latest saved release is read back
        before reporting failure.

        A cancel, such as a client disconnect, waits for the save and the
        apply to finish, then passes on. Otherwise a cancel after the store
        wrote the row would leave this gateway on the old release while a
        restart loads the new one.
        """
        async with self.canary_lock:
            return await self._set_release_locked(change)

    async def _set_release_locked(self, change: ReleaseChange) -> Release:
        """set_release, for a caller that holds canary_lock."""
        # Stamped inside the lock, so saved order matches changed_at.
        release = self.check_release(change)
        await self._finish(self._save_and_apply(release), hold=True)
        return release

    async def _save_and_apply(self, release: Release) -> None:
        try:
            await asyncio.wait_for(self.store.save_release(release), self.store_timeout)
        except Exception as exc:
            logger.warning("Could not save release ({})", type(exc).__name__)
            try:
                latest = await self._latest_saved_release()
            except Exception as read_exc:
                logger.warning(
                    "Could not check the release save ({})",
                    type(read_exc).__name__,
                )
                self.release_source = "settings_store_unreadable"
                raise CanaryOutcomeUnknown from None
            if latest != [release]:
                raise CanaryNotSaved from None
            logger.info("The release was saved despite the error")
        self.release = release
        self.release_source = "store"
        self.canary_guard.reset()
        logger.info(
            "Release changed: stable {}, canary {} at {}%",
            release.stable,
            release.canary,
            release.canary_percent,
        )

    def _release_changed(self, event: ReleaseEvent) -> None:
        """A model now serves another version: its monitor windows describe
        the old one, so both start again. A deploy starts the watch."""
        if event.action == "confirmed":
            return
        if event.action == "deployed":
            self.controller.watch(event.backend)
        else:
            self.controller.unwatch(event.backend)
        self.semantic.reset(event.backend)

    def jev_usage(self) -> JevUsage:
        cost = (
            None
            if self.jev_input_price is None
            else self.jev_input_tokens * self.jev_input_price / 1_000_000
        )
        return JevUsage(
            mocked=self.jev_mocked,
            answered_calls=self.jev_answered_calls,
            input_tokens=self.jev_input_tokens,
            output_tokens=self.jev_output_tokens,
            estimated_cost_usd=cost,
        )

    def reply_check_usage(self) -> ReplyCheckUsage:
        cost = (
            None
            if self.jev_input_price is None
            else self.reply_check_input_tokens * self.jev_input_price / 1_000_000
        )
        return ReplyCheckUsage(
            enabled=self.reply_check_enabled,
            answered_calls=self.reply_check_answered,
            input_tokens=self.reply_check_input_tokens,
            output_tokens=self.reply_check_output_tokens,
            estimated_cost_usd=cost,
        )

    def usable(self, backend: Backend) -> bool:
        """Configured available and not disabled by the controller."""
        return backend.config.available and not self.controller.is_disabled(
            backend.config.name
        )

    def _semantic_reason(self, name: BackendName) -> str | None:
        """Why the controller should act on this model, or None if it is not
        above the baseline."""
        status = self.semantic.status(name)
        baseline = self.semantic.rules.baseline_disagreement_rate
        if status.status != "above_baseline" or baseline is None:
            return None
        scored = status.agreements + status.disagreements
        return (
            f"{SEMANTIC_REASON} on {status.disagreement_rate:.0%} of last "
            f"{scored} scored replies (baseline {baseline:.0%})"
        )

    def others_usable(self, backend: Backend) -> bool:
        return any(self.usable(b) for b in self.backends if b is not backend)

    def others_answering(self, backend: Backend) -> bool:
        """For a semantic disable: another model is usable and has answered
        recently without failing. "Usable" alone is not enough: a model that
        fails every call stays usable until its failure window fills, and
        disabling the only model that answers would turn wrong-but-valid
        replies into 503s."""
        return any(
            self.usable(b) and self.controller.answering(b.config.name)
            for b in self.backends
            if b is not backend
        )

    def backend(self, name: BackendName) -> Backend:
        return next(b for b in self.backends if b.config.name == name)

    def operator_disable(self, name: BackendName, reason: str) -> None:
        """Hold a model disabled until operator_enable. Like the controller, it
        never disables the last usable model."""
        if not self.others_usable(self.backend(name)):
            raise LastUsableBackend(name)
        self.controller.operator_disable(name, reason)

    def operator_enable(self, name: BackendName, reason: str) -> None:
        self.controller.operator_enable(name, reason)

    def _settings_version(self) -> str:
        """The models' live config stands in for backends.json, so a fault
        set through /v1/faults gives later requests a new ID."""
        s = self.settings
        return settings_version(
            s,
            (s.intents_path, s.labels_path, s.policy_cards_path),
            [b.config.model_dump(mode="json") for b in self.backends],
        )

    def set_fault(self, request: FaultRequest) -> BackendConfig:
        """Change a mock model's simulated fault rates while it runs."""
        backend = self.backend(request.model)
        if not isinstance(backend, MockBackend):
            raise NotAMock(request.model)
        config = backend.config
        if request.fault == "none":
            config.error_rate = config.fault_rate = config.label_swap_rate = 0
            config.hang_rate = 0
            config.slow_rate = config.slow_seconds = config.bad_prompt_rate = 0
        elif request.fault == "outage":
            config.error_rate = request.rate
        elif request.fault == "bad_format":
            config.fault_rate = request.rate
        elif request.fault == "hang":
            config.hang_rate = request.rate
        elif request.fault == "label_swap":
            config.label_swap_rate = request.rate
        elif request.fault == "slow":
            assert request.seconds is not None  # FaultRequest requires it
            config.slow_rate, config.slow_seconds = request.rate, request.seconds
        else:
            config.bad_prompt_rate = request.rate
        self.settings_version = self._settings_version()
        logger.info(
            "Operator set fault {}={} on {}", request.fault, request.rate, request.model
        )
        return config

    async def deploy_release(
        self, name: BackendName, version: str, reason: str
    ) -> ModelRelease:
        """Deploy a version to a model and start watching it. Raises
        UnknownVersion, AlreadyServing, ReleaseNotSaved or ReleaseSaveUnknown."""
        await self._operator_change(
            name, lambda: self.releases.plan_deploy(name, version, reason)
        )
        return self.releases.state[name].model_copy()

    async def rollback_release(self, name: BackendName, reason: str) -> ModelRelease:
        """Put a model back on its rollback target. Raises NoRollbackTarget,
        ReleaseNotSaved or ReleaseSaveUnknown."""
        await self._operator_change(
            name, lambda: self.releases.plan_rollback(name, reason, "operator")
        )
        return self.releases.state[name].model_copy()

    async def _operator_change(
        self, name: BackendName, plan: Callable[[], ReleaseEvent]
    ) -> None:
        """One operator change at a time (release_lock). Only operators take
        that lock: chats never wait for an operator's store write."""
        async with self.release_lock:
            if not self.releases_loaded:
                # The startup read failed: try it again now, since a change
                # numbered without it could reuse a saved revision.
                await self.restore_releases()
                if not self.releases_loaded:
                    raise ReleasesNotLoaded
            # A cancel, such as a client disconnect, waits for the whole
            # change, so a saved change is never left unapplied.
            await self._finish(self._plan_save_apply(name, plan), hold=True)

    async def _plan_save_apply(
        self, name: BackendName, plan: Callable[[], ReleaseEvent]
    ) -> None:
        """Plan, save, then apply, so the operator's answer, the running
        gateway and a restart agree.

        Every change carries a revision, taken when it is planned, and a
        restart loads the highest saved one per model. The save is the only
        await. If the controller rolls back or confirms the model meanwhile,
        its event gets the higher revision, so the stale operator event can
        never win a restart; the change is planned again on the new state, with
        a newer revision, and saved again. Each controller change ends a watch,
        so this repeats at most a few times."""
        for _ in range(MAX_RELEASE_REPLANS):
            event = plan()
            before = self.releases.state[name]
            await self._save_release_change(event)
            if self.releases.state[name] is before:
                self.releases.apply(event)
                logger.info(
                    "Operator {} {}: now {}",
                    event.action.replace("_", " "),
                    name,
                    event.version,
                )
                return
        logger.warning("Release change for {} kept racing the controller", name)
        raise ReleaseNotSaved

    async def _save_release_change(self, event: ReleaseEvent) -> None:
        """Save one operator change. It does not take save_lock, so chats and
        their saves never wait for it; revisions, not write order, decide what
        a restart loads.

        A write that fails or times out may have been saved anyway. It is read
        back: if the store has it, the change goes ahead. Otherwise the change
        is not made, and the release the model kept is queued as a newer
        change, so even a write that lands late can't win a restart. Raises
        ReleaseNotSaved, or ReleaseSaveUnknown if the read-back fails too.

        A different change already saved under the same revision, such as one
        from another gateway on the same store, is a conflict: the change is
        not made, and the counter moves past the saved revisions."""
        try:
            await asyncio.wait_for(
                self.store.save_release_events([event]), self.store_timeout
            )
            return
        except RevisionTaken:
            logger.warning(
                "Release revision {} of {} is already taken",
                event.revision,
                event.backend,
            )
            await self._skip_saved_revisions()
            raise ReleaseNotSaved from None
        except Exception as exc:
            logger.warning("Could not save release change ({})", type(exc).__name__)
        try:
            latest = await asyncio.wait_for(
                self.store.latest_release_events(), self.store_timeout
            )
        except Exception as exc:
            logger.warning(
                "Could not read the release change back ({})", type(exc).__name__
            )
            self._keep_release(event)
            raise ReleaseSaveUnknown from None
        if event in latest:
            logger.info("Release change was saved despite the error")
            return
        self._keep_release(event)
        raise ReleaseNotSaved

    def _keep_release(self, event: ReleaseEvent) -> None:
        current = self.releases.state[event.backend].version
        self.releases.kept(
            event.backend,
            f"change to {event.version} {KEPT_REASON_MARKER}; kept {current}",
        )

    async def _skip_saved_revisions(self) -> None:
        """Move each model's revision counter past what the store holds."""
        try:
            latest = await asyncio.wait_for(
                self.store.latest_release_events(), self.store_timeout
            )
        except Exception as exc:
            logger.warning("Could not read releases ({})", type(exc).__name__)
            return
        for saved in latest:
            if saved.backend in self.releases.revision:
                self.releases.revision[saved.backend] = max(
                    self.releases.revision[saved.backend], saved.revision
                )

    async def restore_releases(self) -> None:
        """At startup: serve the release each model had before the restart. A
        store problem is logged, every model starts on base, and operator
        release changes are refused until a later read works."""
        try:
            latest = await asyncio.wait_for(
                self.store.latest_release_events(), self.store_timeout
            )
        except Exception as exc:
            logger.warning("Could not load releases ({})", type(exc).__name__)
            return
        self.releases.restore(latest)
        self.releases_loaded = True

    def set_jev_fault(self, request: JevFaultRequest) -> JevFaultConfig:
        """Change the mock Jev router's simulated faults while it runs."""
        router = self.router
        if not isinstance(router, MockJevRouter):
            raise NotAMock("jev")
        if request.fault == "none":
            faults = JevFaultConfig()
        elif request.fault == "outage":
            faults = router.faults.model_copy(update={"error_rate": request.rate})
        else:
            faults = router.faults.model_copy(
                update={"slow_rate": request.rate, "slow_seconds": request.seconds}
            )
        # Replaced, not changed in place, so a call in flight keeps its faults.
        router.faults = faults
        logger.info("Operator set Jev fault {}={}", request.fault, request.rate)
        return faults

    async def save_interventions(self) -> None:
        """Move the controller's new interventions, then the release changes
        it made, then the new monitor samples, to the store, in order."""
        await self._save_interventions()
        await self._save_release_events()
        await self._save_samples()

    async def _save_release_events(self) -> None:
        if not self.releases.unsaved:
            return
        async with self.save_lock:
            events, self.releases.unsaved = self.releases.unsaved, []
            if not events:
                return
            try:
                await asyncio.wait_for(
                    self.store.save_release_events(events), self.store_timeout
                )
            except RevisionTaken as exc:
                # The others were saved. Putting these back would fail forever.
                logger.warning(
                    "Dropped {} release change(s) whose revision was taken",
                    len(exc.events),
                )
            except Exception as exc:
                self.releases.unsaved = events + self.releases.unsaved
                logger.warning(
                    "Could not save release changes ({})", type(exc).__name__
                )

    async def _save_samples(self) -> None:
        """Save new window samples, one batch at a time so the store keeps
        their order. If the store fails they are dropped, not retried: the
        live windows are unaffected, and a later restart just rebuilds from
        fewer samples. A cancel, such as a /v1/health call whose client left,
        keeps them for the next save, then passes on."""
        if not (self.controller.unsaved_samples or self.semantic.unsaved):
            return
        async with self.sample_lock:
            samples = self.controller.unsaved_samples + self.semantic.unsaved
            if not samples:
                return
            self.controller.unsaved_samples, self.semantic.unsaved = [], []
            samples.sort(key=lambda s: s.at)
            try:
                await asyncio.wait_for(
                    self.store.save_monitor_samples(samples), self.store_timeout
                )
            except BaseException as exc:
                if not isinstance(exc, Exception):
                    # Both lists are merged and sorted on the next save, so
                    # putting the batch back in one of them is enough.
                    self.controller.unsaved_samples = (
                        samples + self.controller.unsaved_samples
                    )
                    raise
                logger.warning(
                    "Could not save monitor samples ({})", type(exc).__name__
                )

    async def restore(self) -> None:
        """Rebuild the monitor windows and running cooldowns from the store,
        at startup, after `restore_releases`. A store problem is logged, and
        the windows start empty."""
        per_window = max(self.controller.window, self.semantic.rules.window)
        try:
            # Each model's newest reset and hold, however old, so a long run
            # of newer interventions on the other model can't hide them.
            interventions = await asyncio.wait_for(
                self.store.latest_interventions(RESTORE_ACTIONS),
                self.store_timeout,
            )
            samples = await asyncio.wait_for(
                self.store.recent_monitor_samples(per_window), self.store_timeout
            )
            resets = await self._release_resets()
        except Exception as exc:
            logger.warning("Could not restore monitor state ({})", type(exc).__name__)
            return
        cutoffs = self.controller.restore(
            interventions, samples, datetime.now(UTC), resets
        )
        # With actions off, a re-enable never resets the semantic window, but
        # a release change does (_release_changed).
        actions = self.semantic.rules.actions_enabled
        self.semantic.restore(samples, cutoffs if actions else resets)
        if samples or self.controller.disabled_until or self.controller.held:
            logger.info(
                "Restored {} monitor samples; {} model(s) still cooling down, "
                "{} held by an operator",
                len(samples),
                len(self.controller.disabled_until),
                len(self.controller.held),
            )

    async def _release_resets(self) -> dict[BackendName, datetime]:
        """When each model's windows were last cleared by a release change: a
        deploy or a rollback, not a confirmation. Samples from before it
        describe the version the model served then."""
        if not self.releases_loaded:
            return {}
        events = await asyncio.wait_for(
            self.store.latest_release_changes(), self.store_timeout
        )
        return {event.backend: event.at for event in events}

    async def _save_interventions(self) -> None:
        if not self.controller.unsaved:
            return
        # One save at a time: a failed batch goes back in front of newer ones,
        # so the store keeps the controller's order.
        async with self.save_lock:
            items, self.controller.unsaved = self.controller.unsaved, []
            if not items:
                return
            try:
                await asyncio.wait_for(
                    self.store.save_interventions(items), self.store_timeout
                )
            except BaseException as exc:
                # Keep them for the next attempt; the controller is unaffected.
                # A cancel, such as a /v1/health call whose client left, keeps
                # them too, then passes on. (Chat saves run in a shielded task
                # and are never cancelled here.)
                self.controller.unsaved = items + self.controller.unsaved
                if not isinstance(exc, Exception):
                    raise
                logger.warning("Could not save interventions ({})", type(exc).__name__)

    async def chat(
        self, message: str, progress: ProgressCallback | None = None
    ) -> ChatResponse:
        """Answer one message. `progress`, if given, is called with a stage
        name ("routing", then "generating" with the model's name) as the
        request moves on; the streaming route turns these into events."""
        # Counted until the reply is ready; saving it afterwards is not in flight.
        self.metrics.chat_in_flight.inc()
        try:
            response, jev, pending = await self._chat(message, progress)
        except BaseException:
            self.metrics.chat_in_flight.dec()
            # Interventions also happen on requests that end in a 503.
            await self._finish(self.save_interventions())
            raise
        self.metrics.chat_in_flight.dec()
        # Started before the saves, as its own task: the customer never waits
        # for it, and a cancelled request does not stop it.
        self._start_reply_check(pending)
        # By now the failure monitor and the metrics have counted this reply,
        # so a cancel must not stop the saves: the saved requests would no
        # longer match the counts, and the controller has already handed its
        # interventions over. Both saves run as one task, in order.
        try:
            await self._finish(self._save_all(response, jev, pending))
        finally:
            pending.saved.set()
        return response

    async def _save_all(
        self,
        response: ChatResponse,
        jev: Sequence[JevAssessment],
        pending: PendingCheck,
    ) -> None:
        await self.save_interventions()
        pending.request_saved = await self._save_request(response, jev)

    async def _finish(
        self, saving: Coroutine[Any, Any, None], hold: bool = False
    ) -> None:
        """Run a save as its own task. A cancel waits for it, then passes on.

        store_timeout bounds each store call, not the whole wait: a save can
        first queue on save_lock behind other intervention saves, so during a
        store outage the k-th queued request waits about k * store_timeout."""
        save = asyncio.create_task(saving)
        self.pending_saves.add(save)
        save.add_done_callback(self.pending_saves.discard)
        try:
            await asyncio.shield(save)
        except asyncio.CancelledError:
            # Normally a second cancel stops the wait; the save keeps running
            # in pending_saves. With `hold`, wait through every cancel: the
            # caller holds a lock that must not be released mid-save.
            while not save.done():
                try:
                    await asyncio.wait({save})
                except asyncio.CancelledError:
                    if not hold:
                        raise
            raise

    async def finish_saves(self) -> None:
        """At shutdown, before the store closes: wait for saves still running,
        such as those of requests the server cancelled, then save anything
        noticed since the last request (a /metrics scrape can see a re-enable)."""
        while self.pending_saves or self.pending_checks:
            await asyncio.wait(self.pending_saves | self.pending_checks)
        await self.save_interventions()

    async def _save_request(
        self, response: ChatResponse, jev: Sequence[JevAssessment]
    ) -> bool:
        try:
            # The Jev assessments are saved with their request or not at all, so
            # every saved assessment has a request to join to. A request that
            # ends in a 503 or is cancelled before its reply saves neither.
            await asyncio.wait_for(
                self.store.save_request(response, jev), self.store_timeout
            )
        except Exception as exc:
            # The customer still gets the reply; it just cannot be looked up later.
            logger.warning("Could not save request ({})", type(exc).__name__)
            return False
        return True

    def _start_reply_check(self, pending: PendingCheck) -> None:
        """Start the second Jev call as its own task, or count why not."""
        if not self.reply_check_enabled:
            return
        skipped = self.metrics.reply_check_skipped
        first = pending.first
        if first is None or (
            first.route.choice is None and first.intent.choice is None
        ):
            # No first answer to compare with, so a second call buys nothing.
            skipped.labels("no_first_answer").inc()
        elif pending.format_failed:
            # The customer got a fixed apology, not the model's reply.
            skipped.labels("format_fallback").inc()
        elif self.jev_breaker.state() != "closed":
            # Jev is struggling; the second call must not add load.
            skipped.labels("breaker_not_closed").inc()
        elif len(self.pending_checks) >= self.reply_check_max:
            skipped.labels("busy").inc()
        else:
            task = asyncio.create_task(self._run_reply_check(pending))
            self.pending_checks.add(task)
            task.add_done_callback(self.pending_checks.discard)

    async def _run_reply_check(self, pending: PendingCheck) -> None:
        """Ask Jev the same questions about the message and the reply, then
        compare with the first call. Never raises: a failure is a record and a
        metric, and does not touch the Jev circuit breaker."""
        call_id = uuid4()
        start = perf_counter()
        first = pending.first
        assert first is not None
        base: dict[str, Any] = {
            "request_id": pending.request_id,
            "call_id": call_id,
            "mocked": self.jev_mocked,
            "option_set_version": self.jev_option_set_version,
            "route_first": first.route.choice,
            "intent_first": first.intent.choice,
        }
        checker: Any = self.router
        try:
            result = ReplyCheckResult.model_validate(
                await asyncio.wait_for(
                    checker.check_reply(
                        pending.message,
                        pending.reply,
                        timeout=self.reply_check_timeout,
                    ),
                    self.reply_check_timeout,
                )
            )
        except Exception as exc:
            error_type = _jev_error_type(exc)
            timed_out = isinstance(exc, TimeoutError)
            logger.warning("Jev reply check failed ({})", error_type)
            elapsed = perf_counter() - start
            self.metrics.reply_check_latency.labels(
                "timeout" if timed_out else "error"
            ).observe(elapsed)
            record = self._reply_check_record(
                base,
                status="timeout" if timed_out else "error",
                error_type=error_type,
                elapsed=elapsed,
            )
        else:
            elapsed = perf_counter() - start
            self.metrics.reply_check_latency.labels("ok").observe(elapsed)
            self.reply_check_answered += 1
            self.reply_check_input_tokens += result.input_tokens
            self.reply_check_output_tokens += result.output_tokens
            for question in ("route", "intent"):
                self.metrics.reply_check_agreement.labels(
                    question,
                    _agreement(
                        getattr(first, question).choice,
                        getattr(result, question).choice,
                    ),
                ).inc()
            self.metrics.reply_check_fit.labels(result.fit.choice or "no_signal").inc()
            record = self._reply_check_record(
                base, status="ok", elapsed=elapsed, result=result
            )
        if record is None:
            return
        # Only after the request is saved, and only if it was: a saved check
        # has a request to join to, never the other way round.
        await pending.saved.wait()
        if not pending.request_saved:
            return
        try:
            await asyncio.wait_for(
                self.store.save_reply_check(record), self.store_timeout
            )
        except Exception as exc:
            logger.warning("Could not save reply check ({})", type(exc).__name__)

    def _reply_check_record(
        self,
        base: dict[str, Any],
        *,
        status: Literal["ok", "timeout", "error"],
        elapsed: float,
        error_type: str | None = None,
        result: ReplyCheckResult | None = None,
    ) -> ReplyCheck | None:
        fields: dict[str, Any] = {
            **base,
            "status": status,
            "finished_at": datetime.now(UTC),
            "latency_ms": elapsed * 1000,
            "error_type": error_type,
        }
        if result is not None:
            route_second = result.route.choice
            intent_second = result.intent.choice
            fields |= {
                "mocked": result.mocked,
                "jev_model": result.jev_model,
                "provider_request_id": result.provider_request_id,
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "route_second": route_second,
                "intent_second": intent_second,
                "reply_fit": result.fit.choice,
                "reply_fit_confidence": result.fit.confidence,
            }
            for name, first, second in (
                ("route", base["route_first"], route_second),
                ("intent", base["intent_first"], intent_second),
            ):
                if first is not None and second is not None:
                    fields[f"{name}_agrees"] = first == second
        try:
            return ReplyCheck(**fields)
        except ValueError as exc:
            # ValidationError text can hold Jev's answer, so log the type only.
            logger.warning("Could not build reply check ({})", type(exc).__name__)
            return None

    async def _call_jev(
        self, request_id: UUID, message: str, reasons: list[str]
    ) -> tuple[JevResult | None, list[JevAssessment]]:
        """Call Jev once and build both assessments. A None result means use
        the rule router; the reason is added to `reasons`."""
        call_id = uuid4()
        if not self.jev_breaker.allow():
            reasons.append("jev_circuit_open")
            self.metrics.jev_fallbacks.labels("jev_circuit_open").inc()
            return None, self._jev_records(
                request_id, call_id, status="skipped", skip_reason="circuit_open"
            )
        start = perf_counter()
        try:
            result = JevResult.model_validate(
                await asyncio.wait_for(self.router.route(message), self.jev_timeout)
            )
        except asyncio.CancelledError:
            # The request was cancelled, for example by a client disconnect.
            # Jev neither passed nor failed, and no record is written: the
            # monitor would count it as a Jev outage.
            self.jev_breaker.abandoned()
            raise
        except Exception as exc:
            # Only isolate the replaceable router call. Cancellation still propagates.
            # Do not log input text, credentials or provider exception messages.
            error_type = _jev_error_type(exc)
            logger.warning("Jev routing failed; using rule router ({})", error_type)
            timed_out = isinstance(exc, TimeoutError)
            self.metrics.jev_call_latency.labels(
                "timeout" if timed_out else "error"
            ).observe(perf_counter() - start)
            reason = "jev_timeout" if timed_out else "jev_error"
            reasons.append(reason)
            self.metrics.jev_fallbacks.labels(reason).inc()
            self.jev_breaker.failed()
            return None, self._jev_records(
                request_id,
                call_id,
                status="timeout" if timed_out else "error",
                error_type=error_type,
                start=start,
            )
        self.metrics.jev_call_latency.labels("ok").observe(perf_counter() - start)
        self.jev_breaker.succeeded()
        self.jev_answered_calls += 1
        self.jev_input_tokens += result.input_tokens
        self.jev_output_tokens += result.output_tokens
        return result, self._jev_records(
            request_id, call_id, start=start, result=result
        )

    def _jev_records(
        self,
        request_id: UUID,
        call_id: UUID,
        *,
        # Used only when there is no result.
        status: Literal["timeout", "error", "skipped"] = "error",
        error_type: str | None = None,
        skip_reason: Literal["circuit_open"] | None = None,
        start: float | None = None,
        result: JevResult | None = None,
    ) -> list[JevAssessment]:
        """Build and check both assessments for one call.

        A record problem is logged, returns no records and never fails the
        customer's request.
        """
        call: dict[str, Any] = {
            "request_id": request_id,
            "call_id": call_id,
            "finished_at": datetime.now(UTC),
            "mocked": self.jev_mocked,
            "option_set_version": self.jev_option_set_version,
            "latency_ms": None if start is None else (perf_counter() - start) * 1000,
        }
        try:
            if result is None:
                records = [
                    JevAssessment(
                        **call,
                        question=question,
                        status=status,
                        error_type=error_type,
                        skip_reason=skip_reason,
                    )
                    for question in QUESTIONS
                ]
            else:
                call |= {
                    "mocked": result.mocked,
                    "jev_model": result.jev_model,
                    "provider_request_id": result.provider_request_id,
                    "input_tokens": result.input_tokens,
                    "output_tokens": result.output_tokens,
                }
                records = [
                    _assessment(
                        call, "route", result.route, option_order=result.route_order
                    ),
                    _assessment(call, "intent", result.intent),
                ]
            check_call(records)
        except ValueError as exc:
            # ValidationError is a ValueError. Its text can hold Jev's answer.
            logger.warning("Could not build Jev records ({})", type(exc).__name__)
            return []
        return records

    def _fallback_left(self, order: Sequence[Backend], current: Backend) -> bool:
        """Another model could still answer after `current`: usable now, or a
        last resort."""
        return any(
            b is not current
            and b.config.available
            and (self.usable(b) or self.controller.last_resort(b.config.name))
            for b in order
        )

    async def _attempt(
        self,
        backend: Backend,
        message: str,
        budget: float,
        attempt: int,
        action: str | None,
        own_route: bool,
        canary: bool = False,
        capped: bool = False,
    ) -> tuple[BackendReply | None, str | None, bool, int]:
        """Call one backend within `budget` seconds. Return its reply (None if
        the call failed), the latest controller action, whether the deadline
        cut short a later attempt, and the release generation the call
        started on. `capped`: another model could still answer, so the call
        gets at most attempt_timeout seconds, and running out of that is the
        model's failure, not the deadline's.

        A canary call is not counted in the usage /v1/health reports, which
        describes stable traffic, nor by the controller (see _canary_outcome)."""
        name = backend.config.name
        generation = self.releases.generation[name]
        usage = (
            ModelUsage(name=name, attempted_calls=0, completed_calls=0, failed_calls=0)
            if canary
            else self.usage[name]
        )
        usage.attempted_calls += 1
        limit = min(budget, self.attempt_timeout) if capped else budget
        deadline_bound = limit >= budget
        timer = asyncio.timeout(limit)
        call_start = perf_counter()
        try:
            async with timer:
                generated = BackendReply.model_validate(await backend.generate(message))
        except Exception as exc:
            if timer.expired() and attempt > 1 and deadline_bound:
                # A later attempt had a shortened opportunity. Do not score this
                # as a model failure or a successful monitor sample.
                usage.deadline_exceeded_calls += 1
                return None, action, True, generation
            usage.failed_calls += 1
            self.metrics.backend_call_latency.labels(name, "failed").observe(
                perf_counter() - call_start
            )
            code = backend_error_code(exc)
            usage.failed_by_error[code] = usage.failed_by_error.get(code, 0) + 1
            # A reply that fails BackendReply validation also counts as a call
            # error. Cancellation still propagates. Do not log input text or
            # provider exception messages.
            logger.warning(
                "Backend {} failed: {} ({})",
                backend.config.name,
                code,
                type(exc).__name__,
            )
            if canary:
                # Not the controller's business: only the canary is judged.
                self._canary_outcome(failed=True)
                return None, action, False, generation
            # No await from here to the return: the check and the record see
            # one release state, without holding a lock on the reply path.
            if self.releases.generation[name] != generation:
                # The call started on a version the model no longer serves;
                # its failure says nothing about the new one.
                return None, action, False, generation
            action = (
                self.controller.record_error(
                    name,
                    can_disable=self.others_usable(backend),
                    own_route=own_route,
                    timed_out=code == "timeout",
                    call_seconds=perf_counter() - call_start,
                )
                or action
            )
            if action is None:
                for other in self.backends:
                    if other is not backend:
                        action = (
                            self.controller.swap_out(name, other.config.name) or action
                        )
            self._finish_release_watch(backend)
            return None, action, False, generation
        usage.completed_calls += 1
        add_tokens(
            getattr(generated, "prompt_tokens", None),
            getattr(generated, "completion_tokens", None),
        )
        self.metrics.backend_call_latency.labels(name, "ok").observe(
            perf_counter() - call_start
        )
        return generated, action, False, generation

    def _canary_outcome(self, failed: bool) -> None:
        """Count one canary call. If the canary is failing, roll it back (the
        stable version keeps serving). No await: the check and the trip see one
        release state."""
        canary = self.release.canary
        if canary is None or not self.canary_guard.record(canary, failed):
            return
        change = ReleaseChange(
            stable=self.release.stable,
            canary=None,
            canary_percent=0,
            reason=f"Automatic rollback: canary {canary} kept failing",
        )
        logger.warning("Canary {} kept failing; rolling it back", canary)
        task = asyncio.create_task(self._roll_back_canary(canary, change))
        self.pending_saves.add(task)
        task.add_done_callback(self.pending_saves.discard)

    async def _roll_back_canary(self, canary: str, change: ReleaseChange) -> None:
        try:
            async with self.canary_lock:
                # Checked under the lock: an operator change saved while this
                # waited (a new canary, say) must not be rolled back.
                if self.release.canary != canary:
                    return
                await self._set_release_locked(change)
        except Exception as exc:
            logger.warning("Canary rollback failed ({})", type(exc).__name__)
            self.canary_guard.reset()  # judge the canary again from scratch

    def _finish_release_watch(self, backend: Backend) -> None:
        name = backend.config.name
        count = self.controller.watching.get(name)
        if count is None or count < self.controller.watch_samples:
            return
        rules = self.semantic.rules
        if (
            rules.actions_enabled
            and rules.baseline_disagreement_rate is not None
            and self.jev_mocked == getattr(backend, "mocked", True)
            and self.semantic.status(name).status != "normal"
        ):
            # A well-formed reply can carry no usable semantic evidence.
            return
        self.controller.finish_call(name)

    def _shape(
        self, backend: Backend, generated: BackendReply, message: str
    ) -> "_Shaped":
        """Check a generated reply and build the text the customer gets."""
        intent, reply, facts = generated.intent, generated.reply, generated.policy_facts
        uncarded = (
            intent in self.labels.names
            and intent != UNKNOWN
            and intent not in self.cards
        )
        if uncarded:
            # Nothing the model wrote is shown: the reply becomes the fixed
            # uncarded text and its facts are dropped, since no card grounds
            # them. So leftover facts are not a format failure; in the #109
            # test-set run they failed 36-39% of real replies, most with the
            # right intent. They are counted on their own instead.
            format_errors: list[str] = []
            if facts:
                self.metrics.uncarded_facts_dropped.labels(backend.config.name).inc()
                facts = []
            reply = UNCARDED_REPLY
        elif intent == UNKNOWN and not reply.strip() and not facts:
            # No intent and no text: the customer gets the fixed no-match reply
            # that asks them to describe their problem, so nothing generated is
            # shown and this is not a format failure. In the #109 test-set run
            # the small model did this on 304 of 3,080 messages. Counted on its
            # own, so the prompt problem stays visible.
            self.metrics.empty_unknown_filled.labels(backend.config.name).inc()
            reply = no_match_reply(message)
            format_errors = []
        else:
            # The model's own text is never shown or stored: it can repeat the
            # customer's message or say things the card doesn't. The customer
            # gets text built from approved content only. So only the intent
            # and the facts decide the format check; problems in the discarded
            # text are counted on their own, to keep the prompt visible (#126).
            for problem in check_reply(reply):
                self.metrics.discarded_text_problems.labels(
                    backend.config.name, problem
                ).inc()
            format_errors = []
            if intent not in self.labels.names:
                format_errors.append("unknown_label")
            elif intent == UNKNOWN:
                # No intent means no card, so there is nothing to ground facts.
                if facts:
                    format_errors.append("unknown_policy_facts")
                reply = no_match_reply(message)
            else:
                card = self.cards[intent]
                if not set(facts) <= set(card.facts):
                    format_errors.append("unknown_policy_facts")
                elif not facts:
                    format_errors.append("missing_policy_facts")
                # The chosen facts, in the card's order, once each.
                facts = [fact for fact in card.facts if fact in facts]
                reply = card.reply_template.format(facts=" ".join(facts))
                # A broken card can still build a bad reply, and that one is shown.
                format_errors += check_reply(reply)
        if format_errors:
            # Keep malformed generated content out of the UI and stored response.
            intent = "unknown"
            reply = "Sorry, the demo could not produce a valid reply. Please try again."
            facts = []
        return _Shaped(intent, reply, facts, format_errors, uncarded)

    def _monitor(
        self,
        backend: Backend,
        generated: BackendReply,
        format_errors: list[str],
        generation: int,
        own_route: bool,
        jev: list[JevAssessment],
        action: str | None,
        canary: bool = False,
    ) -> str | None:
        """Feed one reply to the monitors; return the latest controller action."""
        # No await in this block: the generation check, the monitors and the
        # watch all see one release state, and the reply path holds no lock,
        # so an operator's store write never delays a customer.
        # A reply from a call that started on a version the model no longer
        # serves goes to the customer, but the monitors skip it: it says
        # nothing about the new version.
        # A canary reply never reaches the monitors or the controller: it says
        # nothing about the model stable traffic uses.
        current = (
            not canary and self.releases.generation[backend.config.name] == generation
        )
        if canary:
            self._canary_outcome(failed=bool(format_errors))
        # The trace reports validation of the original generated reply.
        if current:
            action = (
                self.controller.record(
                    backend.config.name,
                    bool(format_errors),
                    can_disable=self.others_usable(backend),
                    own_route=own_route,
                )
                or action
            )
        if current and not format_errors:
            # Score the model's own label against Jev's intent answer. A failed
            # format check gives no semantic sample; the controller counted it.
            # Only like with like: a mock model against mock Jev, or a real
            # model against real Jev. A mix disagrees by design, so it is never
            # scored and never acted on.
            if self.jev_mocked == getattr(backend, "mocked", True):
                sample = score(generated.intent, jev)
                rerouted = not own_route
                self.semantic.record(backend.config.name, sample, rerouted)
                self.metrics.semantic_samples.labels(
                    backend.config.name, sample, "rerouted" if rerouted else "own"
                ).inc()
                # Only replies on the model's own route can trigger an action. A
                # rerouted reply can follow a one-off error from the selected
                # model, which is still usable, so it must not disable the model
                # that served it.
                if self.semantic.rules.actions_enabled and not rerouted:
                    action = (
                        self.controller.record_semantic(
                            backend.config.name,
                            self._semantic_reason(backend.config.name),
                            can_disable=self.others_answering(backend),
                        )
                        or action
                    )
            else:
                self.semantic.skip(backend.config.name)
                self.metrics.semantic_not_compared.labels(backend.config.name).inc()
        if current:
            # After the semantic check, so it can roll back on the watch's
            # last call before the release is confirmed.
            self._finish_release_watch(backend)

        return action

    async def _chat(
        self, message: str, progress: ProgressCallback | None = None
    ) -> tuple[ChatResponse, list[JevAssessment], PendingCheck]:
        # Created before any provider call, so later records can share it.
        request_id = uuid4()
        start = perf_counter()
        version_id, canary = pick_version(self.release, request_id)
        backends = self.version_backends[version_id]
        reasons: list[str] = []
        router_name: Literal["mock_jev", "jev", "rule_router"] = (
            "mock_jev" if self.jev_mocked else "jev"
        )
        decision: RoutingDecision | None = None
        if progress is not None:
            progress("routing", {})
        result, jev = await self._call_jev(request_id, message, reasons)
        if result is not None:
            # Each answer stands on its own: an invalid intent answer does not
            # stop Jev's route from being used.
            if result.route.error_type is None:
                decision = RoutingDecision.model_validate(
                    {
                        "route": result.route.choice,
                        "confidence": result.route.confidence,
                    }
                )
            else:
                logger.warning(
                    "Jev route answer was invalid; using rule router ({})",
                    result.route.error_type,
                )
                reasons.append("jev_invalid_route")
                self.metrics.jev_fallbacks.labels("jev_invalid_route").inc()
        if decision is None:
            decision = await self.rule_router.route(message)
            router_name = "rule_router"
            jev_choice = None
        else:
            jev_choice = decision.route
        selected = next(b for b in backends if b.config.route == decision.route)
        order = (selected, *(b for b in backends if b is not selected))
        action = None
        generated: BackendReply | None = None
        attempted_latency = 0
        tried: list[Backend] = []
        deadline_exceeded = False
        reserve_held = False
        # Two passes. First, the models that are usable now. If none answered,
        # every model not called yet:
        # - one whose cooldown ended while another model's call ran is usable
        #   again;
        # - one disabled only for wrong intents still gives a well-formed
        #   reply, which beats a 503. The other model can start failing after
        #   the semantic disable, and the controller cannot see that coming.
        for last_pass in (False, True):
            for backend in order:
                if backend in tried:
                    continue
                if not last_pass:
                    if not self.usable(backend):
                        if backend is selected:
                            reasons.append(
                                "selected_backend_disabled"
                                if backend.config.available
                                else "selected_backend_unavailable"
                            )
                        continue
                else:
                    if not backend.config.available:
                        continue
                    if not self.usable(backend):
                        if not self.controller.last_resort(backend.config.name):
                            continue
                        reasons.append("semantic_last_resort")
                remaining = self.request_deadline - (perf_counter() - start)
                if remaining <= 0:
                    # The deadline cut this model out only if time was held
                    # back for it. If the last attempt had all the time,
                    # because no model could follow it then, its timeout was a
                    # failure and this is the usual 503.
                    deadline_exceeded = not tried or reserve_held
                    break
                # Hold back the reserve only on the first attempt, and only when
                # another model, a last resort included, could still answer.
                # Otherwise this is the last chance, so it gets all the time left.
                budget = (
                    remaining - self.alternate_reserve
                    if not tried and self._fallback_left(order, backend)
                    else remaining
                )
                if budget <= 0:
                    deadline_exceeded = True
                    break
                reserve_held = budget < remaining
                tried.append(backend)
                attempted_latency = backend.config.latency_ms
                if progress is not None:
                    progress("generating", {"model": backend.config.name})
                generated, action, cut_short, generation = await self._attempt(
                    backend,
                    message,
                    budget,
                    len(tried),
                    action,
                    backend is selected,
                    canary=canary,
                    capped=self._fallback_left(order, backend),
                )
                if generated is not None:
                    break
                if cut_short:
                    deadline_exceeded = True
                    break
                if backend is selected and not last_pass:
                    reasons.append("selected_backend_error")
            if generated is not None or deadline_exceeded:
                break
        if deadline_exceeded:
            self.metrics.chat_unavailable.inc()
            self.metrics.chat_latency.observe(perf_counter() - start)
            raise DeadlineExceeded
        if generated is None:
            self.metrics.chat_unavailable.inc()
            self.metrics.chat_latency.observe(perf_counter() - start)
            raise BackendUnavailable
        shaped = self._shape(backend, generated, message)
        action = self._monitor(
            backend,
            generated,
            shaped.format_errors,
            generation,
            backend is selected,
            jev,
            action,
            canary,
        )
        escalation_score: float | None = None
        escalated = False
        if backend.config.route == "standard" and not shaped.format_errors:
            escalation_score = getattr(generated, "label_confidence", None)
        if escalation_score is not None:
            self.metrics.escalation_score.observe(escalation_score)
        if (
            escalation_score is not None
            and escalation_score < self.escalation_threshold
        ):
            # The small model looks unsure: the large model answers too, if it
            # can, within the time left. Its reply is used only if it passes
            # the format check; otherwise the customer keeps the small reply.
            # The large model of the version this request is on.
            large = next(b for b in backends if b is not backend)
            remaining = self.request_deadline - (perf_counter() - start)
            if not self.escalation_enabled:
                outcome = "shadow"
            elif large in tried or not self.usable(large):
                outcome = "large_unusable"
            elif remaining <= 0:
                outcome = "no_time"
            else:
                tried.append(large)
                big, action, big_cut_short, big_generation = await self._attempt(
                    large,
                    message,
                    remaining,
                    len(tried),
                    action,
                    large is selected,
                    canary=canary,
                )
                if big is None:
                    # Cut short by the deadline is no fault of the large model.
                    outcome = "no_time" if big_cut_short else "large_failed"
                else:
                    big_shaped = self._shape(large, big, message)
                    action = self._monitor(
                        large,
                        big,
                        big_shaped.format_errors,
                        big_generation,
                        large is selected,
                        jev,
                        action,
                        canary,
                    )
                    if big_shaped.format_errors:
                        outcome = "large_format_failed"
                    else:
                        outcome = "escalated"
                        escalated = True
                        reasons.append("low_confidence_escalation")
                        attempted_latency += large.config.latency_ms
                        backend, generated, shaped = large, big, big_shaped
            self.metrics.escalations.labels(outcome).inc()
        intent, reply, facts = shaped.intent, shaped.reply, shaped.facts
        format_errors, uncarded = shaped.format_errors, shaped.uncarded

        mocked = getattr(backend, "mocked", True)
        response = ChatResponse(
            id=request_id,
            intent=intent,
            reply=reply,
            policy_facts=facts,
            trace=Trace(
                router=router_name,
                jev_choice=jev_choice,
                route=backend.config.route,
                model=backend.config.name,
                reply_source=(
                    "format_fallback"
                    if format_errors
                    else "no_match"
                    if intent == UNKNOWN
                    else "unsupported_topic"
                    if uncarded
                    else "policy_template"
                ),
                confidence=decision.confidence,
                latency_ms=round((perf_counter() - start) * 1000, 2),
                simulated_latency_ms=attempted_latency if mocked else 0,
                format_check="failed" if format_errors else "passed",
                format_errors=format_errors,
                fallback_reason=", ".join(reasons) or None,
                controller_action=action,
                version_id=version_id,
                canary=canary,
                mocked=mocked,
                settings_version=self.settings_version,
                escalation_score=escalation_score,
                escalated=escalated,
            ),
        )
        trace = response.trace
        self.metrics.chat_requests.labels(
            trace.route, trace.model, trace.reply_source, trace.format_check
        ).inc()
        self.metrics.version_requests.labels(
            version_id,
            "canary" if canary else "stable",
            trace.model,
            trace.format_check,
        ).inc()
        elapsed = perf_counter() - start
        self.metrics.chat_latency.observe(elapsed)
        self.metrics.chat_latency_by_model.labels(trace.route, trace.model).observe(
            elapsed
        )
        pending = PendingCheck(
            request_id=request_id,
            message=message,
            reply=reply,
            first=result,
            format_failed=bool(format_errors),
        )
        return response, jev, pending
