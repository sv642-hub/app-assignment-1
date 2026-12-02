"""Validated API contracts and on-disk mock configuration."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Route = Literal["standard", "complex"]
BackendName = Literal["qwen3-1.7b", "qwen3-4b"]


class StrictModel(BaseModel):
    """Base model that rejects fields it does not define."""

    model_config = ConfigDict(extra="forbid")


class ChatRequest(StrictModel):
    """The body of `POST /v1/chat`."""

    message: str = Field(min_length=1, max_length=2000)

    @field_validator("message")
    @classmethod
    def strip_message(cls, value: str) -> str:
        """Strip the message and reject a blank one."""
        value = value.strip()
        if not value:
            raise ValueError("Enter a banking message.")
        return value


class RoutingDecision(StrictModel):
    """Jev decides difficulty only; the selected backend detects the intent."""

    route: Route
    confidence: float | None = Field(default=None, ge=0, le=1)


class BackendReply(StrictModel):
    """What a backend returns: intent, reply text and policy facts."""

    intent: str = Field(min_length=1)
    reply: str
    policy_facts: list[str]


EscalationSignal = Literal["off", "token_confidence", "probe"]


class Trace(StrictModel):
    # jev: the real TypeSafe Jev answered the route question.
    """How a request was routed and answered, shown under Show details."""

    router: Literal["mock_jev", "jev", "rule_router"]
    jev_choice: Route | None
    route: Route
    model: BackendName
    # policy_template: the gateway filled the card's template with the facts the
    # model chose, for mock and real models alike. generated: a real model's
    # own text; no longer returned, kept so older stored requests still load.
    reply_source: Literal[
        "policy_template",
        "generated",
        "no_match",
        "unsupported_topic",
        "format_fallback",
    ]
    confidence: float | None = Field(ge=0, le=1)
    latency_ms: float = Field(ge=0)
    # A mock's configured delay; 0 for a real model.
    simulated_latency_ms: int = Field(ge=0)
    format_check: Literal["passed", "failed"]
    format_errors: list[str] = Field(default_factory=list)
    fallback_reason: str | None = None
    controller_action: str | None = None
    # The release version of the model that answered, and whether it was
    # that model's canary. None only on requests saved before canaries existed.
    version_id: str | None = None
    canary: bool = False
    # Whether the reply came from a mock Qwen backend; router says whether Jev
    # was real.
    mocked: bool = True
    # Groups requests by the settings and config files that answered them.
    # None on requests saved before it existed.
    settings_version: str | None = None
    prompt_version: str | None = None
    # The small model's intent confidence (confidence.py), when it answered
    # and gave one. Kept when the large model then answered instead.
    escalation_score: float | None = Field(default=None, ge=0, le=1)
    # The large model answered because the small model's score was below the
    # threshold.
    escalated: bool = False
    # Which signal produced escalation_score; None when there was no score.
    escalation_signal: EscalationSignal | None = None


class ChatResponse(StrictModel):
    """The reply to a chat request, with its route and trace."""

    completed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    id: UUID
    intent: str
    reply: str = Field(min_length=1)
    policy_facts: list[str]
    trace: Trace


Rating = Literal["up", "down"]


class FeedbackRequest(StrictModel):
    """The body of `POST /v1/requests/{id}/feedback`: a thumbs up or down.
    There is no free-text field, so no customer text can arrive here."""

    rating: Rating


class FeedbackResponse(StrictModel):
    """The rating now saved for a reply."""

    id: UUID
    rating: Rating


class LabelConfig(StrictModel):
    """One option that Jev and the Qwen backends classify a message into."""

    label: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    # The original Banking77 category name, for mapping evaluation data;
    # None only for `unknown`.
    banking77_name: str | None
    description: str = Field(min_length=1)


class IntentConfig(StrictModel):
    """One configured intent: keywords and complexity."""

    intent: str = Field(min_length=1)
    keywords: list[str] = Field(min_length=1)
    complexity: Route

    @field_validator("keywords")
    @classmethod
    def nonempty_keywords(cls, values: list[str]) -> list[str]:
        """Reject an empty or blank keyword."""
        if any(not value.strip() for value in values):
            raise ValueError("Keywords cannot be blank")
        return values


class PolicyCard(StrictModel):
    """A fictional policy card: reply template and facts."""

    facts: list[str] = Field(min_length=2, max_length=3)
    reply_template: str = Field(min_length=1)

    @field_validator("reply_template")
    @classmethod
    def facts_placeholder(cls, value: str) -> str:
        """Require the template to contain the `{facts}` placeholder."""
        if "{facts}" not in value:
            raise ValueError("Reply template must contain {facts}")
        if "{" in value.replace("{facts}", "") or "}" in value.replace("{facts}", ""):
            raise ValueError("Only the {facts} placeholder is supported")
        return value


class BackendConfig(StrictModel):
    """A mock backend's name, delay and fault rates."""

    name: BackendName
    route: Route
    latency_ms: int = Field(ge=0, le=5000)
    available: bool = True
    # Share of mock replies given an invented policy fact, to exercise the controller.
    fault_rate: float = Field(default=0, ge=0, le=1)
    # Share of mock calls that raise on purpose, to simulate an outage.
    error_rate: float = Field(default=0, ge=0, le=1)
    # Share of matched mock replies given another intent's label and card on
    # purpose. The reply passes the format check; only the semantic monitor
    # sees it.
    label_swap_rate: float = Field(default=0, ge=0, le=1)
    # Share of mock calls that never answer, to simulate a hung model. The call
    # waits until the gateway cuts it off.
    hang_rate: float = Field(default=0, ge=0, le=1)
    # Share of mock calls held for slow_seconds more on purpose, to exercise
    # the request deadline and the time kept back for the other model.
    slow_rate: float = Field(default=0, ge=0, le=1)
    slow_seconds: float = Field(default=0, ge=0, le=120)
    # Share of mock replies replaced by a well-formed `unknown` on purpose, as a
    # bad prompt would give. It passes the format check; only the semantic
    # monitor can see it, and only acts on it with semantic actions on.
    bad_prompt_rate: float = Field(default=0, ge=0, le=1)


