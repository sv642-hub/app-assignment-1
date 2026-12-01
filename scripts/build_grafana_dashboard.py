# ruff: noqa: E501
"""Writes the two dashboards Grafana loads, in grafana/dashboards/:
smart-gateway-summary.json (embedded in the app) and smart-gateway.json (the
full one).

The JSON is generated so panels stay short to edit here and the file stays
consistent. Edit this script, run it, and commit both. `--check` fails if the
committed JSON differs (CI runs it through tests/test_grafana.py).

    uv run python scripts/build_grafana_dashboard.py [--check]
"""

import json
import sys
from pathlib import Path

from app_assignment_1.metrics_catalog import load_catalog

DASHBOARDS = Path(__file__).resolve().parents[1] / "grafana/dashboards"
PROM = {"type": "prometheus", "uid": "prometheus"}
PG = {"type": "grafana-postgresql-datasource", "uid": "postgres"}
R = "$__rate_interval"
MODEL = 'model=~"$model"'
# Targets, models and PromQL come from the metrics catalog (config/metrics.yaml);
# the panels here only choose the layout and which window each one reads.
CATALOG = load_catalog()
SLO_AVAILABILITY = CATALOG.target_value("availability")
SMALL, LARGE = CATALOG.models["small"], CATALOG.models["large"]
SMALL_TARGET_S = CATALOG.target_value("answer_latency_p95_seconds", "small")
LARGE_TARGET_S = CATALOG.target_value("answer_latency_p95_seconds", "large")
AVAILABILITY_PCT = f"{SLO_AVAILABILITY * 100:g}"
SMALL_S, LARGE_S = f"{SMALL_TARGET_S:g}", f"{LARGE_TARGET_S:g}"


def cat(name: str, window: str = R, fn: str = "rate", model: str | None = None) -> str:
    """The catalog's PromQL for one metric, for this window and function."""
    return CATALOG.render(name, window, fn, model)  # type: ignore[arg-type]


def about(name: str) -> str:
    """The catalog's description of a metric, for a panel's help text."""
    return " ".join(CATALOG.metrics[name].description.split())


_panels: list[dict] = []
_next_id = 1
_cursor = {"x": 0, "y": 0, "row_h": 0}


def _place(w: int, h: int) -> dict:
    """Return the grid position for the next panel of the given size."""
    c = _cursor
    if c["x"] + w > 24:
        c["x"], c["y"], c["row_h"] = 0, c["y"] + c["row_h"], 0
    pos = {"x": c["x"], "y": c["y"], "w": w, "h": h}
    c["x"] += w
    c["row_h"] = max(c["row_h"], h)
    return pos


def _add(panel: dict, w: int, h: int) -> None:
    """Append a panel to the dashboard being built."""
    global _next_id
    panel["id"] = _next_id
    _next_id += 1
    panel["gridPos"] = _place(w, h)
    _panels.append(panel)


def _reset() -> None:
    """Start an empty dashboard."""
    global _next_id
    _panels.clear()
    _next_id = 1
    _cursor.update(x=0, y=0, row_h=0)


def row(title: str) -> None:
    """Add a section heading row."""
    c = _cursor
    c["x"], c["y"], c["row_h"] = 0, c["y"] + c["row_h"], 0
    _add({"type": "row", "title": title, "collapsed": False, "panels": []}, 24, 1)
    c["y"] += 1
    c["row_h"] = 0


def _prom(exprs: list[tuple[str, str]], instant: bool = False) -> list[dict]:
    """Return a Prometheus query target."""
    return [
        {
            "datasource": PROM,
            "refId": chr(65 + i),
            "expr": expr,
            "legendFormat": legend,
            "instant": instant,
            "range": not instant,
        }
        for i, (expr, legend) in enumerate(exprs)
    ]


def _sql(sql: str, fmt: str) -> list[dict]:
    """Return a Postgres query target."""
    return [
        {
            "datasource": PG,
            "refId": "A",
            "format": fmt,
            "rawQuery": True,
            "editorMode": "code",
            "rawSql": sql,
        }
    ]


def _steps(*pairs: tuple[str, float | None]) -> dict:
    """Return threshold steps for a panel."""
    return {
        "mode": "absolute",
        "steps": [{"color": c, "value": v} for c, v in pairs],
    }


