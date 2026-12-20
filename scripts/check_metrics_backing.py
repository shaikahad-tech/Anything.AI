#!/usr/bin/env python3
"""
Fail if any Grafana panel or alert rule queries a metric nothing produces.

The previous checker extracted identifiers without stripping label values or
PromQL range selectors, so `job="rhm-workers"` contributed `rhm` and `workers` as
"metrics" and `[1h]` contributed `h` — every panel looked unbacked. This one
strips quoted strings and bracket groups first.

Exit code 1 on any unbacked reference, so CI can gate on it.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# PromQL keywords and functions that are not metrics.
NOT_METRICS = {
    "sum",
    "avg",
    "min",
    "max",
    "count",
    "rate",
    "irate",
    "increase",
    "histogram_quantile",
    "by",
    "without",
    "on",
    "ignoring",
    "group_left",
    "group_right",
    "and",
    "or",
    "unless",
    "offset",
    "bool",
    "le",
    "job",
    "instance",
    "route",
    "status",
    "method",
    "outcome",
    "provider",
    "model",
    "kind",
    "service",
    "queue",
    "quantile",
    "absent",
    "up",
    # PromQL functions
    "clamp_min",
    "clamp_max",
    "vector",
    "scalar",
    "time",
    "timestamp",
    "round",
    "abs",
    "ceil",
    "floor",
    "sqrt",
    "ln",
    "log2",
    "log10",
    "exp",
    "sgn",
    "delta",
    "deriv",
    "predict_linear",
    "changes",
    "resets",
    "topk",
    "bottomk",
    "sort",
    "sort_desc",
    "label_replace",
    "label_join",
    "sum_over_time",
    "avg_over_time",
    "max_over_time",
    "min_over_time",
    "count_over_time",
    "last_over_time",
    "present_over_time",
    "stddev",
    "stdvar",
    "group",
    "mad",
    "quantile_over_time",
}

# Label matchers carry strings, route regexes and durations; removing the whole
# {...} group is the only reliable way to leave just metric names and functions.
LABELS_RE = re.compile(r"\{[^{}]*\}")
RANGE_RE = re.compile(r"\[[^\]]*\]")
IDENT_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")


def metric_names(expr: str) -> set[str]:
    cleaned = RANGE_RE.sub(" ", LABELS_RE.sub(" ", expr))
    return {m for m in IDENT_RE.findall(cleaned) if m not in NOT_METRICS}


def defined_metrics() -> set[str]:
    names: set[str] = set()
    for rel in ("api/app/metrics.py", "workers/workers/observability.py"):
        text = (ROOT / rel).read_text()
        # Counter/Gauge/Histogram/Summary("name", ...) and _METRIC_NAME constants
        names |= set(re.findall(r'(?:Counter|Gauge|Histogram|Summary)\(\s*"([a-z_]+)"', text))
        names |= set(re.findall(r'^([A-Z_]+_NAME)\s*=\s*"([a-z_]+)"', text, re.M) and [])
        names |= {m[1] for m in re.findall(r'^([A-Z_]+_NAME)\s*=\s*"([a-z_]+)"', text, re.M)}
    # Histograms export _bucket/_count/_sum, and `up` always exists.
    expanded = set(names) | {"up"}
    for n in names:
        expanded |= {f"{n}_bucket", f"{n}_count", f"{n}_sum"}
    return expanded


def main() -> int:
    defined = defined_metrics()
    print(f"metrics defined: {len(defined)}")

    unbacked: list[tuple[str, str, set[str]]] = []

    dash = json.loads((ROOT / "infra/grafana/dashboards/rhm-overview.json").read_text())
    panels = dash.get("panels", [])
    for panel in panels:
        for target in panel.get("targets", []):
            expr = target.get("expr", "")
            if not expr:
                continue
            missing = metric_names(expr) - defined
            if missing:
                unbacked.append((f"panel: {panel.get('title')}", expr, missing))

    import yaml

    rules = yaml.safe_load((ROOT / "infra/prometheus/alerts.yml").read_text())
    for group in rules.get("groups", []):
        for rule in group.get("rules", []):
            expr = str(rule.get("expr", ""))
            missing = metric_names(expr) - defined
            if missing:
                unbacked.append((f"alert: {rule.get('alert')}", expr, missing))

    print(f"panels checked: {len(panels)}")

    if unbacked:
        print("\nUNBACKED:")
        for where, expr, missing in unbacked:
            print(f"  {where}\n    expr: {expr}\n    missing: {sorted(missing)}")
        print("\nRESULT: FAIL")
        return 1

    print("\nRESULT: PASS — every panel and alert references a metric that exists")
    return 0


if __name__ == "__main__":
    sys.exit(main())