FaultKind = Literal[
    "none", "outage", "bad_format", "label_swap", "hang", "slow", "bad_prompt"
]


class FaultRequest(StrictModel):
    """Set one simulated fault on one mock model. `none` clears them all."""

    model: BackendName
    fault: FaultKind
    # Share of calls the fault hits; ignored for `none`.
    rate: float = Field(default=1, ge=0, le=1, allow_inf_nan=False)
    # How long `slow` holds each call it hits, on top of the usual latency.
    # Required for `slow`; not allowed for any other fault, not even as null.
    seconds: float | None = Field(default=None, gt=0, le=120, allow_inf_nan=False)

    @model_validator(mode="after")
    def seconds_only_for_slow(self) -> "FaultRequest":
        """Allow `seconds` only for the slow fault."""
        if self.fault == "slow" and self.seconds is None:
            raise ValueError("The slow fault needs seconds")
        if self.fault != "slow" and "seconds" in self.model_fields_set:
            raise ValueError("Only the slow fault takes seconds")
        return self


JevFaultKind = Literal["none", "outage", "slow"]


class JevFaultConfig(StrictModel):
    """Simulated faults on the mock Jev router, set through /v1/faults/jev."""

    # Share of calls that raise, as a TypeSafe outage would.
    error_rate: float = Field(default=0, ge=0, le=1)
    # Share of calls held for slow_seconds more before answering. Past
    # APP_JEV_TIMEOUT_SECONDS the gateway uses the rule router.
    slow_rate: float = Field(default=0, ge=0, le=1)
    slow_seconds: float = Field(default=0, ge=0, le=120)