def timeseries(
    title, exprs, unit="short", w=8, h=8, stack=False, desc="", minimum=None,
    maximum=None, thresholds=None, bars=False,
):  # fmt: skip
    """Add a time-series panel for Prometheus queries."""
    custom = {
        "lineWidth": 1 if stack or bars else 2,
        "fillOpacity": 25 if stack or bars else 0,
        "showPoints": "never",
        "spanNulls": False,
        "stacking": {"mode": "normal" if stack else "none", "group": "A"},
        "drawStyle": "bars" if bars else "line",
    }
    if thresholds:
        custom["thresholdsStyle"] = {"mode": "line"}
    defaults = {"unit": unit, "custom": custom}
    if minimum is not None:
        defaults["min"] = minimum
    if maximum is not None:
        defaults["max"] = maximum
    if thresholds:
        defaults["thresholds"] = thresholds
    _add(
        {
            "type": "timeseries",
            "title": title,
            "description": desc,
            "datasource": PROM,
            "targets": _prom(exprs),
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": {
                "legend": {"displayMode": "list", "placement": "bottom"},
                "tooltip": {"mode": "multi", "sort": "desc"},
            },
        },
        w,
        h,
    )  # fmt: skip


def stat(title, expr, unit="short", w=4, h=4, desc="", thresholds=None,
         mappings=None, decimals=None):  # fmt: skip
    """Add a single-value panel."""
    defaults: dict = {
        "unit": unit,
        "thresholds": thresholds or _steps(("blue", None)),
        "mappings": mappings or [],
    }
    if decimals is not None:
        defaults["decimals"] = decimals
    _add(
        {
            "type": "stat",
            "title": title,
            "description": desc,
            "datasource": PROM,
            "targets": _prom([(expr, "")], instant=True),
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": {"colorMode": "value", "graphMode": "none",
                        "reduceOptions": {"calcs": ["lastNotNull"]}},
        },
        w,
        h,
    )  # fmt: skip


def prom_table(title, expr, w=8, h=8, desc=""):
    """Add a table panel for a Prometheus query."""
    _add(
        {
            "type": "table",
            "title": title,
            "description": desc,
            "datasource": PROM,
            "targets": [{**_prom([(expr, "")], instant=True)[0], "format": "table"}],
            "fieldConfig": {"defaults": {}, "overrides": []},
            "options": {"showHeader": True},
            "transformations": [
                {"id": "organize",
                 "options": {"excludeByName": {"Time": True, "Value": True,
                                               "__name__": True, "job": True,
                                               "instance": True}}}
            ],
        },
        w,
        h,
    )  # fmt: skip


def sql_table(title, sql, w=12, h=8, desc=""):
    """Add a table panel for a Postgres query."""
    _add(
        {
            "type": "table",
            "title": title,
            "description": desc,
            "datasource": PG,
            "targets": _sql(sql, "table"),
            "fieldConfig": {"defaults": {}, "overrides": []},
            "options": {"showHeader": True},
        },
        w,
        h,
    )


def sql_series(title, sql, w=12, h=8, desc="", stack=True, interval=None):
    """Add a time-series panel for a Postgres query."""
    _add(
        {
            **({"interval": interval} if interval else {}),
            "type": "timeseries",
            "title": title,
            "description": desc,
            "datasource": PG,
            "targets": _sql(sql, "time_series"),
            "fieldConfig": {
                "defaults": {
                    "decimals": 0,
                    "min": 0,
                    "custom": {
                        "drawStyle": "bars",
                        "fillOpacity": 60,
                        "stacking": {"mode": "normal" if stack else "none",
                                     "group": "A"},
                    }
                },
                "overrides": [],
            },
            "options": {"legend": {"displayMode": "list", "placement": "bottom"}},
        },
        w,
        h,
    )  # fmt: skip


def sql_bars(title, sql, w=12, h=8, desc=""):
    """Add a bar chart panel for a Postgres query."""
    _add(
        {
            "type": "barchart",
            "title": title,
            "description": desc,
            "datasource": PG,
            "targets": _sql(sql, "table"),
            "fieldConfig": {"defaults": {"unit": "percent", "min": 0, "max": 100},
                            "overrides": []},
            "options": {"xField": "order", "showValue": "always",
                        "legend": {"displayMode": "list"}},
        },
        w,
        h,
    )  # fmt: skip


def model_health(w: int, h: int) -> None:
    """Add the per-model health panels."""
    _add(
        {
            "type": "state-timeline",
            "title": "Model health (controller)",
            "datasource": PROM,
            "targets": _prom([("gateway_model_disabled", "{{model}}")]),
            "fieldConfig": {
                "defaults": {
                    "mappings": [{"type": "value", "options": {
                        "0": {"text": "serving", "color": "green"},
                        "1": {"text": "disabled", "color": "red"}}}],
                    "custom": {"fillOpacity": 70},
                },
                "overrides": [],
            },
            "options": {"showValue": "never", "mergeValues": True,
                        "legend": {"showLegend": False}},
        },
        w,
        h,
    )  # fmt: skip


def interventions(title: str, where: str = "", desc: str = "") -> None:
    """Counted from the saved interventions, so each event is one whole bar. A
    Prometheus increase() over a short step showed no data. Empty minutes are
    filled with 0, or a lone bar stretches over its neighbours."""
    sql_series(
        title,
        "SELECT $__timeGroupAlias(at, $__interval, 0), "
        "action || ' ' || backend AS metric, count(*) AS value "
        f"FROM interventions WHERE $__timeFilter(at){where} "
        "GROUP BY 1, 2 ORDER BY 1",
        desc=desc,
        interval="1m",
    )  # fmt: skip


