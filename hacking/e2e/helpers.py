#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pure parsing helpers for the e2e scripts (no network, no cluster access).

Every sub-command reads its input from stdin or argv and writes plain text, so the
bash scripts do not depend on jq. Usage: helpers.py <command> [args]

  qty memory|cpu <quantity>     Kubernetes quantity -> bytes | millicores
  mib <bytes>                   bytes -> MiB with one decimal
  prom-scalar                   Prometheus /api/v1/query JSON -> first sample value ('' if none)
  prom-pods                     Prometheus vector JSON -> "pod value" lines
  vpa                           VPA JSON -> key=value lines (normalised units)
  pods                          Pod list JSON -> TSV, one row per pod (container "app")
  metric NAME [k=v ...]         Prometheus text exposition -> sum of the matching samples
  logs [filters]                recommender JSON log lines -> filtered output
  loop-interval                 median seconds between 'iteration_complete' events (stdin: logs)
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone

_BIN = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50, "Ei": 2**60}
_DEC = {"n": 1e-9, "u": 1e-6, "m": 1e-3, "": 1.0, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "P": 1e15, "E": 1e18}
_QTY = re.compile(r"^([+-]?[0-9.]+(?:[eE][+-]?[0-9]+)?)([A-Za-z]*)$")


def parse_quantity(text: str) -> float:
    """Return the value of a Kubernetes quantity in base units (bytes or cores)."""
    match = _QTY.match(str(text).strip())
    if not match:
        raise ValueError(f"bad quantity: {text!r}")
    number, suffix = match.groups()
    if suffix in _BIN:
        return float(number) * _BIN[suffix]
    if suffix in _DEC:
        return float(number) * _DEC[suffix]
    raise ValueError(f"bad quantity suffix: {text!r}")


def _num(value: float) -> str:
    return str(int(round(value))) if abs(value - round(value)) < 1e-6 else f"{value:.3f}"


def memory_bytes(text: str | None) -> str:
    return "-" if not text else _num(parse_quantity(text))


def cpu_millicores(text: str | None) -> str:
    return "-" if not text else _num(parse_quantity(text) * 1000)


# ----------------------------------------------------------------------------- vpa

def vpa_lines(doc: dict) -> list[str]:
    out: list[str] = []
    spec = doc.get("spec", {}) or {}
    out.append(f"mode={(spec.get('updatePolicy') or {}).get('updateMode', '-')}")
    policies = (spec.get("resourcePolicy") or {}).get("containerPolicies") or []
    policy = policies[0] if policies else {}
    out.append(f"container={policy.get('containerName', '-')}")
    out.append(f"controlled_values={policy.get('controlledValues', '-')}")
    for label, key in (("min", "minAllowed"), ("max", "maxAllowed")):
        values = policy.get(key) or {}
        out.append(f"{label}_mem_b={memory_bytes(values.get('memory'))}")
        out.append(f"{label}_cpu_m={cpu_millicores(values.get('cpu'))}")
    recs = ((doc.get("status") or {}).get("recommendation") or {}).get("containerRecommendations") or []
    rec = recs[0] if recs else {}
    out.append(f"has_recommendation={'true' if rec else 'false'}")
    for label, key in (("target", "target"), ("lower", "lowerBound"), ("upper", "upperBound"),
                       ("uncapped", "uncappedTarget")):
        values = rec.get(key) or {}
        out.append(f"{label}_mem_b={memory_bytes(values.get('memory'))}")
        out.append(f"{label}_cpu_m={cpu_millicores(values.get('cpu'))}")
    target = rec.get("target") or {}
    out.append(f"target_mem_raw={target.get('memory', '-')}")
    out.append(f"target_cpu_raw={target.get('cpu', '-')}")
    return out


# ----------------------------------------------------------------------------- pods

def _app_container(pod: dict) -> dict:
    containers = (pod.get("spec") or {}).get("containers") or []
    for c in containers:
        if c.get("name") == "app":
            return c
    return containers[0] if containers else {}


