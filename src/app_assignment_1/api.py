"""Smart AI Gateway mocked midpoint API."""

import asyncio
import math
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from loguru import logger
from prometheus_client import CONTENT_TYPE_LATEST

from app_assignment_1 import __version__
from app_assignment_1.auth import require_operator
from app_assignment_1.chaos import (
    NoActiveRun,
    RunActive,
    ScenarioUnavailable,
    UnknownScenario,
)
from app_assignment_1.config import Settings, get_settings
from app_assignment_1.jev import TypeSafeJevRouter, create_jev_http_client
from app_assignment_1.labels import load_labels
from app_assignment_1.logs import annotate, configure_logging
from app_assignment_1.middleware import RequestContextMiddleware
from app_assignment_1.probe_live import VLLMProbeScorer
from app_assignment_1.ratelimit import RateLimiter
from app_assignment_1.real_backends import open_probe_scorer, open_vllm_backends
from app_assignment_1.releases import (
    AlreadyServing,
    NoCanary,
    NoRollbackTarget,
    UnknownVersion,
    Watching,
)
from app_assignment_1.router import MockJevRouter, Router
from app_assignment_1.schemas import (
    BackendConfig,
    BackendMonitor,
    BackendName,
    CanaryRequest,
    ChaosOverview,
    ChatRequest,
    ChatResponse,
    EscalationRequest,
    EscalationState,
    FaultRequest,
    FaultRun,
    FeedbackRequest,
    FeedbackResponse,
    HealthResponse,
    JevBreakerStatus,
    JevFaultConfig,
    JevFaultRequest,
    ModelRelease,
    OperatorRequest,
    ReadyResponse,
    RecentRequest,
    ReleaseRequest,
    StartRunRequest,
)
from app_assignment_1.service import (
    BackendUnavailable,
    DeadlineExceeded,
    Gateway,
    LastUsableBackend,
    NoProbeScorer,
    NotAMock,
    ReleaseNotSaved,
    ReleaseSaveUnknown,
    ReleasesNotLoaded,
)
from app_assignment_1.store import Store, create_store
from app_assignment_1.streaming import stream_chat

READY_PROBE_SECONDS = 3


async def _database_ok(store: Store) -> bool:
    """True if the store answers within the probe budget."""
    try:
        await asyncio.wait_for(store.ping(), READY_PROBE_SECONDS)
    except Exception:  # Any failure means not ready; the type is not needed.
        return False
    return True


async def _model_state(gateway: Gateway, backend: Any) -> str:
    """ok, unreachable or disabled for one backend."""
    if not gateway.usable(backend):
        return "disabled"
    try:
        up = await asyncio.wait_for(backend.ping(), READY_PROBE_SECONDS)
    except Exception:
        return "unreachable"
    return "ok" if up else "unreachable"


async def check_ready(gateway: Gateway) -> ReadyResponse:
    """Probe the database and every model at the same time."""
    backends = list(gateway.backends)
    database, *states = await asyncio.gather(
        _database_ok(gateway.store), *(_model_state(gateway, b) for b in backends)
    )
    models: dict[str, Any] = {
        b.config.name: state for b, state in zip(backends, states, strict=True)
    }
    serving = database and "ok" in models.values()
    return ReadyResponse(
        status="ready" if serving else "not_ready",
        database="ok" if database else "failed",
        models=models,
    )


UNKNOWN_SAVE = (
    "Could not confirm the release change was saved, so it was not made. The "
    "gateway saves the release it kept as a newer change once the store "
    "answers. Until then, a restart may serve the change"
)
NOT_LOADED = (
    "The saved releases could not be read, so no release change can be made "
    "yet; nothing changed. Try again once the store answers"
)


def client_key(request: Request, trust_forwarded_for: bool) -> str:
    """Who a request counts as for the rate limit: its network address, or,
    behind the proxy, the last X-Forwarded-For entry (the one the proxy added)."""
    if trust_forwarded_for:
        forwarded = request.headers.get("x-forwarded-for", "")
        last = forwarded.rsplit(",", 1)[-1].strip()
        if last:
            return last
    return request.client.host if request.client else "unknown"