def quantiles(metric: str, by: str, selector: str = "") -> list[tuple[str, str]]:
    """p50, p90, p95 and p99 of a histogram, one line each per `by` value."""
    out = []
    for q, name in ((0.5, "p50"), (0.9, "p90"), (0.95, "p95"), (0.99, "p99")):
        inner = f"sum by (le, {by}) (rate({metric}_bucket{selector}[{R}]))"
        out.append((f"histogram_quantile({q}, {inner})", f"{name} {{{{{by}}}}}"))
    return out


def percentiles(metric: str, by: str, selector: str, wanted) -> list[tuple[str, str]]:
    """One line per percentile in `wanted` and `by` value."""
    return [
        pair for pair in quantiles(metric, by, selector)
        if pair[1].split(" ")[0] in wanted
    ]  # fmt: skip


OPEN_ROWS = ("Overview", "Latency")


def _fold(panels: list[dict]) -> list[dict]:
    """Collapse every row except OPEN_ROWS: a collapsed row keeps its panels
    inside it, and Grafana shows them when the row is clicked."""
    out: list[dict] = []
    current: dict | None = None
    for panel in panels:
        if panel["type"] == "row":
            current = panel
            current["collapsed"] = panel["title"] not in OPEN_ROWS
            out.append(panel)
        elif current is not None and current["collapsed"]:
            current["panels"].append(panel)
        else:
            out.append(panel)
    return out


def _zero(expr: str) -> str:
    """Count a missing series as 0. The gateway exposes a counter only after its
    first increment, so in an all-503 outage there is no answered series."""
    return f"(({expr}) or vector(0))"


def _answered(w: str, fn: str = "rate") -> str:
    """Return the query for the share of requests answered."""
    return _zero(f"sum({fn}(gateway_chat_requests_total[{w}]))")


def _unavailable(w: str, fn: str = "rate") -> str:
    """Return the query for the share of requests unavailable."""
    return _zero(f"sum({fn}(gateway_chat_unavailable_total[{w}]))")


def gateway_stat(w: int) -> None:
    """Add the gateway status panel."""
    stat("Gateway", 'up{job="gateway"}', w=w,
         mappings=[{"type": "value", "options": {
             "0": {"text": "DOWN", "color": "red"},
             "1": {"text": "UP", "color": "green"}}}])  # fmt: skip


def disabled_stat(w: int) -> None:
    """Add the disabled-models panel."""
    stat("Models disabled", "sum(gateway_model_disabled)", w=w,
         thresholds=_steps(("green", None), ("red", 1)),
         desc="Models the controller has switched off right now.")  # fmt: skip


def traffic_stat(w: int) -> None:
    """Add the traffic panel."""
    stat("Requests per second", f"{_answered(R)} + {_unavailable(R)}",
         unit="reqps", w=w, decimals=2,
         desc="Answered requests plus 503s.")  # fmt: skip


def answered_stat(w: int) -> None:
    """Add the answered-requests panel."""
    stat("Answered, no 503", cat("chat_availability", "$__range", "increase"),
         unit="percentunit", w=w, decimals=2,
         thresholds=_steps(("red", None), ("orange", 0.98),
                           ("green", SLO_AVAILABILITY)),
         desc="Share of requests answered without a 503 in the selected time "
              f"range. Target {AVAILABILITY_PCT}%.")  # fmt: skip


def traffic_by_model(w: int, h: int) -> None:
    """Add the traffic-by-model panel."""
    timeseries("Requests per second by model",
               [(f"sum by (model) (rate(gateway_chat_requests_total[{R}]))",
                 "{{model}}"),
                (_unavailable(R), "503")], unit="reqps", stack=True,
               minimum=0, w=w, h=h)  # fmt: skip


def burn(window: str) -> str:
    """How fast `window` spends the availability error budget."""
    return cat("error_budget_burn_rate", window)


def build_summary() -> dict:
    """Eight panels for the app's Metrics screen: is it up, how fast, which
    model answers, did the controller act, are the replies good."""
    _reset()
    gateway_stat(6)
    disabled_stat(6)
    traffic_stat(6)
    answered_stat(6)
    timeseries(
        "Latency p95 by model",
        percentiles("gateway_chat_answer_latency_seconds", "model", "", ("p95",)),
        unit="s", w=12, h=7, minimum=0,
        desc="Whole gateway time for answered requests.",
    )  # fmt: skip
    traffic_by_model(12, 7)
    model_health(12, 7)
    timeseries(
        "Reply quality by model",
        [(cat("format_check_pass_ratio"), "format passed {{model}}"),
         (cat("semantic_agreement_ratio"), "agrees with Jev {{model}}")],
        unit="percentunit", w=12, h=7, minimum=0, maximum=1,
        desc="Share of replies that passed the format check, and share whose "
             "intent matched Jev's. Agreement is not a measure of accuracy.",
    )  # fmt: skip
    return _dashboard(
        "smart-gateway-summary", "Smart AI Gateway summary", list(_panels), []
    )