class JevFaultRequest(StrictModel):
    """Set one simulated fault on the mock Jev router. `none` clears both."""

    fault: JevFaultKind
    # Share of calls the fault hits; ignored for `none`.
    rate: float = Field(default=1, ge=0, le=1, allow_inf_nan=False)
    # Extra seconds a `slow` call is held; required for `slow` only.
    seconds: float | None = Field(default=None, gt=0, le=120, allow_inf_nan=False)

    @model_validator(mode="after")
    def seconds_only_for_slow(self) -> "JevFaultRequest":
        """Allow `seconds` only for the slow fault."""
        if (self.fault == "slow") != (self.seconds is not None):
            raise ValueError("seconds is required for slow and only allowed for slow")
        return self


class EscalationRequest(StrictModel):
    """Pick the escalation signal while the gateway runs. `threshold` is for
    the chosen signal (the probe has its own); left out, it is kept."""

    signal: EscalationSignal
    threshold: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    # Saved in the log; never put customer data here.
    reason: str = Field(default="operator request", min_length=1, max_length=200)


class EscalationState(StrictModel):
    """The escalation setting now in force."""

    signal: EscalationSignal
    token_confidence_threshold: float = Field(ge=0, le=1)
    probe_threshold: float = Field(ge=0, le=1)
    # Whether a probe scorer is installed; without one, `probe` cannot be chosen.
    probe_available: bool


class OperatorRequest(StrictModel):
    # Saved in the intervention log; never put customer data here.
    """The body of an operator disable or enable request."""

    reason: str = Field(default="operator request", min_length=1, max_length=200)


class BackendMonitor(StrictModel):
    """One model's failure window and controller state."""

    name: BackendName
    samples: int = Field(ge=0)
    format_failures: int = Field(ge=0)
    call_errors: int = Field(ge=0)
    failure_rate: float | None = Field(ge=0, le=1)
    disabled_by_controller: bool
    # Why the controller disabled it: format failures and call errors, or
    # intents that differ from Jev's (a last resort when no other model answers).
    disabled_for: Literal["failure", "semantic"] | None = None
    # Held by POST /v1/operator/models/{name}/disable until an operator enables it.
    disabled_by_operator: bool = False
    disabled_for_seconds: float | None = Field(default=None, ge=0)
    # Has calls in its failure window, at a rate below the threshold. A
    # semantic disable of the other model needs this.
    answering: bool = False


InterventionAction = Literal[
    "disabled",
    "re-enabled",
    "kept_last_backend",
    "operator_disabled",
    "operator_enabled",
    # The controller put a model back on its rollback target (see releases.py).
    "rolled_back",
]


class MonitorSample(StrictModel):
    """One sample in a monitor window, saved so the windows survive a restart.

    `failure`: the controller's outcome for one call (ok, format_failure or
    call_error). `semantic`: one reply scored against Jev (agree, disagree or
    no_signal), with `traffic` own or rerouted. No message text. `id` is
    made once, so a save retried after a cancel can't store it twice.
    """

    id: UUID = Field(default_factory=uuid4)
    at: datetime
    model: BackendName
    monitor: Literal["failure", "semantic"]
    outcome: Literal[
        "ok", "format_failure", "call_error", "agree", "disagree", "no_signal"
    ]
    traffic: Literal["own", "rerouted"] | None = None
    # The revision of the model's last deploy or rollback when the sample was
    # taken, None before any. A restart drops a sample whose epoch is not the
    # one the store ends on, so replies to a replaced version never come back.
    epoch: int | None = None


class Intervention(StrictModel):
    """One action the controller or an operator took on a model."""

    at: datetime
    backend: BackendName
    action: InterventionAction
    reason: str