def create_app(
    settings: Settings | None = None,
    router: Router | None = None,
    store: Store | None = None,
) -> FastAPI:
    """Build the FastAPI app with its routes, settings, router and store."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Open the store and backends at startup and save pending data at shutdown."""
        configured = settings or get_settings()
        configure_logging(configured.log_level, configured.log_format)
        opened = store or create_store(configured)
        async with AsyncExitStack() as stack:
            if router is not None:
                chosen: Router = router
            elif configured.jev_mode == "real":
                # One shared client for the app's lifetime, closed on exit.
                client = await stack.enter_async_context(
                    create_jev_http_client(configured)
                )
                chosen = TypeSafeJevRouter(
                    client, configured.jev_model, load_labels(configured.labels_path)
                )
            else:
                chosen = MockJevRouter(configured.intents_path)
            backends = (
                await open_vllm_backends(configured, stack)
                if configured.provider_mode == "real"
                else None
            )
            gateway = Gateway(configured, chosen, backends, store=opened)
            # The probe signal: the real scorer when its scoring server is
            # configured, else none (the operator route then answers 409).
            scorer: VLLMProbeScorer | None
            if configured.provider_mode == "real":
                scorer = await open_probe_scorer(configured, stack)
            else:
                scorer = None
            if scorer is not None:
                gateway.install_probe_scorer(scorer)
                if "escalation_probe_threshold" not in configured.model_fields_set:
                    gateway.escalation_probe_threshold = scorer.threshold
            await opened.open()
            await gateway.restore_releases()
            await gateway.restore()
            app.state.gateway = gateway
            app.state.operator_token = configured.operator_token
            try:
                yield
            finally:
                await gateway.finish_saves()
                await opened.close()

    startup_settings = settings or get_settings()
    limiter = RateLimiter(
        startup_settings.rate_limit_per_minute, startup_settings.rate_limit_burst
    )

    async def limit_rate(request: Request) -> None:
        """Refuse with 429 and Retry-After when the client is over the limit."""
        wait = limiter.check(client_key(request, startup_settings.trust_forwarded_for))
        if wait is not None:
            logger.warning("Rate limit hit; retry in {}s", wait)
            raise HTTPException(
                429,
                f"Too many requests. Try again in {wait} seconds.",
                headers={"Retry-After": str(wait)},
            )

    app = FastAPI(
        title="Smart AI Gateway",
        version=__version__,
        description=(
            "Fictional policy replies. The Qwen backends are mocks unless "
            "APP_PROVIDER_MODE=real, which calls vLLM; Jev is a local mock unless "
            "APP_JEV_MODE=real, which sends each message to TypeSafe."
        ),
        lifespan=lifespan,
    )
    app.add_middleware(
        RequestContextMiddleware, max_body_bytes=startup_settings.max_body_bytes
    )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """The default 422, except that a NaN or Infinity the client sent is
        echoed as text: JSON can't hold it, and writing it gave a 500."""
        return JSONResponse(
            status_code=422,
            content={"detail": _finite(jsonable_encoder(exc.errors()))},
        )

    @app.post(
        "/v1/chat",
        response_model=ChatResponse,
        dependencies=[Depends(limit_rate)],
        responses={
            413: {"description": "The request body is over APP_MAX_BODY_BYTES"},
            422: {"description": "The message is empty or over 2000 characters"},
            429: {"description": "Too many requests; see the Retry-After header"},
            503: {"description": "No backend available"},
        },
    )
    async def chat(
        payload: ChatRequest, request: Request, response: Response
    ) -> ChatResponse:
        """Answer one customer message through the gateway."""
        gateway: Gateway = request.app.state.gateway
        # A reply belongs to one customer: no cache may keep it.
        response.headers["Cache-Control"] = "no-store"
        try:
            reply = await gateway.chat(payload.message)
            annotate(
                model=reply.trace.model,
                route=reply.trace.route,
                reply_source=reply.trace.reply_source,
                format_check=reply.trace.format_check,
            )
            return reply
        except BackendUnavailable as exc:
            # The mock wording stays as it was, for scripts and docs that match it.
            mocks = all(getattr(b, "mocked", True) for b in gateway.backends)
            detail = (
                "deadline_exceeded"
                if isinstance(exc, DeadlineExceeded)
                else "No mock backend is available"
                if mocks
                else "No model is available"
            )
            raise HTTPException(503, detail) from exc

    @app.post(
        "/v1/chat/stream",
        dependencies=[Depends(limit_rate)],
        response_class=StreamingResponse,
        responses={
            200: {
                "description": "Server-Sent Events: `progress` events, then one "
                "`result` (the /v1/chat JSON) or one `error` "
                "(`status`, `code`, `message`).",
                "content": {"text/event-stream": {}},
            },
            413: {"description": "The request body is over APP_MAX_BODY_BYTES"},
            422: {"description": "The message is empty or over 2000 characters"},
            429: {"description": "Too many requests; see the Retry-After header"},
        },
    )
    async def chat_stream(payload: ChatRequest, request: Request) -> StreamingResponse:
        """The same as /v1/chat, but streams progress while a slow answer is
        written, so the page is never left unchanged."""
        gateway: Gateway = request.app.state.gateway
        return StreamingResponse(
            stream_chat(
                gateway, payload.message, startup_settings.stream_heartbeat_seconds
            ),
            media_type="text/event-stream",
            # No cache, and no buffering by Caddy or nginx.
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.get("/v1/requests/{request_id}", response_model=ChatResponse)
    async def get_request(request_id: UUID, request: Request) -> ChatResponse:
        """Return a saved chat response by its request id, or 404."""
        gateway: Gateway = request.app.state.gateway
        result = await gateway.store.get_request(request_id)
        if result is None:
            raise HTTPException(404, "Request not found or no longer retained")
        return result

    @app.post(
        "/v1/requests/{request_id}/feedback",
        response_model=FeedbackResponse,
        responses={404: {"description": "Request not found or no longer retained"}},
    )
    async def post_feedback(
        request_id: UUID, payload: FeedbackRequest, request: Request
    ) -> FeedbackResponse:
        """Save a thumbs up or down for a reply. Sending it again replaces the
        earlier rating. Only the rating is kept, never any text."""
        gateway: Gateway = request.app.state.gateway
        if await gateway.store.get_request(request_id) is None:
            raise HTTPException(404, "Request not found or no longer retained")
        await gateway.store.save_feedback(request_id, payload.rating)
        annotate(feedback=payload.rating)
        return FeedbackResponse(id=request_id, rating=payload.rating)

    @app.get(
        "/v1/ready",
        response_model=ReadyResponse,
        responses={503: {"model": ReadyResponse, "description": "Not ready"}},
    )
    async def ready(request: Request) -> JSONResponse:
        """Readiness: the database answers and at least one model is reachable.
        Unlike /v1/health it checks the resources, so a deploy script or load
        balancer can wait on it. It sends no chat and costs no Jev call."""
        gateway: Gateway = request.app.state.gateway
        result = await check_ready(gateway)
        return JSONResponse(
            status_code=200 if result.status == "ready" else 503,
            content=result.model_dump(),
        )

    @app.get("/v1/health", response_model=HealthResponse)
    async def health(request: Request) -> HealthResponse:
        """Report the gateway's models, monitors and controller state."""
        gateway: Gateway = request.app.state.gateway
        breaker = gateway.jev_breaker
        # Only the backends decide the status. While the Jev breaker is open the
        # rule router routes, and customers still get answers from the right
        # models; `jev_breaker` shows it.
        healthy = all(gateway.usable(b) for b in gateway.backends)
        monitor = gateway.controller.stats()
        # stats() may log a re-enable; save it before reading the log back.
        await gateway.save_interventions()
        return HealthResponse(
            status="ok" if healthy else "degraded",
            mode="mock"
            if all(getattr(b, "mocked", True) for b in gateway.backends)
            else "real",
            jev_mode="mock" if gateway.jev_mocked else "real",
            router="mock_jev" if gateway.jev_mocked else "jev",
            recent_requests=[
                RecentRequest(
                    completed_at=r.completed_at,
                    route=r.trace.route,
                    model=r.trace.model,
                    fallback_reason=r.trace.fallback_reason,
                    format_check=r.trace.format_check,
                    version_id=r.trace.version_id,
                    canary=r.trace.canary,
                )
                for r in await gateway.store.recent_requests(20)
            ],
            releases=gateway.releases.stats(),
            release_history=await gateway.store.recent_release_events(20),
            usage=list(gateway.usage.values()),
            backends=[b.config for b in gateway.backends],
            monitor=monitor,
            interventions=await gateway.store.recent_interventions(50),
            controller=gateway.controller.rules(),
            jev_breaker=JevBreakerStatus(
                state=breaker.state(),
                consecutive_failures=breaker.consecutive_failures,
                failure_limit=breaker.failure_limit,
                cooldown_seconds=breaker.cooldown,
            ),
            settings_version=gateway.settings_version,
            prompt_version=gateway.prompt_version,
            semantic=gateway.semantic.stats(),
            semantic_rules=gateway.semantic.rules,
            jev_usage=gateway.jev_usage(),
        )

    # Operator routes. Caddy proxies /v1, so the token is what guards them.
    @app.post(
        "/v1/operator/models/{name}/disable",
        response_model=list[BackendMonitor],
        dependencies=[Depends(require_operator)],
        responses={409: {"description": "It is the last usable model"}},
    )
    async def operator_disable(
        name: BackendName, request: Request, payload: OperatorRequest | None = None
    ) -> list[BackendMonitor]:
        """Hold a model disabled until an operator enables it. No cooldown."""
        gateway: Gateway = request.app.state.gateway
        try:
            gateway.operator_disable(name, (payload or OperatorRequest()).reason)
        except LastUsableBackend:
            raise HTTPException(409, f"{name} is the last usable model") from None
        await gateway.save_interventions()
        return gateway.controller.stats()

    @app.post(
        "/v1/operator/models/{name}/enable",
        response_model=list[BackendMonitor],
        dependencies=[Depends(require_operator)],
    )
    async def operator_enable(
        name: BackendName, request: Request, payload: OperatorRequest | None = None
    ) -> list[BackendMonitor]:
        """Lift an operator hold or a controller cooldown, with a fresh window."""
        gateway: Gateway = request.app.state.gateway
        gateway.operator_enable(name, (payload or OperatorRequest()).reason)
        await gateway.save_interventions()
        return gateway.controller.stats()

    @app.post(
        "/v1/operator/models/{name}/release",
        response_model=ModelRelease,
        dependencies=[Depends(require_operator)],
        responses={
            404: {"description": "The model has no such version"},
            409: {"description": "The model already serves that version"},
            503: {
                "description": "The change was not made: it could not be saved,"
                " or the saved releases could not be read"
            },
        },
    )
    async def deploy_release(
        name: BackendName, payload: ReleaseRequest, request: Request
    ) -> ModelRelease:
        """Deploy a version to a model. The controller watches it, and rolls it
        back if it fails before it is confirmed. Replaces any fault set with
        /v1/faults."""
        gateway: Gateway = request.app.state.gateway
        try:
            return await gateway.deploy_release(name, payload.version, payload.reason)
        except UnknownVersion:
            raise HTTPException(
                404, f"{name} has no version {payload.version}"
            ) from None
        except AlreadyServing:
            raise HTTPException(
                409, f"{name} already serves {payload.version}"
            ) from None
        except ReleaseNotSaved:
            raise HTTPException(
                503, "The release change could not be saved; nothing changed"
            ) from None
        except ReleaseSaveUnknown:
            raise HTTPException(503, UNKNOWN_SAVE) from None
        except ReleasesNotLoaded:
            raise HTTPException(503, NOT_LOADED) from None

    @app.post(
        "/v1/operator/models/{name}/rollback",
        response_model=ModelRelease,
        dependencies=[Depends(require_operator)],
        responses={
            409: {"description": "The model has no version to roll back to"},
            503: {
                "description": "The change was not made: it could not be saved,"
                " or the saved releases could not be read"
            },
        },
    )
    async def rollback_release(
        name: BackendName, request: Request, payload: OperatorRequest | None = None
    ) -> ModelRelease:
        """Put a model back on its rollback target, the last version known to
        be good."""
        gateway: Gateway = request.app.state.gateway
        try:
            return await gateway.rollback_release(
                name, (payload or OperatorRequest()).reason
            )
        except NoRollbackTarget:
            raise HTTPException(409, f"{name} has no version to roll back to") from None
        except ReleaseNotSaved:
            raise HTTPException(
                503, "The release change could not be saved; nothing changed"
            ) from None
        except ReleaseSaveUnknown:
            raise HTTPException(503, UNKNOWN_SAVE) from None
        except ReleasesNotLoaded:
            raise HTTPException(503, NOT_LOADED) from None

    @app.get(
        "/v1/operator/escalation",
        response_model=EscalationState,
        dependencies=[Depends(require_operator)],
    )
    async def get_escalation(request: Request) -> EscalationState:
        """The escalation signal and thresholds now in force."""
        gateway: Gateway = request.app.state.gateway
        return gateway.escalation_state()

    @app.post(
        "/v1/operator/escalation",
        response_model=EscalationState,
        dependencies=[Depends(require_operator)],
        responses={409: {"description": "No probe scorer is installed"}},
    )
    async def set_escalation(
        payload: EscalationRequest, request: Request
    ) -> EscalationState:
        """Pick the escalation signal (`off`, `token_confidence` or `probe`)
        without a restart, and optionally its threshold. Lost on restart."""
        gateway: Gateway = request.app.state.gateway
        try:
            return gateway.set_escalation(payload)
        except NoProbeScorer:
            raise HTTPException(
                409, "No probe scorer is installed, so the probe signal can't be used"
            ) from None

    @app.post(
        "/v1/operator/models/{name}/canary",
        response_model=ModelRelease,
        dependencies=[Depends(require_operator)],
        responses={
            404: {"description": "The model has no such version"},
            409: {
                "description": "The model serves that version or already runs it"
                " at that share, or its release is under watch"
            },
            503: {
                "description": "The change was not made: it could not be saved,"
                " or the saved releases could not be read"
            },
        },
    )
    async def set_canary(
        name: BackendName, payload: CanaryRequest, request: Request
    ) -> ModelRelease:
        """Send `percent` percent of requests to another version of a model,
        picked by request ID. Canary calls never reach the controller or the
        release watch; if they keep failing, the gateway stops the canary.
        Promote it by deploying its version with /release."""
        gateway: Gateway = request.app.state.gateway
        try:
            return await gateway.set_canary(
                name, payload.version, payload.percent, payload.reason
            )
        except UnknownVersion:
            raise HTTPException(
                404, f"{name} has no version {payload.version}"
            ) from None
        except AlreadyServing:
            raise HTTPException(
                409, f"{name} already runs {payload.version} at that share"
            ) from None
        except Watching:
            raise HTTPException(
                409, f"{name} is under watch; wait for it to be confirmed"
            ) from None
        except ReleaseNotSaved:
            raise HTTPException(
                503, "The release change could not be saved; nothing changed"
            ) from None
        except ReleaseSaveUnknown:
            raise HTTPException(503, UNKNOWN_SAVE) from None
        except ReleasesNotLoaded:
            raise HTTPException(503, NOT_LOADED) from None

    @app.post(
        "/v1/operator/models/{name}/canary/stop",
        response_model=ModelRelease,
        dependencies=[Depends(require_operator)],
        responses={
            409: {"description": "The model runs no canary"},
            503: {
                "description": "The change was not made: it could not be saved,"
                " or the saved releases could not be read"
            },
        },
    )
    async def stop_canary(
        name: BackendName, request: Request, payload: OperatorRequest | None = None
    ) -> ModelRelease:
        """End a model's canary: every request gets its release again."""
        gateway: Gateway = request.app.state.gateway
        try:
            return await gateway.stop_canary(
                name, (payload or OperatorRequest()).reason
            )
        except NoCanary:
            raise HTTPException(409, f"{name} runs no canary") from None
        except ReleaseNotSaved:
            raise HTTPException(
                503, "The release change could not be saved; nothing changed"
            ) from None
        except ReleaseSaveUnknown:
            raise HTTPException(503, UNKNOWN_SAVE) from None
        except ReleasesNotLoaded:
            raise HTTPException(503, NOT_LOADED) from None

    @app.post(
        "/v1/faults",
        response_model=BackendConfig,
        dependencies=[Depends(require_operator)],
        responses={409: {"description": "The model is not a mock"}},
    )
    async def set_fault(payload: FaultRequest, request: Request) -> BackendConfig:
        """Set a simulated fault on a mock model while it runs. Lost on restart;
        the Compose overrides set faults at startup."""
        gateway: Gateway = request.app.state.gateway
        try:
            return gateway.set_fault(payload)
        except NotAMock:
            raise HTTPException(409, f"{payload.model} is not a mock model") from None

    @app.post(
        "/v1/faults/jev",
        response_model=JevFaultConfig,
        dependencies=[Depends(require_operator)],
        responses={409: {"description": "Jev is real, not the mock"}},
    )
    async def set_jev_fault(
        payload: JevFaultRequest, request: Request
    ) -> JevFaultConfig:
        """Set a simulated fault on the mock Jev router while it runs: `outage`
        makes calls fail, `slow` holds them for `seconds` more. Lost on restart."""
        gateway: Gateway = request.app.state.gateway
        try:
            return gateway.set_jev_fault(payload)
        except NotAMock:
            raise HTTPException(409, "Jev is real, not the mock") from None

    @app.get("/v1/faults/runs", response_model=ChaosOverview)
    async def list_runs(request: Request) -> ChaosOverview:
        """The chaos scenarios, the active run and the recent runs. No token:
        it shows what a run measured, and changes nothing."""
        gateway: Gateway = request.app.state.gateway
        return gateway.chaos.overview()

    @app.post(
        "/v1/faults/runs",
        response_model=FaultRun,
        dependencies=[Depends(require_operator)],
        responses={
            404: {"description": "No scenario has that id"},
            409: {"description": "A run is active, or the scenario cannot run here"},
        },
    )
    async def start_run(payload: StartRunRequest, request: Request) -> FaultRun:
        """Start a chaos scenario for `duration_seconds`. The run clears its
        faults when the time is up; one run at a time."""
        gateway: Gateway = request.app.state.gateway
        try:
            return gateway.chaos.start(payload.scenario, payload.duration_seconds)
        except UnknownScenario:
            raise HTTPException(404, f"No scenario {payload.scenario}") from None
        except RunActive as exc:
            raise HTTPException(409, f"Run {exc} is still active") from None
        except ScenarioUnavailable as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete(
        "/v1/faults/runs/active",
        response_model=FaultRun,
        dependencies=[Depends(require_operator)],
        responses={404: {"description": "No run is active"}},
    )
    async def stop_run(request: Request) -> FaultRun:
        """End the active run now and clear its faults."""
        gateway: Gateway = request.app.state.gateway
        try:
            return gateway.chaos.stop()
        except NoActiveRun:
            raise HTTPException(404, "No run is active") from None

    # Internal only: Caddy does not proxy /metrics, and it stays out of /v1 and
    # the OpenAPI docs. Prometheus scrapes it on the Compose network.
    @app.get("/metrics", include_in_schema=False)
    async def metrics(request: Request) -> Response:
        """Serve the Prometheus metrics (internal; Caddy does not proxy this path)."""
        gateway: Gateway = request.app.state.gateway
        return Response(gateway.metrics.render(), media_type=CONTENT_TYPE_LATEST)

    return app


def _finite(value: Any) -> Any:
    """Copy `value` with each non-finite float replaced by its text."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_finite(item) for item in value]
    return value


app = create_app()
