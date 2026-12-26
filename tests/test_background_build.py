"""Regression coverage for the background DAG, resource reservations and cleanup."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import time
from collections import namedtuple
from pathlib import Path

import httpx2
import pytest
from pydantic import ValidationError

from goldbach_ci.master.app import create_app
from goldbach_ci.master.db import MasterStore
from goldbach_ci.master.jwt_auth import issue_worker_jwt
from goldbach_ci.master.storage import LocalStorage
from goldbach_ci.shared.baseline import LEAN_COMMIT
from goldbach_ci.shared.config import MasterConfig, WorkerConfig
from goldbach_ci.shared.project_build import (
    ADMIN_PROJECTS,
    BACKGROUND_TIER,
    WORKER_PROJECTS,
    ProjectBuildConfig,
    ProjectLease,
)
from goldbach_ci.shared.protocol import ResourceLimits, TrustLevel
from goldbach_ci.worker.agent import WorkerAgent
from goldbach_ci.worker.project_build import BackgroundBuilder, IdleCPUCapacity
from goldbach_ci.worker.sandbox import SandboxRunner

BASE = "a" * 64
ADMIN = {"Authorization": "Bearer background-test-admin"}
CLAIM = {"baseline": BASE, "lanes": 4, "cpu_pct": 20, "available_memory_mb": 8192, "max_memory_mb": 4096}


def bundle(files: dict[str, str], mode: str = "w:gz") -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode=mode) as tar:
        for path, text in files.items():
            data = text.encode()
            entry = tarfile.TarInfo(path)
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
    return out.getvalue()


def checkpoint_bundle(sources, artifacts, *, baseline=BASE, overrides=None):
    manifest = {"baseline": baseline, "modules": {
        module: {
            "source_sha256": hashlib.sha256(sources[f"{module.replace('.', '/')}.lean"].encode()).hexdigest(),
            "artifact_sha256": hashlib.sha256(data).hexdigest(),
            **(overrides or {}).get(module, {}),
        }
        for module, data in artifacts.items()
    }}
    files = {"checkpoint.json": json.dumps(manifest).encode()}
    files.update({path: text.encode() for path, text in sources.items()})
    files.update({f"checkpoint/{module.replace('.', '/')}.tar": data for module, data in artifacts.items()})
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for path, data in files.items():
            entry = tarfile.TarInfo(path)
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
    return out.getvalue()


@pytest.fixture
async def cluster(tmp_path: Path):
    cfg = MasterConfig(
        db_path=str(tmp_path / "master.sqlite"),
        logs_dir=str(tmp_path / "logs"),
        admin_token=ADMIN["Authorization"].split()[1],
        jwt_secret="test-jwt-secret" * 4,
        background_build={
            "hosts": {
                "host1": {"workers": ["a1", "a2", "untrusted"], "cpus": 1, "memory_mb": 512},
                "host2": {"workers": ["b1"], "cpus": 4, "memory_mb": 512},
            },
            "max_attempts": 2,
        },
    )
    db = MasterStore(Path(cfg.db_path), Path(cfg.logs_dir))
    storage = LocalStorage(tmp_path / "storage", cfg.public_url, cfg.jwt_secret)
    transport = httpx2.ASGITransport(app=create_app(cfg, store=db, storage=storage, start_loops=False))
    async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield cfg, db, client
    db.close()


def auth(cfg: MasterConfig, worker: str, trust: TrustLevel = TrustLevel.TRUSTED) -> dict[str, str]:
    token = issue_worker_jwt(secret=cfg.jwt_secret, worker_id=worker, tier=BACKGROUND_TIER, trust=trust).jwt
    return {"Authorization": f"Bearer {token}"}


def lease_headers(headers: dict[str, str], lease: dict) -> dict[str, str]:
    return {**headers, "X-Project-Lease": lease["token"]}


async def submit(client: httpx2.AsyncClient, files: dict[str, str], **params):
    return await client.post(
        ADMIN_PROJECTS, params={"baseline": BASE, "memory_mb": 512, **params}, headers=ADMIN,
        content=bundle(files),
    )


async def test_host_limits_and_dag_failure_isolation(cluster):
    cfg, db, client = cluster
    # A -> B -> C, D independent.
    files = {f"{name}.lean": text for name, text in {
        "A": "theorem a : True := by sorry\n",
        "B": "import A\ntheorem b : True := by admit\n",
        "C": "import B\ntheorem c : True := b\n",
        "D": "theorem d : True := trivial\n",
    }.items()}
    r = await submit(client, files)
    assert r.status_code == 201, r.text
    build = r.json()["id"]
    a1, a2, b1 = (auth(cfg, name) for name in ("a1", "a2", "b1"))
    blocked = await client.post(f"{WORKER_PROJECTS}/claim", headers=a1, json={**CLAIM, "cpu_pct": 80})
    assert blocked.status_code == 204
    blocked = await client.post(f"{WORKER_PROJECTS}/claim", headers=a1, json={**CLAIM, "baseline": "b" * 64})
    assert blocked.status_code == 204
    blocked = await client.post(f"{WORKER_PROJECTS}/claim", headers=a1, json={**CLAIM, "available_memory_mb": 2559})
    assert blocked.status_code == 204
    a = await client.post(f"{WORKER_PROJECTS}/claim", headers=a1, json=CLAIM)
    assert a.json()["module"] == "A"
    assert a.json()["limits"]["compile_timeout_s"] == 1200
    assert (await client.post(f"{WORKER_PROJECTS}/claim", headers=a2, json=CLAIM)).status_code == 204
    d = await client.post(f"{WORKER_PROJECTS}/claim", headers=b1, json=CLAIM)
    assert d.json()["module"] == "D"
    assert (await client.post(f"{WORKER_PROJECTS}/claim", headers=b1, json=CLAIM)).status_code == 204
    assert (
        await client.post(f"{WORKER_PROJECTS}/claim", headers=auth(cfg, "untrusted", TrustLevel.UNTRUSTED), json=CLAIM)
    ).status_code in {401, 403}
    assert (await client.get(f"{WORKER_PROJECTS}/source", headers=lease_headers(a2, a.json()))).status_code == 409

    artifact = bundle({".olean": "fake, isolated from proof CI"}, "w")
    published = await client.put(f"{WORKER_PROJECTS}/artifact", headers=lease_headers(a1, a.json()), content=artifact)
    assert published.status_code == 204, published.text
    b = await client.post(f"{WORKER_PROJECTS}/claim", headers=a2, json=CLAIM)
    assert b.json()["module"] == "B"
    assert [entry["module"] for entry in b.json()["dependencies"]] == ["A"]
    assert (
        await client.post(f"{WORKER_PROJECTS}/result", headers=lease_headers(a2, b.json()),
                          json={"outcome": "failed", "diagnostic": "example type error"})
    ).status_code == 204
    assert db.project_build_detail(build)["counts"] == {"blocked": 1, "done": 1, "failed": 1, "running": 1}
    events = await client.get(f"{ADMIN_PROJECTS}/{build}/events", headers=ADMIN)
    assert events.status_code == 200
    assert any(event["kind"] == "compile_result" and event["diagnostic"] == "example type error"
               for event in events.json()["events"])
    assert (await client.get(f"{ADMIN_PROJECTS}/{build}/artifacts/A", headers=ADMIN)).content == artifact
    assert list((db.db_path.parent / "storage").rglob("*.olean")) == []


async def test_background_metadata_and_repair_events(cluster):
    _, _, client = cluster
    submitted = await submit(
        client, {"A.lean": "theorem a : True := trivial\n"},
        project_name="metadata-test", project_note="repair tracking", upstream_git_url="https://github.com/example/repo",
    )
    assert submitted.status_code == 201, submitted.text
    body = submitted.json()
    assert body["project_name"] == "metadata-test"
    build = body["id"]
    status = await client.get(f"{ADMIN_PROJECTS}/{build}", headers=ADMIN)
    assert status.status_code == 200
    assert status.json()["project_note"] == "repair tracking"
    assert status.json()["upstream_git_url"] == "https://github.com/example/repo"
    event = await client.post(
        f"{ADMIN_PROJECTS}/{build}/events", headers=ADMIN,
        json={"module": "A", "kind": "repair", "diagnostic": "old error", "repair": "updated import", "actor": "admin"},
    )
    assert event.status_code == 201, event.text
    events = await client.get(f"{ADMIN_PROJECTS}/{build}/events", headers=ADMIN, params={"module": "A"})
    assert events.status_code == 200
    assert events.json()["total"] == 1
    assert events.json()["events"][0]["repair"] == "updated import"


def test_background_cpu_does_not_count_as_foreground(tmp_path, monkeypatch):
    CPU = namedtuple("CPU", ["user", "idle", "iowait", "guest", "guest_nice"])
    samples = iter(CPU(user, 0, 0, 0, 0) for user in (0, 8, 16, 24))
    monkeypatch.setattr("goldbach_ci.worker.project_build.psutil.cpu_times", lambda: next(samples))
    stat = tmp_path / "cpu.stat"
    capacity = IdleCPUCapacity(tmp_path, host_cpus=8, worker_cpus=8)
    stat.write_text("usage_usec 0\n")
    assert capacity.sample(1) == (100, 0)
    stat.write_text("usage_usec 8000000\n")
    assert capacity.sample(2) == (0, 8)
    stat.write_text("usage_usec 10000000\n")
    assert capacity.sample(3) == (75, 2)
    stat.write_text("usage_usec 0\n")
    assert capacity.sample(4) == (100, 0)


async def test_background_uses_dynamic_host_slots_and_memory_reservations(cluster):
    cfg, db, client = cluster
    quota = cfg.background_build.hosts["host1"]
    quota.use_idle_cpus = True
    quota.cpus = 4
    quota.memory_mb = 4096
    quota.reserve_memory_mb = 2048

    r = await submit(client, {f"M{i}.lean": "theorem t : True := trivial" for i in range(5)})
    build = r.json()["id"]
    headers = auth(cfg, "a1")
    values = {**CLAIM, "idle_cpu_slots": 4, "total_budget_mb": 3072}
    endpoint = f"{WORKER_PROJECTS}/claim"
    assert (await client.post(endpoint, headers=headers, json=CLAIM)).status_code == 204
    assert (await client.post(endpoint, headers=headers, json={**values, "cpu_pct": 80})).status_code == 204
    first = await client.post(endpoint, headers=headers, json=values)
    assert first.status_code == 200
    assert (await client.post(endpoint, headers=headers, json={**values, "idle_cpu_slots": 1})).status_code == 204
    assert (await client.post(endpoint, headers=headers, json=values)).status_code == 200
    assert (await client.post(endpoint, headers=headers, json=values)).status_code == 204
    assert db.project_build_detail(build)["counts"] == {"queued": 3, "running": 2}
    values["total_budget_mb"] = 4096
    assert (await client.post(endpoint, headers=headers, json=values)).status_code == 200
    assert (await client.post(endpoint, headers=headers, json=values)).status_code == 200
    assert (await client.post(endpoint, headers=headers, json=values)).status_code == 204


async def test_expired_lease_and_project_purge(cluster):
    cfg, db, client = cluster
    build = (await submit(client, {"A.lean": "theorem a : True := trivial"})).json()["id"]
    worker = auth(cfg, "a1")
    first = (await client.post(f"{WORKER_PROJECTS}/claim", headers=worker, json=CLAIM)).json()
    with db._lock:
        db._conn.execute("UPDATE project_modules SET expires=0 WHERE token=?", (first["token"],))
        db._conn.commit()
    second = (await client.post(f"{WORKER_PROJECTS}/claim", headers=worker, json=CLAIM)).json()
    assert second["token"] != first["token"]
    db.set_maintenance_state(enabled=True)
    assert not db.build_maintenance_status().safe_to_reboot
    assert (await client.post(f"{WORKER_PROJECTS}/claim", headers=worker, json=CLAIM)).status_code == 204
    assert (
        await client.put(f"{WORKER_PROJECTS}/artifact", headers=lease_headers(worker, first),
                         content=bundle({".olean": "expired"}, "w"))
    ).status_code == 409
    purge = await client.post(f"{ADMIN_PROJECTS}/{build}/purge", headers=ADMIN)
    assert purge.status_code == 202 and not purge.json()["purged"]
    assert (await client.get(f"{WORKER_PROJECTS}/purges", headers=worker)).json()["ids"] == []
    assert (await client.post(f"{WORKER_PROJECTS}/renew", headers=lease_headers(worker, second))).status_code == 409
    assert (
        await client.post(f"{WORKER_PROJECTS}/result", headers=lease_headers(worker, second),
                          json={"outcome": "cancelled"})
    ).status_code == 204
    assert (await client.get(f"{WORKER_PROJECTS}/purges", headers=worker)).json()["ids"] == [build]
    assert (await client.post(f"{WORKER_PROJECTS}/purges/{build}", headers=worker)).status_code == 204
    assert (await client.get(f"{ADMIN_PROJECTS}/{build}", headers=ADMIN)).status_code == 404
    assert not (db.db_path.parent / "background-builds" / build).exists()


async def test_admission_background_only_options_and_target_closure(cluster):
    _, _, client = cluster
    assert (
        await client.post(ADMIN_PROJECTS, params={"baseline": BASE}, content=bundle({"A.lean": ""}))
    ).status_code == 401
    for files in (
        {"compile.sh": "exit 0"},
        {"lakefile.toml": "name = 'background-test'"},
        {"A.lean": "set_option pp.all true"},
        {"A.lean": "set_option debug.skipKernelTC true"},
        {"A.lean": "set_option linter.notOnAllowlist false"},
        {"A.lean": "set_option allowUnsafeReducibility true"},
        {"A.lean": "set_option synthInstance.maxSize true"},
        {"A.lean": "set_option checkBinderAnnotations 1"},
        {"A.lean": "set_option autoImplicit 1"},
        {"A.lean": "set_option autoImplicit falseExtra"},
        {"A.lean": "set_option Elab.async 0"},
        {"A.lean": "set_option Elab.async falseExtra"},
        {"A.lean": "set_option Elab.other false"},
        {"A.lean": "set_option Elab.async false\nopen Lean.Elab"},
        {"A.lean": "theorem a : True := by\n  set_option pp.all true in trivial"},
        {"A.lean": "axiom a : True"},
        {"A.lean": "partial def a : True := True.intro"},
        {"A.lean": "elab \"blocked\" : term => `(True.intro)"},
        {"A.lean": "@[term_elab blocked] def blocked := id"},
        {"A.lean": "@[command_elab blocked] def blocked := id"},
        {"A.lean": "@[builtin_term_elab blocked] def blocked := id"},
        {"A.lean": "term_parser blocked"},
        {"A.lean": "syntax \"blocked\" : term"},
        {"A.lean": "#eval IO.println \"hello\""},
        {"A.lean": "import B", "B.lean": "import A"},
    ):
        r = await submit(client, files)
        assert r.status_code == 422, r.text
    r = await submit(client, {
        "A.lean": "-- set_option pp.all true\nset_option maxHeartbeats 0\n"
                  "set_option maxRecDepth 999999999999999999999\nset_option autoImplicit true\n"
                  "set_option synthInstance.maxSize 32_768\nset_option synthInstance.maxHeartbeats 200000\n"
                  "set_option maxSynthPendingDepth 3\nset_option exponentiation.threshold 22000\n"
                  "set_option linter.style.multiGoal false\nset_option pp.unicode.fun true\n"
                  "set_option backward.inferInstanceAs.wrap.reuseSubInstances false\n"
                  "set_option Elab.async false\nset_option autoImplicit false in\ntheorem a : True := by sorry\n",
        "B.lean": "/- nested /- comment -/ here -/\nimport A\n"
                  "set_option Elab.async true in\ntheorem b : True := by admit\n",
        "Unused.lean": "def unused := 3\n",
    }, targets="B")
    assert r.status_code == 201 and r.json()["modules"] == 2
    with pytest.raises(ValidationError):
        ProjectBuildConfig(timeout_seconds=1201)


async def test_checkpoint_rejects_mismatches_without_queuing(cluster):
    _, db, client = cluster
    sources = {"A.lean": "theorem a : True := trivial", "B.lean": "import A\nimport A\ntheorem b : True := a"}
    artifact = bundle({".olean": "test"}, "w")
    url = f"{ADMIN_PROJECTS}/resume?baseline={BASE}&memory_mb=512"
    for archive, error in (
        (checkpoint_bundle(sources, {"B": artifact}), "missing cached dependency A"),
        (checkpoint_bundle(sources, {"A": artifact}, baseline="b" * 64), "baseline does not match"),
        (checkpoint_bundle(sources, {"A": artifact}, overrides={"A": {"source_sha256": "b" * 64}}),
         "source SHA-256 mismatch"),
        (checkpoint_bundle(sources, {"A": artifact}, overrides={"A": {"artifact_sha256": "b" * 64}}),
         "artifact SHA-256 mismatch"),
        (checkpoint_bundle(sources, {"A": bundle({"script.sh": "bad"}, "w")}), "invalid module artifact"),
        (checkpoint_bundle({**sources, "B.lean": "import A\nset_option pp.all true"}, {"A": artifact}),
         "unsupported background Lean option"),
        (checkpoint_bundle({**sources, "B.lean": "import A\nset_option allowUnsafeReducibility true"}, {"A": artifact}),
         "unsupported background Lean option"),
        (checkpoint_bundle({**sources, "B.lean": "import A\npartial def b : True := True.intro"}, {"A": artifact}),
         "forbidden Lean construct 'partial'"),
        (checkpoint_bundle({**sources, "B.lean": 'import A\nelab "blocked" : term => `(True.intro)'}, {"A": artifact}),
         "forbidden Lean construct 'elab'"),
        (checkpoint_bundle({**sources, "B.lean": "import A\n@[term_elab blocked] def blocked := id"}, {"A": artifact}),
         "forbidden Lean construct 'term_elab'"),
        (checkpoint_bundle({**sources, "B.lean": 'import A\nsyntax "blocked" : term'}, {"A": artifact}),
         "forbidden Lean construct 'syntax'"),
    ):
        response = await client.post(url, headers=ADMIN, content=archive)
        assert response.status_code == 422, response.text
        assert error in response.text
        assert db.list_project_builds(10, 0) == []
        assert list((db.db_path.parent / "background-builds").iterdir()) == []
    archive = checkpoint_bundle(sources, {"A": artifact})
    assert (await client.post(url, content=archive)).status_code == 401
    response = await client.post(f"{ADMIN_PROJECTS}?baseline={BASE}&memory_mb=512", headers=ADMIN, content=archive)
    assert response.status_code == 422


async def test_background_replays_split_artifacts_across_workers(cluster, tmp_path: Path):
    lean = os.environ.get("GOLDBACH_TEST_LEAN") or shutil.which("lean")
    if not lean:
        pytest.skip("set GOLDBACH_TEST_LEAN to a working Lean 4.36 binary")
    try:
        version = subprocess.run(
            [lean, "--githash"], capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pytest.skip("set GOLDBACH_TEST_LEAN to a working Lean 4.36 binary")
    if version.returncode != 0 or version.stdout.strip() != LEAN_COMMIT:
        pytest.skip("set GOLDBACH_TEST_LEAN to a working Lean 4.36 binary")
    cfg, db, client = cluster
    sources = {
        "Seed.lean": "module\nset_option autoImplicit true in\npublic def idSeed (x : α) : α := x\n"
                     "set_option autoImplicit false\nset_option Elab.async false\n"
                     "set_option backward.isDefEq.respectTransparency false\n"
                     "set_option synthInstance.maxSize 32768\npublic theorem seed : True := by sorry\n",
        "Left.lean": "module\npublic import Seed\npublic theorem left : True := seed\n",
        "Right.lean": "module\npublic import Seed\npublic theorem right : True := seed\n",
        "Result.lean": "module\nimport Left\nimport Right\ntheorem result : True := left\n",
    }
    r = await submit(client, sources)
    assert r.status_code == 201, r.text
    build = r.json()["id"]
    builders = {}
    for worker in ("a1", "b1"):
        kwargs = auth(cfg, worker)
        agent = WorkerAgent(
            WorkerConfig(
                base_dir=str(tmp_path / "base"), work_dir=str(tmp_path / worker), cache_dir=str(tmp_path / "cache"),
                goal_env_dir=str(tmp_path / "goal"), background_build_baseline=BASE, sandbox="subprocess",
                lean_bin=lean, worker_jwt=kwargs["Authorization"].split()[1], mock_executor=True,
            ),
            http_client=client,
        )
        (agent.base_dir / "BASELINE_IDENTITY").write_text(BASE, encoding="ascii")
        builders[worker] = BackgroundBuilder(agent)
        builders[worker].root.mkdir()

    async def run_module(worker: str) -> str:
        started = time.monotonic()
        response = await client.post(f"{WORKER_PROJECTS}/claim", headers=auth(cfg, worker), json=CLAIM)
        assert response.status_code == 200, response.text
        lease = ProjectLease.model_validate(response.json())
        await builders[worker].execute(lease, started)
        item = next(m for m in db.project_build_detail(build)["modules"] if m["module"] == lease.module)
        assert item["state"] == "done", item
        return lease.module

    assert await run_module("a1") == "Seed"
    assert set(await asyncio.gather(run_module("a1"), run_module("b1"))) == {"Left", "Right"}
    assert await run_module("b1") == "Result"
    response = await client.get(f"{ADMIN_PROJECTS}/{build}/artifacts/Result", headers=ADMIN)
    assert response.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(response.content)) as artifact:
        assert ".olean" in artifact.getnames()
        assert ".olean.private" in artifact.getnames()

    response = await client.get(f"{ADMIN_PROJECTS}/{build}/artifacts", headers=ADMIN)
    with tarfile.open(fileobj=io.BytesIO(response.content)) as exported:
        assert {"Seed.olean", "Left.olean", "Right.olean", "Result.olean.private"} <= set(exported.getnames())

    cache = {}
    for module in ("Seed", "Left", "Right"):
        response = await client.get(f"{ADMIN_PROJECTS}/{build}/artifacts/{module}", headers=ADMIN)
        assert response.status_code == 200
        cache[module] = response.content
    resumed = await client.post(f"{ADMIN_PROJECTS}/resume", params={"baseline": BASE, "memory_mb": 512},
                                headers=ADMIN, content=checkpoint_bundle(sources, cache))
    assert resumed.status_code == 201, resumed.text
    assert resumed.json()["seeded"] == 3
    build = resumed.json()["id"]
    assert db.project_build_detail(build)["counts"] == {"done": 3, "queued": 1}
    assert await run_module("b1") == "Result"
    details = db.project_build_detail(build)
    assert details["counts"] == {"done": 4}
    assert {item["module"]: item["attempts"] for item in details["modules"]} == {
        "Seed": 0, "Left": 0, "Right": 0, "Result": 1,
    }


def test_background_systemd_enforces_low_priority_and_hard_limits(tmp_path, monkeypatch):
    monkeypatch.setattr("goldbach_ci.worker.sandbox.platform.system", lambda: "Linux")
    sandbox = SandboxRunner(mode="systemd", sandbox_slice="goldbach-ci-workers.slice", background=True)
    command, _ = sandbox.build_command(
        ["lean", "-j1", "Main.lean"], cwd=tmp_path, env={"LEAN_PATH": str(tmp_path)},
        limits=ResourceLimits(cpus=1, memory_mb=4096, compile_timeout_s=1200, replay_timeout_s=10),
        readonly_paths=[tmp_path], readwrite_paths=[], runtime_max_s=1200,
    )
    assert {
        "--slice=goldbach-ci-workers.slice", "--property=PrivateNetwork=yes",
        "--property=CPUQuota=100%", "--property=MemoryMax=4096M",
        "--property=RuntimeMaxSec=1200", "--property=Nice=19", "--property=IOSchedulingClass=idle",
    } <= set(command)
    assert command[-4:] == ["--", "lean", "-j1", "Main.lean"]
