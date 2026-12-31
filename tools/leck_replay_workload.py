"""Summarize observed Leck module work from redacted CI event projections on stdin."""

import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from typing import BinaryIO

MAX_LINE = 1 << 20
MAX_MODULES = 2048
KEY = re.compile(r"[0-9a-f]{64}")
INVOCATION = re.compile(r"[0-9a-f]{32}")


def _require(condition):
    if not condition:
        raise ValueError("invalid evidence")


def _integer(value, minimum, maximum=None):
    if maximum is None:
        maximum = minimum
    return type(value) is int and minimum <= value <= maximum


def _objects(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _reject_constant(_):
    raise ValueError("non-finite number")


def _lines(stream):
    while line := stream.readline(MAX_LINE + 1):
        if len(line) > MAX_LINE:
            while line and not line.endswith(b"\n"):
                line = stream.readline(MAX_LINE + 1)
            yield None
            continue
        try:
            yield json.loads(line.decode("utf-8"), object_pairs_hook=_objects, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            yield None


def _select(event, summary):
    """Use the adopted formal call once, never its separate observation stream."""
    _require(isinstance(event, dict))
    kind = event.get("event_type")
    if kind == "completed":
        if event.get("verdict") in ("rejected", "error"):
            return None
        _require(event.get("verdict") == "accepted")
        unavailable = summary["formal_unavailable_rows"]
        data = event.get("leck_observation")
        if data is None:
            unavailable["missing_observation"] += 1
            return None
        _require(_integer(data["schema_version"], 1) and isinstance(data["calls"], list))
        status = data.get("status")
        if status is not None:
            _require(status in ("oversize", "capture_failed") and not data["calls"])
            unavailable[status] += 1
            return None
        adopted = data.get("adopted")
        if adopted is None:
            unavailable["missing_adoption"] += 1
            return None
        _require(INVOCATION.fullmatch(adopted))
        selected = [call for call in data["calls"] if call["invocation_key"] == adopted]
        _require(len(selected) == 1 and selected[0]["path"] == "formal")
        return selected[0]
    if kind in ("running", "phase", "cancelled"):
        return None
    _require(kind == "leck_observation" and _integer(event["schema_version"], 1))
    _require(event["kind"] in ("started", "plan", "finished"))
    call = event["call"]
    _require(call["path"] in ("formal", "shadow"))
    if call["path"] == "formal":
        return None
    _require(INVOCATION.fullmatch(call["invocation_key"]))
    summary["shadow_event_rows"][event["kind"]] += 1
    return call if event["kind"] == "finished" else None


def _index(rows):
    _require(isinstance(rows, list) and 0 < len(rows) <= MAX_MODULES)
    index = {}
    for row in rows:
        key = row["key"]
        _require(KEY.fullmatch(key) and KEY.fullmatch(row["artifact"]) and key not in index)
        index[key] = row
    return index


def _workload(call):
    _require(call["termination"] == "exit" and _integer(call["exit_code"], 0))
    _require(call["report_status"] == "captured")
    plan, report = call["plan"], call["report"]
    kernel = plan["kernel"]
    _require(kernel in ("official", "independent", "hybrid") and call.get("kernel") in (None, kernel))
    _require(report["outcome"] == "verified")
    if call["path"] == "formal":
        _require(_integer(report["schema_version"], 2))
        _require(report["module_outcome"] == "verified" and report["matches_goal"] is True)
    else:
        _require(kernel == call["kernel"] == "independent" and report["schema_version"] is None)
        _require(report.get("module_outcome") in (None, "verified"))

    planned, observed = _index(plan["modules"]), _index(report["modules"])
    _require(_integer(plan["module_count"], len(planned)) and planned.keys() == observed.keys())
    _require(call["entry_key"] in planned)
    counts = Counter(calls=1)
    for key, row in planned.items():
        target = row["target"]
        _require(type(target) is bool and row["role"] in ("entry", "submission", "external"))
        _require((row["role"] == "entry") == (key == call["entry_key"]))
        # The observed single-entry match/verify paths both request --fresh.
        _require(target == (key == call["entry_key"]))
        result = observed[key]
        _require(result["artifact"] == row["artifact"])
        state, attempts = result["state"], result["replay_count"]
        _require(not target or state == "replayed")
        _require((state == "reused" and _integer(attempts, 0)) or (state == "replayed" and _integer(attempts, 1, 1024)))
        scope = "target" if target else "dependency"
        counts[f"{scope}_{state}"] += 1
        counts[f"{scope}_attempts"] += attempts

    reused, replayed = counts["dependency_reused"], counts["dependency_replayed"]
    if call["path"] == "shadow":
        # The projection omits raw report.targets, so never reconstruct a worker verdict.
        counts["worker_incompatible_calls"] = int(
            reused > 0 or counts["target_attempts"] != 1 or counts["dependency_attempts"] != replayed
        )
    if reused:
        profile = "mixed" if replayed else "all_reused"
    else:
        profile = "all_replayed" if replayed else "no_dependencies"
    elapsed = call.get("elapsed_ms")
    if elapsed is not None:
        _require(_integer(elapsed, 0, 2**63 - 1))
        counts.update(timed_calls=1, elapsed_ms_total=elapsed)
    return kernel, profile, counts


def _group(kernel, profile, counts):
    result = {
        "kernel": kernel,
        "dependencies": profile,
        "calls": counts["calls"],
        "timed_calls": counts["timed_calls"],
        "elapsed_ms_total": counts.get("elapsed_ms_total"),
        **{
            f"{scope}_{field}": counts[f"{scope}_{field}"]
            for scope in ("target", "dependency")
            for field in ("replayed", "reused", "attempts")
        },
    }
    if "worker_incompatible_calls" in counts:
        result["worker_incompatible_calls"] = counts["worker_incompatible_calls"]
    return result


def summarize(stream: BinaryIO) -> dict:
    """Keep only per-invocation fingerprints and counts. Never join paths or output identifiers."""
    summary = {"rows": 0, "ignored": 0, "invalid": 0, "duplicates": 0, "conflicts": 0}
    summary["formal_unavailable_rows"] = dict.fromkeys(
        ("missing_observation", "oversize", "capture_failed", "missing_adoption"), 0
    )
    summary["shadow_event_rows"] = dict.fromkeys(("started", "plan", "finished"), 0)
    # Defer grouping until EOF. A conflicting redelivery invalidates even the first copy.
    seen = {}
    for event in _lines(stream):
        summary["rows"] += 1
        try:
            call = _select(event, summary)
            if call is None:
                summary["ignored"] += 1
                continue
            identity = call["path"], call["invocation_key"]
            raw = json.dumps(call, sort_keys=True, separators=(",", ":"), allow_nan=False)
            fingerprint = hashlib.sha256(raw.encode()).digest()
        except (KeyError, TypeError, ValueError, RecursionError):
            summary["invalid"] += 1
            continue
        if identity in seen:
            summary["duplicates"] += 1
            previous = seen[identity]
            if previous is not None and previous[0] != fingerprint:
                seen[identity] = None
                summary["conflicts"] += 1
            continue
        try:
            result = _workload(call)
        except (KeyError, TypeError, ValueError):
            result = None
        seen[identity] = fingerprint, result, call.get("plan") is None

    groups = defaultdict(Counter)
    for path in ("formal", "shadow"):
        summary[path] = {"insufficient": 0, "missing_plan": 0, "groups": []}
    for (path, _), record in seen.items():
        if record is None or record[1] is None:
            summary[path]["insufficient"] += 1
            if record is not None and record[2]:
                summary[path]["missing_plan"] += 1
        else:
            kernel, profile, counts = record[1]
            groups[path, kernel, profile].update(counts)
    for (path, kernel, profile), counts in sorted(groups.items()):
        summary[path]["groups"].append(_group(kernel, profile, counts))
    return summary


if __name__ == "__main__":
    if len(sys.argv) != 1:
        sys.exit("Usage: python tools/leck_replay_workload.py < redacted.jsonl")
    print(json.dumps(summarize(sys.stdin.buffer), indent=2))
