#!/usr/bin/env python3
"""Static checks for the observability-as-code under infra/ (run by infra/validate.sh).

Fails (exit 1) when:

* a YAML config (Prometheus, rules, collector, Tempo, Loki, Alertmanager, Grafana
  provisioning, compose) does not parse, or a dashboard JSON is invalid / incomplete;
* an alert lacks a severity label, summary/description annotations, or a runbook_url
  pointing at docs/runbooks/<alert-name-in-kebab-case>.md that exists and has every
  required section;
* a PromQL expression (dashboards, alerts, recording rules) uses a metric that
  apps/api/app/metrics.py does not define (standard ``up``/``process_*`` excepted, plus
  the recording rules defined next to the alerts), or a label that metric does not have;
* the production supervisord config (infra/supervisord.conf) drifts from what the metrics
  and the worker rely on: the API must run one uvicorn worker, the Celery worker must use
  every switch in ``WORKER_ARGS`` (apps/api/app/worker/celery_app.py), and both programs
  must get ``PROMETHEUS_MULTIPROC_DIR``.

Needs only python3 and PyYAML. promtool checks live in validate.sh.
"""

from __future__ import annotations

import ast
import configparser
import json
import re
import sys
from pathlib import Path

try:
    import yaml
except ModuleNotFoundError:  # pragma: no cover - environment problem, not a finding
    sys.exit("validate: PyYAML is required (pip install pyyaml)")

ROOT = Path(__file__).resolve().parent.parent
INFRA = ROOT / "infra"
METRICS_PY = ROOT / "apps/api/app/metrics.py"
CELERY_APP_PY = ROOT / "apps/api/app/worker/celery_app.py"
SUPERVISORD_CONF = INFRA / "supervisord.conf"
RULES = INFRA / "grafana/alerts.yaml"
DASHBOARDS = INFRA / "grafana/dashboards"
RUNBOOKS = ROOT / "docs/runbooks"
RUNBOOK_BASE = "https://github.com/bhautik7/CiteRoute/blob/main/docs/runbooks/"
REQUIRED_DASHBOARDS = {"overview", "rag-pipeline", "routing-cost", "ingest"}
SEVERITIES = {"page", "ticket"}
RUNBOOK_SECTIONS = (
    "Symptom",
    "Impact",
    "Dashboards and queries",
    "Likely causes",
    "Diagnosis",
    "Mitigation",
    "Escalation",
    "Record",
)
YAML_FILES = (
    "infra/docker-compose.yml",
    "infra/prometheus.yml",
    "infra/grafana/alerts.yaml",
    "infra/grafana/alerts.test.yaml",
    "infra/otel-collector.yaml",
    "infra/tempo.yaml",
    "infra/loki.yaml",
    "infra/alertmanager.yml",
)
# Labels every scraped series may carry besides its own.
TARGET_LABELS = {"job", "instance"}
# Standard series not defined in metrics.py: Prometheus' own `up`, the process collector.
STANDARD_METRICS = {
    "up": set(),
    "process_resident_memory_bytes": set(),
    "process_virtual_memory_bytes": set(),
    "process_cpu_seconds_total": set(),
    "process_open_fds": set(),
    "process_max_fds": set(),
    "process_start_time_seconds": set(),
}
PROMQL_KEYWORDS = {
    "and", "or", "unless", "by", "without", "on", "ignoring", "group_left",
    "group_right", "offset", "bool", "inf", "nan", "atan2",
}  # fmt: skip

errors: list[str] = []


def fail(msg: str) -> None:
    errors.append(msg)


# -- metric catalogue from metrics.py -------------------------------------------------


def defined_metrics() -> dict[str, set[str]]:
    """{exposed series name: label names} parsed (AST) from apps/api/app/metrics.py."""
    tree = ast.parse(METRICS_PY.read_text())
    out: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        kind = node.func.id
        if kind not in {"Counter", "Histogram", "Gauge", "GaugeMetricFamily"}:
            continue
        if not node.args or not isinstance(node.args[0], ast.Constant):
            continue
        name = str(node.args[0].value)
        label_node = node.args[2] if len(node.args) > 2 else None
        for kw in node.keywords:
            if kw.arg in {"labels", "labelnames"}:
                label_node = kw.value
        labels: set[str] = set()
        if isinstance(label_node, (ast.List, ast.Tuple)):
            labels = {str(e.value) for e in label_node.elts if isinstance(e, ast.Constant)}
        if kind == "Histogram":
            out[f"{name}_bucket"] = labels | {"le"}
            out[f"{name}_sum"] = labels
            out[f"{name}_count"] = labels
        else:
            out[name] = labels
    return out


# -- PromQL scanning -------------------------------------------------------------------