def build() -> dict:
    # --- Overview ---------------------------------------------------------
    """Build the full dashboard as a dict."""
    _reset()
    row("Overview")
    gateway_stat(6)
    disabled_stat(6)
    stat("In flight now", "gateway_chat_in_flight", w=6,
         thresholds=_steps(("green", None), ("orange", 5), ("red", 20)),
         desc="Requests being handled right now.")  # fmt: skip
    traffic_stat(6)
    answered_stat(8)
    stat("Error budget left", cat("error_budget_left", "$__range", "increase"),
         unit="percentunit", w=8, decimals=0,
         thresholds=_steps(("red", None), ("orange", 0.25), ("green", 0.5)),
         desc=about("error_budget_left"))  # fmt: skip
    stat("Jev calls", "sum(increase(gateway_jev_answered_calls_total[$__range]))",
         w=8, decimals=0, desc="Answered Jev calls in the time range.")  # fmt: skip

    # --- Golden signals ---------------------------------------------------
    row("Latency")
    timeseries(
        "Request latency by model (p50 and p95)",
        percentiles("gateway_chat_answer_latency_seconds", "model",
                    f"{{{MODEL}}}", ("p50", "p95")),
        unit="s", w=24, minimum=0,
        desc="Whole gateway time for answered requests: Jev, model, checks.",
    )  # fmt: skip

    row("Latency detail")
    timeseries(
        "Request latency percentiles by model",
        quantiles("gateway_chat_answer_latency_seconds", "model",
                  f"{{{MODEL}}}"),
        unit="s", w=12, minimum=0,
        desc="Whole gateway time for answered requests: Jev, model, checks.",
    )  # fmt: skip
    timeseries(
        "Qwen call latency percentiles by model",
        quantiles("gateway_backend_call_latency_seconds", "model",
                  f'{{{MODEL},outcome="ok"}}'),
        unit="s", w=12, minimum=0,
        desc="Only the call to the model, so Jev time is not mixed in.",
    )  # fmt: skip
    timeseries(
        "Request latency percentiles, all requests incl. 503s",
        [(cat("request_latency_p95_seconds") if q == 0.95 else
          f"histogram_quantile({q}, sum by (le) "
          f"(rate(gateway_chat_latency_seconds_bucket[{R}])))", name)
         for q, name in ((0.5, "p50"), (0.9, "p90"), (0.95, "p95"),
                         (0.99, "p99"))],
        unit="s", w=12, minimum=0,
        desc="Request latency, not split by model. 503s are in this "
             "histogram. The p95 line is the one ChatLatencyHigh alerts on "
             f"({CATALOG.target_value('request_latency_p95_alert_seconds'):g} s); it is not the answer latency the 2 s and 4 s targets use.",
    )  # fmt: skip
    timeseries(
        "Request latency percentiles by route",
        quantiles("gateway_chat_answer_latency_seconds", "route"),
        unit="s", w=12, minimum=0,
        desc="standard and complex routes, whichever model answered.",
    )  # fmt: skip

    row("Traffic, errors, saturation")
    traffic_by_model(8, 8)
    timeseries("Requests per second by route",
               [(f"sum by (route) (rate(gateway_chat_requests_total[{R}]))",
                 "{{route}}"),
                (_unavailable(R), "503")], unit="reqps", stack=True,
               minimum=0)  # fmt: skip
    timeseries("Escalation rate and large-model share",
               [(cat("escalation_rate"), "escalation rate (routed complex)"),
                (cat("large_model_share"), "large-model share (answered by large)")],
               unit="percentunit", minimum=0, maximum=1,
               desc="Escalation is the router's decision: the complex route. "
                    "The large-model share is who answered. They differ while "
                    "a model is disabled or a call falls back to the other model.")  # fmt: skip
    timeseries("503 rate (no backend could answer)",
               [(f"sum(rate(gateway_chat_unavailable_total[{R}]))", "503s")],
               unit="reqps", minimum=0)  # fmt: skip
    timeseries("Qwen call errors by model and code",
               [(f"sum by (model, error) "
                 f"(rate(gateway_backend_errors_total[{R}]))",
                 "{{model}} {{error}}")], unit="ops", minimum=0)  # fmt: skip
    timeseries("Jev fallbacks by reason",
               [(f"sum by (reason) (rate(gateway_jev_fallbacks_total[{R}]))",
                 "{{reason}}")], unit="ops", stack=True, minimum=0,
               desc="Requests routed by the rule router instead of Jev.")  # fmt: skip
    timeseries("In-flight requests (saturation)",
               [("gateway_chat_in_flight", "in flight"),
                ("max_over_time(gateway_chat_in_flight[1m])", "max, last minute")],
               minimum=0,
               desc="A hung call is invisible in latency histograms until it "
                    "ends. It shows here while it is still waiting.")  # fmt: skip
    timeseries("Slowest failed Qwen calls (p99)",
               [(f"histogram_quantile(0.99, sum by (le, model) (rate("
                 f'gateway_backend_call_latency_seconds_bucket{{outcome="failed"}}'
                 f"[{R}])))", "{{model}}")], unit="s", minimum=0,
               desc="How long failing calls take before they give up.")  # fmt: skip
    timeseries("Qwen calls: attempted vs completed vs failed",
               [(f"sum by (model) (rate(gateway_backend_calls_attempted_total[{R}]))",
                 "attempted {{model}}"),
                (f"sum by (model) (rate(gateway_backend_calls_completed_total[{R}]))",
                 "completed {{model}}"),
                (f"sum by (model) (rate(gateway_backend_calls_failed_total[{R}]))",
                 "failed {{model}}")], unit="ops", minimum=0)  # fmt: skip

    # --- SLO ----------------------------------------------------------------
    row("SLOs and error budget")
    timeseries(f"Availability burn rate (target {AVAILABILITY_PCT}% answered)",
               [(burn("5m"), "5 minutes"), (burn("1h"), "1 hour"),
                (burn("6h"), "6 hours")], minimum=0,
               thresholds=_steps(("green", None), ("red", 1)),
               desc="1 spends the 1% allowance at exactly the budgeted pace. "
                    "Above 1 the budget runs out early.")  # fmt: skip
    timeseries(
        f"p95 latency vs target (small {SMALL_S} s, large {LARGE_S} s)",
        [(cat("answer_latency_p95_seconds", model="small"),
          f"{SMALL} p95 (target {SMALL_S} s)"),
         (cat("answer_latency_p95_seconds", model="large"),
          f"{LARGE} p95 (target {LARGE_S} s)")],
        unit="s", minimum=0,
        thresholds=_steps(("green", None), ("red", LARGE_TARGET_S)),
        desc="Answer latency p95: answered requests only, 503s left out. The "
             "line is the larger target. The targets are proposals picked "
             "from medians, not measured p95s.",
    )  # fmt: skip
    timeseries(
        "Share of requests under the latency target",
        [(cat("answer_latency_within_target", model="small"),
          f"{SMALL} under {SMALL_S} s"),
         (cat("answer_latency_within_target", model="large"),
          f"{LARGE} under {LARGE_S} s")],
        unit="percentunit", minimum=0, maximum=1,
    )  # fmt: skip
    # --- Quality ------------------------------------------------------------
    row("Reply quality")
    timeseries("Format check pass rate by model",
               [(cat("format_check_pass_ratio"), "{{model}}")],
               unit="percentunit", minimum=0, maximum=1,
               desc=about("format_check_pass_ratio"))  # fmt: skip
    timeseries("Qwen vs Jev intent agreement by model",
               [(cat("semantic_agreement_ratio"), "{{model}}")],
               unit="percentunit", minimum=0, maximum=1,
               desc="The model's intent label against Jev's intent answer for "
                    "the same message. There is one Jev call per request, made "
                    "before the model; Jev does not score the model's reply.")  # fmt: skip
    timeseries("Semantic window: disagreement and coverage",
               [(cat("semantic_disagreement_rate"), "disagreement {{model}}"),
                ("gateway_semantic_coverage", "coverage {{model}}")],
               unit="percentunit", minimum=0, maximum=1,
               desc="From the semantic monitor window, as the controller sees it.")  # fmt: skip
    timeseries("Semantic samples: agree, disagree, no signal",
               [(f"sum by (sample) (rate(gateway_semantic_samples_total[{R}]))",
                 "{{sample}}")], unit="ops", stack=True, minimum=0)  # fmt: skip
    timeseries("Replies by source",
               [(f"sum by (reply_source) (rate(gateway_chat_requests_total[{R}]))",
                 "{{reply_source}}")], unit="reqps", stack=True, minimum=0,
               desc="format_fallback means the model's reply failed the check.")  # fmt: skip
    timeseries("Replies repaired by the gateway",
               [(f"sum by (model) (rate(gateway_uncarded_facts_dropped_total[{R}]))",
                 "facts dropped {{model}}"),
                (f"sum by (model) (rate(gateway_empty_unknown_filled_total[{R}]))",
                 "empty unknown filled {{model}}"),
                (f"sum by (model) (rate(gateway_semantic_not_compared_total[{R}]))",
                 "not compared {{model}}")], unit="ops", minimum=0)  # fmt: skip

    # --- Self healing -------------------------------------------------------
    row("Self-healing and releases")
    model_health(12, 6)
    timeseries("Monitor failure rate and window size",
               [(cat("monitor_failure_rate"), "failure rate {{model}}"),
                ("gateway_monitor_window_samples", "samples {{model}}")],
               w=12, h=6, minimum=0)  # fmt: skip
    interventions(
        "Controller interventions",
        desc="Disabled, re-enabled, rolled back and operator actions. "
             "The same events are marked on every graph.",
    )  # fmt: skip
    stat("Rollbacks", 'sum(increase(gateway_controller_interventions_total{'
         'action="rolled_back"}[$__range]))', w=3, h=7, decimals=0,
         thresholds=_steps(("green", None), ("orange", 1)))  # fmt: skip
    prom_table("Release now (per model)", "gateway_model_release == 1",
               w=9, h=7, desc="Version each model serves and whether the "
                              "release is stable, watching or rolled back.")  # fmt: skip
    stat("Slowest time to detect a fault",
         "histogram_quantile(1, sum by (le) (increase("
         "gateway_fault_detection_seconds_bucket[$__range])))",
         unit="s", w=4, h=7, decimals=1,
         thresholds=_steps(("green", None), ("orange", 30)),
         desc="Seconds from a model's first failure to the controller "
              "disabling it, the worst in the time range (upper bucket "
              "bound; no data when nothing was disabled). Orange above the "
              "30 s draft target. Semantic disables are not counted.")  # fmt: skip
    stat("Median time to detect a fault",
         "histogram_quantile(0.5, sum by (le) (increase("
         "gateway_fault_detection_seconds_bucket[$__range])))",
         unit="s", w=4, h=7, decimals=1,
         thresholds=_steps(("green", None), ("orange", 30)))  # fmt: skip
    prom_table("Time to detect a fault (per model and reason)",
               "sum by (model, reason) (increase(gateway_fault_detection_seconds_count"
               "[$__range])) > 0",
               w=8, h=7,
               desc="Faults the controller disabled a model for in the time "
                    "range, by reason: timeout (a hang), call_error, "
                    "format_failure or failure. Bucket detail is in the "
                    "gateway_fault_detection_seconds histogram.")  # fmt: skip
    timeseries("Time to detect a fault (average, per model and reason)",
               [("sum by (model, reason) (increase("
                 "gateway_fault_detection_seconds_sum[$__interval])) / "
                 "sum by (model, reason) (increase("
                 "gateway_fault_detection_seconds_count[$__interval]))",
                 "{{model}} {{reason}}")], unit="s", minimum=0, w=8, h=7)  # fmt: skip
    sql_table(
        "Time models stayed disabled",
        "WITH e AS (SELECT at, backend, action, "
        "lead(at) OVER (PARTITION BY backend ORDER BY at) AS next_at, "
        "lead(action) OVER (PARTITION BY backend ORDER BY at) AS next_action "
        "FROM interventions) "
        "SELECT at AS time, backend, "
        "round(extract(epoch FROM next_at - at)::numeric, 1) AS seconds_disabled, "
        "action AS disabled_by, next_action AS ended_by "
        "FROM e WHERE action IN ('disabled', 'operator_disabled') "
        "AND next_at IS NOT NULL AND $__timeFilter(at) ORDER BY at DESC LIMIT 100",
        desc="From the saved interventions: how long each disable lasted "
             "until the model was re-enabled or the next action.",
    )  # fmt: skip
    sql_table(
        "Release history",
        "SELECT at AS time, backend, action, from_version, version, actor, reason "
        "FROM model_releases WHERE $__timeFilter(at) ORDER BY at DESC LIMIT 100",
        desc="Deploys, confirmations and rollbacks.",
    )  # fmt: skip

    # --- Jev ----------------------------------------------------------------
    row("Jev: latency, cost and decisions")
    timeseries(
        "Jev call latency percentiles",
        [(f'histogram_quantile({q}, sum by (le) (rate('
          f'gateway_jev_call_latency_seconds_bucket{{outcome="ok"}}[{R}])))', name)
         for q, name in ((0.5, "p50"), (0.9, "p90"), (0.95, "p95"),
                         (0.99, "p99"))],
        unit="s", minimum=0, desc="Answered Jev calls. The timeout is 2 s by default.",
    )  # fmt: skip
    timeseries("Jev calls by outcome",
               [(f"sum by (outcome) (rate(gateway_jev_call_latency_seconds_count"
                 f"[{R}]))", "{{outcome}}")], unit="ops", stack=True, minimum=0,
               desc="ok, timeout or error. Calls skipped by the open circuit "
                    "breaker are in Jev fallbacks.")  # fmt: skip
    timeseries("Jev tokens per second",
               [(f"sum by (direction) (rate(gateway_jev_tokens_total[{R}]))",
                 "{{direction}}")], unit="short", stack=True, minimum=0,
               desc="Mock Jev reports 0 tokens.")  # fmt: skip
    timeseries("Jev skipped share (rule router used)",
               [(cat("jev_skipped_ratio"), "share of requests")],
               unit="percentunit", minimum=0, maximum=1, w=8,
               thresholds=_steps(("green", None),
                                 ("red", CATALOG.target_value("jev_skipped_alert"))),
               desc=about("jev_skipped_ratio"))  # fmt: skip
    stat("Jev tokens (range)",
         "sum(increase(gateway_jev_tokens_total[$__range]))", w=4, h=4, decimals=0)  # fmt: skip
    stat("Jev est. cost (range)",
         cat("jev_estimated_cost_usd", "$__range", "increase"),
         unit="currencyUSD", w=4, h=4, decimals=4,
         desc="Empty while APP_JEV_INPUT_PRICE_PER_MILLION_USD is unset.")  # fmt: skip
    stat("Jev est. cost per request (range)",
         cat("jev_cost_per_request_usd", "$__range", "increase"),
         unit="currencyUSD", w=4, h=4, decimals=6,
         desc=about("jev_cost_per_request_usd"))  # fmt: skip
    sql_series(
        "Jev route choice over time",
        "SELECT $__timeGroupAlias(finished_at, $__interval), choice AS metric, "
        "count(*) AS value FROM jev_assessments WHERE $__timeFilter(finished_at) "
        "AND question = 'route' AND status = 'ok' GROUP BY 1, 2 ORDER BY 1",
        desc="Which route Jev picked for each request.",
    )  # fmt: skip
    sql_bars(
        "Primacy bias: share of 'complex' by option order",
        "SELECT option_order[1] || '-first' AS \"order\", "
        "round(100.0 * count(*) FILTER (WHERE choice = 'complex') / count(*), 1) "
        "AS pct_complex FROM jev_assessments WHERE $__timeFilter(finished_at) "
        "AND question = 'route' AND status = 'ok' AND option_order IS NOT NULL "
        "GROUP BY 1 ORDER BY 1",
        desc="Jev's route choice split by which option was listed first. Live "
             "traffic uses one fixed order today (standard first), so only one "
             "bar appears until orders vary. If the two bars differ on the "
             "same messages, that is primacy bias.",
    )  # fmt: skip
    sql_table(
        "Primacy bias: route choices by option order",
        "SELECT option_order[1] || '-first' AS \"order\", choice, count(*) AS calls "
        "FROM jev_assessments WHERE $__timeFilter(finished_at) AND "
        "question = 'route' AND status = 'ok' AND option_order IS NOT NULL "
        "GROUP BY 1, 2 ORDER BY 1, 2", w=12,
    )  # fmt: skip
    # --- 1st vs 2nd Jev -----------------------------------------------------
    row("1st vs 2nd Jev (reply check)")
    stat("2nd Jev check", "max(gateway_reply_check_enabled)", w=4, h=4,
         mappings=[{"type": "value", "options": {
             "0": {"text": "OFF", "color": "gray"},
             "1": {"text": "ON", "color": "green"}}}],
         desc="Off by default: APP_JEV_REPLY_CHECK_ENABLED. When on, each "
              "answered request costs one extra Jev call, made after the reply "
              "is built, so customers never wait for it.")  # fmt: skip
    stat("2nd Jev calls (range)",
         "sum(increase(gateway_reply_check_latency_seconds_count[$__range]))",
         w=4, h=4, decimals=0)  # fmt: skip
    stat("2nd Jev tokens (range)",
         "sum(increase(gateway_reply_check_tokens_total[$__range]))",
         w=4, h=4, decimals=0, desc="Mock Jev reports 0 tokens.")  # fmt: skip
    stat("2nd Jev est. cost (range)",
         "sum(increase(gateway_reply_check_estimated_cost_usd_total[$__range]))",
         unit="currencyUSD", w=4, h=4, decimals=4,
         desc="Empty while APP_JEV_INPUT_PRICE_PER_MILLION_USD is unset. This "
              "is the extra cost of turning the check on.")  # fmt: skip
    timeseries("1st vs 2nd Jev agreement",
               [(f'sum by (question) (rate(gateway_reply_check_agreement_total{{'
                 f'result="agree"}}[{R}])) / '
                 f'sum by (question) (rate(gateway_reply_check_agreement_total{{'
                 f'result=~"agree|disagree"}}[{R}]))', "{{question}}")],
               unit="percentunit", minimum=0, maximum=1,
               desc="The first Jev call sees only the customer's message. The "
                    "second sees the message and the reply. Share of requests "
                    "where both picked the same route or intent. Requests "
                    "where either call gave no valid answer are left out "
                    "(see no signal below).")  # fmt: skip
    timeseries("Reply fit rate",
               [(f'sum(rate(gateway_reply_check_fit_total{{result="fits"}}'
                 f'[{R}])) / sum(rate(gateway_reply_check_fit_total{{'
                 f'result=~"fits|does_not_fit"}}[{R}]))', "fits")],
               unit="percentunit", minimum=0, maximum=1,
               desc="Share of checked replies the second Jev call judged to "
                    "answer the customer's message.")  # fmt: skip
    timeseries("Agreement results (route and intent)",
               [(f"sum by (question, result) (rate("
                 f"gateway_reply_check_agreement_total[{R}]))",
                 "{{question}} {{result}}")], unit="ops", stack=True,
               minimum=0)  # fmt: skip
    timeseries("2nd Jev call latency percentiles",
               [(f'histogram_quantile({q}, sum by (le) (rate('
                 f'gateway_reply_check_latency_seconds_bucket{{outcome="ok"}}'
                 f'[{R}])))', name)
                for q, name in ((0.5, "p50"), (0.95, "p95"))],
               unit="s", minimum=0,
               desc="Not on the customer's path: the check runs after the "
                    "reply is built.")  # fmt: skip
    timeseries("2nd Jev calls by outcome and skips",
               [(f"sum by (outcome) (rate("
                 f"gateway_reply_check_latency_seconds_count[{R}]))",
                 "{{outcome}}"),
                (f"sum by (reason) (rate(gateway_reply_check_skipped_total[{R}]))",
                 "skipped: {{reason}}")], unit="ops", stack=True, minimum=0,
               desc="Skipped: no first Jev answer, the reply was the format "
                    "fallback, the Jev circuit breaker was not closed, or too "
                    "many checks were already running.")  # fmt: skip
    sql_table(
        "Where the 1st and 2nd Jev intent disagree",
        "SELECT intent_first AS \"first (message only)\", intent_second AS "
        "\"second (message + reply)\", count(*) AS requests FROM jev_reply_checks "
        "WHERE $__timeFilter(finished_at) AND intent_agrees = false "
        "GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 20",
        w=12,
        desc="Most common intent pairs where the second call picked something "
             "else. Empty while the check is off.",
    )  # fmt: skip

    # --- Security -----------------------------------------------------------
    row("Security")
    timeseries("Operator route auth failures",
               [(f"sum by (reason) "
                 f"(increase(gateway_operator_auth_failures_total[{R}]))",
                 "{{reason}}")], bars=True, stack=True, minimum=0, w=12,
               desc="401 and 403 on /v1/operator and /v1/faults. Normally flat zero.")  # fmt: skip
    interventions("Operator actions", " AND action LIKE 'operator%'")

    return _dashboard(
        "smart-gateway", "Smart AI Gateway", _fold(_panels), [model_variable()]
    )