# The version every model starts on: its entry in APP_BACKENDS_PATH.
BASE_VERSION = "base"
VERSION_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
ReleaseStatus = Literal["stable", "watching", "rolled_back"]
# canary_set starts a canary or changes its share; canary_stopped ends it.
# Neither changes the version stable traffic gets.
ReleaseAction = Literal[
    "deployed", "confirmed", "rolled_back", "canary_set", "canary_stopped"
]
CANARY_ACTIONS = ("canary_set", "canary_stopped")
ReleaseActor = Literal["operator", "controller"]
# A kept record (an operator change whose save was not confirmed) has this
# phrase in its reason. It changes nothing, so restore does not count it as a
# release change.
KEPT_REASON_MARKER = "not confirmed as saved"


class ReleaseChanges(StrictModel):
    """What a version changes in a model's base config. Mock settings only
    for now; a prompt version joins them once the Qwen backends are real."""

    latency_ms: int | None = Field(default=None, ge=0, le=5000)
    fault_rate: float | None = Field(default=None, ge=0, le=1)
    error_rate: float | None = Field(default=None, ge=0, le=1)
    label_swap_rate: float | None = Field(default=None, ge=0, le=1)


class ReleaseVersion(StrictModel):
    """A version a model can be deployed to."""

    description: str = Field(min_length=1, max_length=200)
    changes: ReleaseChanges


class ModelRelease(StrictModel):
    """The version a model serves now, and where a rollback would take it."""

    name: BackendName
    version: str
    # stable: base or confirmed. watching: deployed and not yet confirmed; the
    # controller rolls it back instead of disabling the model. rolled_back:
    # back on the rollback target after a failed release.
    status: ReleaseStatus
    rollback_target: str | None = None
    # Calls counted since the deploy, while watching; the release is
    # confirmed at watch_samples.
    watched_samples: int = Field(default=0, ge=0)
    watch_samples: int = Field(ge=1)
    since: datetime | None = None
    versions: list[str] = Field(default_factory=list)
    # A version from the catalog that answers `canary_percent` percent of
    # requests (picked by request ID, see release.py), apart from the
    # controller and the watch. None when there is no canary.
    canary: str | None = None
    canary_percent: int = Field(default=0, ge=0, le=100)


class ReleaseEvent(StrictModel):
    """One change to a model's release, saved in the release history."""

    at: datetime
    backend: BackendName
    action: ReleaseAction
    # What the model serves after this event.
    version: str
    # What it served before, for a deploy or a rollback.
    from_version: str | None = None
    # Where a rollback would take it after this event.
    rollback_target: str | None = None
    actor: ReleaseActor
    # Public through /v1/health; never put customer data here.
    reason: str = Field(min_length=1, max_length=300)
    # Per model, one higher for each change, in the order the gateway made
    # them. A restart loads the highest, whatever order the writes landed in.
    revision: int = Field(ge=1)
    # The canary after this event (see ModelRelease). Every event carries it,
    # so the newest event alone says what a restarted gateway serves.
    canary: str | None = None
    canary_percent: int = Field(default=0, ge=0, le=100)
    # For a canary event, the status the model kept; other events imply it.
    status: ReleaseStatus | None = None

    @model_validator(mode="after")
    def _canary_is_consistent(self) -> "ReleaseEvent":
        """A canary has a share, differs from the version, and only canary
        events carry a status."""
        if (self.canary is None) != (self.canary_percent == 0):
            raise ValueError("A canary needs a share from 1 to 100, and only then")
        if self.canary is not None and self.canary == self.version:
            raise ValueError("The canary must differ from the version served")
        if (self.status is None) == (self.action in CANARY_ACTIONS):
            raise ValueError("Canary events, and only they, carry a status")
        return self


class ReleaseRequest(StrictModel):
    """The body of an operator release request."""

    version: str = Field(pattern=VERSION_PATTERN)
    # Saved in the release history; never put customer data here.
    reason: str = Field(default="operator request", min_length=1, max_length=200)


class CanaryRequest(StrictModel):
    """An operator's canary for one model: a version and its share."""

    version: str = Field(pattern=VERSION_PATTERN)
    # The share of requests the canary answers. Changing it keeps each
    # request's bucket, so raising it only moves stable requests over.
    percent: int = Field(ge=1, le=100, strict=True)
    # Saved in the release history; never put customer data here.
    reason: str = Field(default="operator request", min_length=1, max_length=200)