SELECTOR = re.compile(r"([a-zA-Z_:][\w:]*)?\s*\{([^{}]*)\}")
LABEL_KEY = re.compile(r"([a-zA-Z_]\w*)\s*(=~|!~|!=|=)\s*\"")


def scan_expr(expr: str, where: str, catalogue: dict[str, set[str]]) -> None:
    # Grafana variables: $__rate_interval, ${job}, $job
    text = re.sub(r"\$\{?\w+\}?", "VAR", expr)
    # selectors: check label keys against the metric's labels
    for name, body in SELECTOR.findall(text):
        keys = {k for k, _ in LABEL_KEY.findall(body)}
        if not name:
            if "__name__" not in keys:
                fail(f"{where}: selector without a metric name: {{{body}}}")
            continue
        if name in PROMQL_KEYWORDS or name in {"by", "without", "on", "ignoring"}:
            continue
        allowed = catalogue.get(name)
        if allowed is not None:
            unknown = keys - allowed - TARGET_LABELS
            if unknown:
                fail(f"{where}: {name} has no label(s) {sorted(unknown)} (has {sorted(allowed)})")
    stripped = re.sub(r"\"(?:[^\"\\]|\\.)*\"", '""', text)  # strings
    stripped = re.sub(r"\{[^{}]*\}", "", stripped)  # matchers
    stripped = re.sub(r"\[[^\]]*\]", "", stripped)  # ranges / subqueries
    stripped = re.sub(
        r"\b(by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)", "", stripped
    )
    for m in re.finditer(r"(?<![\w.:])([a-zA-Z_:][\w:]*)(\s*\()?", stripped):
        ident, call = m.group(1), m.group(2)
        if call or ident in PROMQL_KEYWORDS or ident == "VAR":
            continue
        if re.fullmatch(r"\d+[smhdwy]", ident):
            continue
        if ident not in catalogue:
            fail(f"{where}: unknown metric {ident!r} (not in apps/api/app/metrics.py)")


# -- checks ----------------------------------------------------------------------------


def load_yaml(rel: str) -> object:
    path = ROOT / rel
    if not path.exists():
        fail(f"{rel}: missing")
        return None
    try:
        return yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        fail(f"{rel}: invalid YAML: {exc}")
        return None


def kebab(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "-", name).lower()


def check_runbook(alert: str, url: str) -> None:
    slug = kebab(alert)
    expected = f"{RUNBOOK_BASE}{slug}.md"
    if url != expected:
        fail(f"alert {alert}: runbook_url {url!r} should be {expected!r}")
    path = RUNBOOKS / f"{slug}.md"
    if not path.exists():
        fail(f"alert {alert}: missing runbook docs/runbooks/{slug}.md")
        return
    headings = {h.strip() for h in re.findall(r"^##\s+(.+)$", path.read_text(), re.MULTILINE)}
    for section in RUNBOOK_SECTIONS:
        if section not in headings:
            fail(f"docs/runbooks/{slug}.md: missing '## {section}' section")


def check_rules(catalogue: dict[str, set[str]]) -> list[str]:
    data = load_yaml("infra/grafana/alerts.yaml")
    if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
        fail("infra/grafana/alerts.yaml: expected a Prometheus rule file with 'groups'")
        return []
    rules = [r for g in data["groups"] for r in (g.get("rules") or [])]
    # recording rules extend the catalogue (labels: whatever they aggregate by; unchecked)
    for r in rules:
        if "record" in r:
            catalogue.setdefault(r["record"], set())
    alerts: list[str] = []
    for r in rules:
        name = r.get("alert") or r.get("record")
        expr = r.get("expr")
        if not name or not isinstance(expr, str):
            fail(f"alerts.yaml: rule without name/expr: {r}")
            continue
        scan_expr(expr, f"alerts.yaml {name}", catalogue)
        if "alert" not in r:
            continue
        alerts.append(name)
        labels, ann = r.get("labels") or {}, r.get("annotations") or {}
        if labels.get("severity") not in SEVERITIES:
            fail(f"alert {name}: severity label must be one of {sorted(SEVERITIES)}")
        for key in ("summary", "description", "runbook_url"):
            if not ann.get(key):
                fail(f"alert {name}: missing annotation {key}")
        check_runbook(name, ann.get("runbook_url", ""))
    if len(alerts) != len(set(alerts)):
        fail("alerts.yaml: duplicate alert names")
    return alerts


def panel_targets(panels: list[dict]) -> list[tuple[dict, dict]]:
    out = []
    for p in panels:
        out.extend((p, t) for t in p.get("targets") or [])
        out.extend(panel_targets(p.get("panels") or []))  # collapsed rows
    return out