def model_variable() -> dict:
    """Return the model template variable."""
    return {
        "name": "model",
        "label": "Model",
        "type": "query",
        "datasource": PROM,
        "query": {
            "query": "label_values(gateway_chat_requests_total, model)",
            "refId": "model",
        },
        "definition": "label_values(gateway_chat_requests_total, model)",
        "refresh": 2,
        "multi": True,
        "includeAll": True,
        "allValue": ".+",
        "current": {"text": "All", "value": "$__all"},
    }


def _dashboard(uid: str, title: str, panels: list[dict], variables: list) -> dict:
    """Wrap panels and variables in a dashboard document."""
    return {
        "uid": uid,
        "title": title,
        "tags": ["smart-gateway"],
        "timezone": "browser",
        "schemaVersion": 39,
        "version": 1,
        "editable": False,
        "refresh": "30s",
        "time": {"from": "now-15m", "to": "now"},
        "graphTooltip": 1,
        "templating": {"list": variables},
        "annotations": {
            "list": [
                {
                    "name": "Controller interventions",
                    "enable": True,
                    "iconColor": "red",
                    "datasource": PG,
                    "target": {
                        "datasource": PG,
                        "refId": "Anno",
                        "format": "table",
                        "rawQuery": True,
                        "editorMode": "code",
                        "rawSql": "SELECT at AS time, backend || ': ' || action || "
                        "' (' || reason || ')' AS text, action AS tags "
                        "FROM interventions WHERE $__timeFilter(at) ORDER BY at",
                    },
                }
            ]
        },
        "panels": panels,
    }


def main() -> int:
    """Write the dashboard JSON files, or with `--check` fail if one is stale."""
    for name, make in (
        ("smart-gateway.json", build),
        ("smart-gateway-summary.json", build_summary),
    ):
        out = DASHBOARDS / name
        text_out = json.dumps(make(), indent=2) + "\n"
        if "--check" not in sys.argv:
            out.write_text(text_out)
            print(f"wrote {out}")
        elif not out.exists() or out.read_text() != text_out:
            print(f"{out} is out of date; run scripts/build_grafana_dashboard.py")
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