def pod_rows(doc: dict) -> list[list[str]]:
    rows: list[list[str]] = []
    for pod in doc.get("items", []):
        meta, status = pod.get("metadata", {}), pod.get("status", {}) or {}
        container = _app_container(pod)
        resources = container.get("resources") or {}
        requests, limits = resources.get("requests") or {}, resources.get("limits") or {}
        cname = container.get("name")
        cstatus = next((s for s in status.get("containerStatuses") or [] if s.get("name") == cname), {})
        last = (cstatus.get("lastState") or {}).get("terminated") or {}
        created = meta.get("creationTimestamp", "")
        epoch = (
            datetime.strptime(created, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            .timestamp()
            if created else 0
        )
        ready = bool(cstatus.get("ready")) and any(
            c.get("type") == "Ready" and c.get("status") == "True" for c in status.get("conditions") or []
        )
        rows.append([
            meta.get("name", "-"),
            status.get("phase", "-"),
            "true" if ready else "false",
            "true" if meta.get("deletionTimestamp") else "false",
            str(int(epoch)),
            str(cstatus.get("restartCount", 0)),
            cpu_millicores(requests.get("cpu")),
            memory_bytes(requests.get("memory")),
            cpu_millicores(limits.get("cpu")),
            memory_bytes(limits.get("memory")),
            last.get("reason", "-") or "-",
            str(last.get("exitCode", "-")),
        ])
    return rows


# ----------------------------------------------------------------------------- prometheus

def prom_values(doc: dict) -> list[tuple[dict, str]]:
    if doc.get("status") != "success":
        raise ValueError(f"prometheus status: {doc.get('status')}")
    result = (doc.get("data") or {}).get("result") or []
    return [(r.get("metric", {}), r["value"][1]) for r in result if "value" in r]


_SAMPLE = re.compile(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{(.*)\})?\s+([^\s]+)(?:\s+\d+)?$')
_LABEL = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"')


def metric_sum(text: str, name: str, wanted: dict[str, str]) -> str | None:
    total, found = 0.0, False
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        m = _SAMPLE.match(line.strip())
        if not m or m.group(1) != name:
            continue
        labels = dict(_LABEL.findall(m.group(3) or ""))
        if any(labels.get(k) != v for k, v in wanted.items()):
            continue
        try:
            total += float(m.group(4))
        except ValueError:
            continue
        found = True
    if not found:
        return None
    if total != total or total in (float("inf"), float("-inf")):
        return str(total)
    return str(int(total)) if total == int(total) else repr(total)


# ----------------------------------------------------------------------------- logs

def _epoch(ts: str) -> float:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


def log_select(lines, since: float = 0.0, event: str | None = None, levels: set[str] | None = None,
               reasons: list[tuple[str, str]] | None = None, contains: str | None = None) -> list[dict]:
    selected: list[dict] = []
    for raw in lines:
        raw = raw.strip()
        if not raw.startswith("{"):
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        try:
            if since and _epoch(rec.get("ts", "")) < since:
                continue
        except ValueError:
            continue
        if event and rec.get("event") != event:
            continue
        if levels and rec.get("level") not in levels:
            continue
        if contains and contains not in raw:
            continue
        if reasons:
            have = rec.get("reasons") or {}
            if not all(reason in (have.get(resource) or []) for resource, reason in reasons):
                continue
        selected.append(rec)
    return selected


def compact(rec: dict) -> str:
    if rec.get("event") != "container_decision":
        keep = {k: rec[k] for k in ("ts", "level", "event", "error_type", "error") if k in rec}
        return json.dumps(keep)
    keep = {k: rec.get(k) for k in (
        "ts", "gc_percent_windows", "live_ratio_windows", "heap_max_bytes", "cpu_percentile_cores",
        "oom_kill_events", "oome_events", "youngest_pod_age_seconds", "reasons", "previous_target",
        "new_target", "changed", "applied")}
    return json.dumps(keep)


def _parse_filters(argv: list[str]) -> tuple[dict, str]:
    opts: dict = {"since": 0.0, "event": None, "levels": None, "reasons": [], "contains": None}
    mode = "lines"
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--since":
            opts["since"] = float(argv[i + 1]); i += 2
        elif arg == "--event":
            opts["event"] = argv[i + 1]; i += 2
        elif arg == "--level":
            opts["levels"] = set(argv[i + 1].split(",")); i += 2
        elif arg == "--reason":
            resource, _, reason = argv[i + 1].partition(":")
            opts["reasons"].append((resource, reason)); i += 2
        elif arg == "--contains":
            opts["contains"] = argv[i + 1]; i += 2
        elif arg in ("--count", "--lines", "--compact"):
            mode = arg[2:]; i += 1
        elif arg == "--last":
            mode = "last:" + argv[i + 1]; i += 2
        else:
            raise SystemExit(f"unknown option {arg}")
    return opts, mode


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "qty":
        print(memory_bytes(rest[1]) if rest[0] == "memory" else cpu_millicores(rest[1]))
    elif cmd == "mib":
        print(f"{float(rest[0]) / 2**20:.1f}")
    elif cmd == "prom-scalar":
        values = prom_values(json.load(sys.stdin))
        print(values[0][1] if values else "")
    elif cmd == "prom-pods":
        for metric, value in prom_values(json.load(sys.stdin)):
            print(f"{metric.get('pod', '-')} {value}")
    elif cmd == "vpa":
        print("\n".join(vpa_lines(json.load(sys.stdin))))
    elif cmd == "pods":
        for row in pod_rows(json.load(sys.stdin)):
            print("\t".join(row))
    elif cmd == "metric":
        wanted = dict(item.split("=", 1) for item in rest[1:])
        value = metric_sum(sys.stdin.read(), rest[0], wanted)
        print("" if value is None else value)
    elif cmd == "logs":
        opts, mode = _parse_filters(rest)
        records = log_select(sys.stdin, **opts)
        if mode == "count":
            print(len(records))
        elif mode == "lines":
            for rec in records:
                print(json.dumps(rec))
        elif mode == "compact":
            for rec in records:
                print(compact(rec))
        elif mode.startswith("last:"):
            for rec in records[-int(mode.split(":")[1]):]:
                print(json.dumps(rec))
    elif cmd == "loop-interval":
        stamps = [_epoch(r["ts"]) for r in log_select(sys.stdin, event="iteration_complete")]
        gaps = sorted(b - a for a, b in zip(stamps, stamps[1:]))
        print("" if not gaps else f"{gaps[len(gaps) // 2]:.1f}")
    else:
        print(f"unknown command {cmd}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
