"""Bounded, per-job pseudonymized observations of formal Leck calls."""

import hashlib
import hmac
import json
import re
import secrets
from datetime import UTC, datetime

MAX_MODULES = 2048
MAX_BYTES = 512 * 1024


def digest(key, domain, value):
    payload = json.dumps([domain, value], sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def _enum(value, options):
    return value if isinstance(value, str) and value in options else None


def resolve_plan(event, key, entry, submission_modules):
    rows = event.get("modules")
    baseline = event.get("baseline")
    if (event.get("plan_schema") != 1 or not isinstance(rows, list)
            or not 0 < len(rows) == event.get("total") <= MAX_MODULES
            or not isinstance(baseline, dict)):
        return None
    identity, scope = baseline.get("identity"), baseline.get("modules")
    if ((identity is not None and not isinstance(identity, str)) or not isinstance(scope, list)
            or len(scope) > MAX_MODULES or any(not isinstance(name, str) for name in scope)):
        return None
    modules = []
    names = set()
    for row in rows:
        if not isinstance(row, dict):
            return None
        name, artifact = row.get("name"), row.get("key")
        if not isinstance(name, str) or not isinstance(artifact, str) or name in names:
            return None
        names.add(name)
        modules.append({
            "key": digest(key, "module", name), "artifact": digest(key, "artifact", artifact),
            "role": "entry" if name == entry else "submission" if name in submission_modules else "external",
            "target": row.get("target") is True,
        })
    if entry not in names or not any(row["role"] == "entry" and row["target"] for row in modules):
        return None
    baseline_modules = sorted(digest(key, "module", name) for name in scope)
    plan = {
        "kernel": _enum(event.get("kernel"), {"independent", "official", "hybrid"}),
        "module_count": len(modules), "modules": modules,
        "baseline_identity": digest(key, "baseline", identity),
        "baseline_scope": hashlib.sha256(json.dumps(baseline_modules, separators=(",", ":")).encode()).hexdigest(),
        "baseline_count": len(scope), "baseline_modules": baseline_modules,
    }
    canonical = json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()
    return {**plan, "digest": hashlib.sha256(canonical).hexdigest(), "resolved_at_utc": _now()}


def observe_report(result, report, key, *, shadow=False):
    if result.cancelled:
        termination = "cancelled"
    elif result.timed_out or getattr(result, "systemd_result", None) == "timeout":
        termination = "timeout"
    elif result.oom_killed:
        termination = "oom_or_sigkill"
    elif result.killed_signal is not None:
        termination = "signal"
    else:
        termination = "exit"
    status = "missing" if not result.stdout.strip() else "invalid"
    safe = None
    if isinstance(report, dict) and (shadow or report.get("schema_version") == 2):
        rows = report.get("modules")
        if isinstance(rows, list) and len(rows) > MAX_MODULES:
            status = "oversize"
        elif isinstance(rows, list) and all(isinstance(row, dict) and isinstance(row.get("name"), str) for row in rows):
            status = "captured"
            safe = {
                "schema_version": 2 if not shadow else None,
                "stage": _enum(report.get("stage"), {"match", "inspect", "theorem", "audit", "policy", "context", "witness", "worker", "prepare", "verify", "goal"}),
                "module_outcome": _enum(report.get("module_outcome"), {"verified", "rejected", "incomplete"}),
                "outcome": _enum(report.get("outcome"), {"verified", "rejected", "incomplete"}),
                "code": _enum(report.get("code"), {"ok", "matched", "goal_mismatch", "wrong_owner", "not_a_theorem", "unknown_theorem", "incomplete_axiom_audit", "host_policy", "policy_error", "context_mismatch", "kernel_error", "worker_error", "query_error", "module_rejected", "module_incomplete"}),
                "matches_goal": report["matches_goal"] if isinstance(report.get("matches_goal"), bool) else None,
                "modules": [{
                    "key": digest(key, "module", row["name"]),
                    "artifact": digest(key, "artifact", row["key"]) if isinstance(row.get("key"), str) else None,
                    "state": _enum(row.get("state"), {"replayed", "reused", "rejected", "incomplete", "blocked"}),
                    "replay_count": row["replay_count"] if type(row.get("replay_count")) is int and 0 <= row["replay_count"] <= 1024 else None,
                } for row in rows],
            }
    return {"exit_code": result.returncode, "termination": termination, "report_status": status, "report": safe}


def _now():
    return datetime.now(UTC).isoformat()


class LeckObservation:
    def __init__(self, checker_version, worker_version, registered_goal_sha256, *, emit=None):
        self.key = secrets.token_bytes(32)
        self.emit = emit
        self.registered_goal_sha256 = registered_goal_sha256 if re.fullmatch(r"[0-9a-f]{64}", registered_goal_sha256 or "") else None
        self.checker_version = checker_version if re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,8}){1,3}(?:[-+][0-9A-Za-z.-]{1,32})?", checker_version or "") else None
        self.worker_version = worker_version
        self.calls = []
        self.adopted = None

    def start(self, *, entry, goal, goal_mode, manifest, files, builds, path="formal", kernel=None):
        call = {
            "invocation_key": secrets.token_hex(16), "path": path, "started_at_utc": _now(),
            "kernel": kernel,
            "checker_version": self.checker_version, "worker_version": self.worker_version,
            "checker_build": builds[0], "replay_worker_build": builds[1],
            "registered_goal_sha256": self.registered_goal_sha256,
            "entry_key": digest(self.key, "module", entry),
            "theorem_key": digest(self.key, "theorem", entry) if path == "formal" else None,
            "goal_mode": goal_mode,
            "goal_binding": digest(self.key, "goal", goal) if goal is not None else None,
            "input_manifest": digest(self.key, "manifest", manifest),
            "submission_files": digest(self.key, "files", files) if files is not None else None,
            "plan": None,
        }
        self.calls.append(call)
        if self.emit is not None:
            self.emit("started", dict(call))
        return call

    def plan(self, call, event, entry, submissions):
        plan = resolve_plan(event, self.key, entry, submissions)
        if plan is not None and call["plan"] is None:
            call["plan"] = plan
            if self.emit is not None:
                self.emit("plan", dict(call))

    def finish(self, call, elapsed, result, report, *, shadow=False):
        finished_at_utc = _now()
        call.update(observe_report(result, report, self.key, shadow=shadow), finished_at_utc=finished_at_utc,
                    elapsed_ms=int(elapsed * 1000))
        if self.emit is not None:
            self.emit("finished", dict(call))

    def payload(self):
        data = {"schema_version": 1, "calls": self.calls, "adopted": self.adopted}
        if len(json.dumps(data, separators=(",", ":"))) > MAX_BYTES:
            return {"schema_version": 1, "calls": [], "adopted": self.adopted, "status": "oversize"}
        return data