class ControllerRules(StrictModel):
    """The controller's thresholds, as shown in `/v1/health`."""

    window: int = Field(ge=1)
    min_samples: int = Field(ge=1)
    failure_threshold: float = Field(gt=0, le=1)
    cooldown_seconds: float = Field(gt=0)


class RecentRequest(StrictModel):
    # No request id: /v1/requests/{id} has no login, so listing ids would expose
    # other customers' replies.
    """A recent request, as shown on the Health screen."""

    completed_at: datetime
    route: Route
    model: BackendName
    fallback_reason: str | None
    format_check: Literal["passed", "failed"]
    version_id: str | None = None
    canary: bool = False


# Why a backend call failed. The vLLM client's typed failures map to the first
# three; anything else, such as a mock's simulated outage, is call_failed or other.
BackendErrorCode = Literal["timeout", "call_failed", "invalid_output", "other"]


class ModelUsage(StrictModel):
    """How often a model was selected, failed or was skipped."""

    name: BackendName
    attempted_calls: int = Field(ge=0)
    completed_calls: int = Field(ge=0)
    failed_calls: int = Field(ge=0)
    # failed_calls split by BackendErrorCode; codes with no failures are absent.
    failed_by_error: dict[BackendErrorCode, int] = Field(default_factory=dict)
    deadline_exceeded_calls: int = Field(default=0, ge=0)
    priced_calls: int = Field(default=0, ge=0)
    input_tokens: int | None = None
    output_tokens: int | None = None
    estimated_cost_usd: float | None = None


class JevUsage(StrictModel):
    """Jev calls that returned an answer since the gateway started, and their
    tokens. Each call counts once, not once per question."""

    mocked: bool
    answered_calls: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    # Input tokens times APP_JEV_INPUT_PRICE_PER_MILLION_USD; Jev does not
    # charge for output tokens. None while the price is unset.
    estimated_cost_usd: float | None = Field(default=None, ge=0)


class ReplyCheckUsage(StrictModel):
    """Second Jev calls (reply checks) that returned an answer since start."""

    enabled: bool
    answered_calls: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    estimated_cost_usd: float | None = Field(default=None, ge=0)


class JevBreakerStatus(StrictModel):
    """The Jev circuit breaker. While it is not closed, the rule router routes
    most or all messages."""

    state: Literal["closed", "open", "half_open"]
    consecutive_failures: int = Field(ge=0)
    failure_limit: int = Field(ge=1)
    cooldown_seconds: float = Field(gt=0)


class SemanticStatus(StrictModel):
    """One model's agreement with Jev's intent answer, over the monitor window."""

    name: BackendName
    samples: int = Field(ge=0)
    agreements: int = Field(ge=0)
    disagreements: int = Field(ge=0)
    # Passed format checks with no usable Jev intent answer.
    no_signal: int = Field(ge=0)
    # None until a sample is scored, so an empty window never reads as 0%.
    disagreement_rate: float | None = Field(ge=0, le=1)
    coverage: float | None = Field(ge=0, le=1)
    status: Literal[
        "low_coverage", "collecting", "no_baseline", "above_baseline", "normal"
    ]
    # Traffic from the other route, kept out of the window above.
    rerouted_agreements: int = Field(ge=0)
    rerouted_disagreements: int = Field(ge=0)
    rerouted_no_signal: int = Field(ge=0)
    # Replies since the gateway started that were not scored, because one of
    # Jev and the model is a mock and the other is real.
    not_compared: int = Field(default=0, ge=0)


class SemanticRules(StrictModel):
    """The semantic monitor's thresholds, as shown in `/v1/health`."""

    window: int = Field(ge=1)
    min_samples: int = Field(ge=1)
    min_coverage: float = Field(ge=0, le=1)
    baseline_disagreement_rate: float | None = Field(ge=0, le=1)
    alert_margin: float = Field(ge=0, le=1)
    # Whether the controller disables a model that is above the baseline.
    actions_enabled: bool