def check_dashboards(catalogue: dict[str, set[str]]) -> None:
    files = sorted(DASHBOARDS.glob("*.json"))
    names = {f.stem for f in files}
    for missing in sorted(REQUIRED_DASHBOARDS - names):
        fail(f"infra/grafana/dashboards/{missing}.json: missing")
    uids: set[str] = set()
    for f in files:
        rel = f.relative_to(ROOT)
        try:
            dash = json.loads(f.read_text())
        except json.JSONDecodeError as exc:
            fail(f"{rel}: invalid JSON: {exc}")
            continue
        for key in ("uid", "title", "schemaVersion", "panels"):
            if key not in dash:
                fail(f"{rel}: missing '{key}'")
        uid = dash.get("uid", "")
        if uid in uids:
            fail(f"{rel}: duplicate uid {uid}")
        uids.add(uid)
        if dash.get("id") is not None:
            fail(f"{rel}: 'id' must be null for provisioning/import")
        var_names = {v.get("name") for v in (dash.get("templating") or {}).get("list", [])}
        panel_ids: set[int] = set()
        for p in dash.get("panels", []):
            for q in [p, *(p.get("panels") or [])]:
                pid = q.get("id")
                if pid in panel_ids:
                    fail(f"{rel}: duplicate panel id {pid}")
                panel_ids.add(pid)
                if "gridPos" not in q:
                    fail(f"{rel}: panel {pid} has no gridPos")
        for panel, target in panel_targets(dash.get("panels", [])):
            where = f"{rel} panel '{panel.get('title')}'"
            ds = target.get("datasource") or panel.get("datasource") or {}
            ds_uid = ds.get("uid", "") if isinstance(ds, dict) else str(ds)
            m = re.fullmatch(r"\$\{(\w+)\}", ds_uid)
            if not m or m.group(1) not in var_names:
                fail(f"{where}: datasource must be a dashboard variable, got {ds_uid!r}")
            if ds.get("type") == "prometheus":
                expr = target.get("expr")
                if not expr:
                    fail(f"{where}: Prometheus target without expr")
                else:
                    scan_expr(expr, where, catalogue)


def worker_args() -> tuple[str, ...]:
    tree = ast.parse(CELERY_APP_PY.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "WORKER_ARGS" for t in node.targets
        ):
            return tuple(ast.literal_eval(node.value))
    fail(f"{CELERY_APP_PY.relative_to(ROOT)}: WORKER_ARGS not found")
    return ()


def check_supervisord() -> None:
    rel = SUPERVISORD_CONF.relative_to(ROOT)
    conf = configparser.RawConfigParser(inline_comment_prefixes=None)
    try:
        conf.read_string(SUPERVISORD_CONF.read_text())
    except configparser.Error as exc:
        fail(f"{rel}: does not parse ({exc})")
        return
    programs = {"api": "uvicorn app.main:app", "worker": "celery -A app.worker.celery_app worker"}
    for name, needle in programs.items():
        section = f"program:{name}"
        if not conf.has_section(section):
            fail(f"{rel}: missing [{section}]")
            continue
        command = conf.get(section, "command", fallback="")
        if needle not in command:
            fail(f"{rel}: [{section}] command does not run {needle!r}")
        env = conf.get(section, "environment", fallback="")
        if "PROMETHEUS_MULTIPROC_DIR=" not in env:
            fail(f"{rel}: [{section}] does not set PROMETHEUS_MULTIPROC_DIR")
    api = conf.get("program:api", "command", fallback="")
    if not re.search(r"--workers 1\b", api):
        fail(f"{rel}: the API must run exactly one uvicorn worker (--workers 1)")
    worker = conf.get("program:worker", "command", fallback="")
    for arg in worker_args():
        if arg not in worker.split():
            fail(f"{rel}: worker command lacks {arg} (WORKER_ARGS in celery_app.py)")
    if not conf.has_section("eventlistener:fatal_listener"):
        fail(f"{rel}: missing [eventlistener:fatal_listener] (container must exit on FATAL)")


def main() -> int:
    for rel in YAML_FILES:
        load_yaml(rel)
    for f in sorted((INFRA / "grafana/provisioning").rglob("*.y*ml")):
        load_yaml(str(f.relative_to(ROOT)))
    catalogue = {**STANDARD_METRICS, **defined_metrics()}
    if "chat_ttft_seconds_bucket" not in catalogue or "queue_depth" not in catalogue:
        fail("could not parse the metric catalogue from apps/api/app/metrics.py")
    alerts = check_rules(catalogue)
    check_dashboards(catalogue)
    check_supervisord()
    if errors:
        print(f"validate: {len(errors)} problem(s)", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1
    print(
        f"validate: OK ({len(alerts)} alerts with runbooks, dashboards, PromQL and "
        "supervisord config checked)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