class ReadyResponse(StrictModel):
    """The readiness check: can this gateway serve a customer right now?"""

    status: Literal["ready", "not_ready"]
    # "ok" or "failed" for the database; "ok", "unreachable" or "disabled" for
    # each model. A disabled model was taken out by the controller or config.
    database: Literal["ok", "failed"]
    models: dict[str, Literal["ok", "unreachable", "disabled"]]


class HealthResponse(StrictModel):
    """The body of `GET /v1/health`."""

    recent_requests: list[RecentRequest] = Field(default_factory=list)
    releases: list[ModelRelease] = Field(default_factory=list)
    # The last release changes, oldest first.
    release_history: list[ReleaseEvent] = Field(default_factory=list)
    usage: list[ModelUsage] = Field(default_factory=list)
    status: Literal["ok", "degraded"]
    # mode is the Qwen backends; jev_mode and router are Jev.
    mode: Literal["mock", "real"] = "mock"
    jev_mode: Literal["mock", "real"] = "mock"
    router: Literal["mock_jev", "jev"] = "mock_jev"
    backends: list[BackendConfig]
    monitor: list[BackendMonitor]
    interventions: list[Intervention]
    controller: ControllerRules
    jev_breaker: JevBreakerStatus
    jev_usage: JevUsage
    # The same ID as on each reply's trace, for the settings now in use.
    settings_version: str | None = None
    prompt_version: str | None = None
    semantic: list[SemanticStatus]
    semantic_rules: SemanticRules


RunEventKind = Literal[
    "fault_started",
    "unhealthy",
    "semantic_status",
    "intervention",
    "recovered",
    "fault_ended",
]
RunEndReason = Literal["duration", "stopped"]


class RunEvent(StrictModel):
    """One thing that happened during a chaos run, on the run's own clock."""

    at: datetime
    seconds: float = Field(ge=0)
    kind: RunEventKind
    model: BackendName | None = None
    detail: str = ""


class RunSettings(StrictModel):
    """The settings a run ran with: the times it measures depend on them."""

    window: int
    min_samples: int
    failure_threshold: float
    cooldown_seconds: float
    semantic_actions_enabled: bool
    semantic_baseline: float | None


class ChaosScenario(StrictModel):
    """A fault a run can start, from the scenarios in docs/CHAOS_SCENARIOS.md."""

    id: str
    ref: str
    title: str
    expected: str
    faulted_models: list[BackendName]
    available: bool
    unavailable_reason: str | None = None


class FaultRun(StrictModel):
    """One chaos run: its timeline and what was measured. Times are seconds
    from the start of the run. A null time was not reached, which is a result."""

    id: str
    scenario: str
    state: Literal["active", "ended"]
    started_at: datetime
    ended_at: datetime | None
    duration_seconds: float
    end_reason: RunEndReason | None
    faulted_models: list[BackendName]
    # Models already out (cooldown or operator hold) when the run started; a
    # run on one of them cannot detect anything.
    starting_disabled: list[BackendName]
    settings: RunSettings
    events: list[RunEvent]
    replies: int
    format_failed: int
    unavailable: int
    failed_replies: int
    detection_seconds: float | None
    intervention_seconds: float | None
    recovery_seconds: float | None
    # Disables and rollbacks of a model that was not faulted.
    false_interventions: int


class StartRunRequest(StrictModel):
    """The body of `POST /v1/faults/runs`."""

    scenario: str
    duration_seconds: float = Field(default=120, ge=5, le=600, allow_inf_nan=False)


class ChaosOverview(StrictModel):
    """The scenarios, the active run and the recent runs, newest first."""

    scenarios: list[ChaosScenario]
    active: FaultRun | None
    runs: list[FaultRun]
