"""Protocol and file layout for isolated, compile-only project builds."""

from __future__ import annotations

import shutil
import tarfile
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from .baseline import MODULE_NAME
from .protocol import ResourceLimits

BACKGROUND_TIER = "background_build"
ADMIN_PROJECTS = "/api/admin/v1/background-builds"
WORKER_PROJECTS = "/api/worker/v1/background-builds"
MAX_MODULE_SECONDS = 1200
BUILD_ARTIFACT_SUFFIXES = (".olean", ".olean.private", ".olean.server", ".ir")


class ProjectHostQuota(BaseModel):
    workers: list[str] = Field(min_length=1)
    cpus: int = Field(ge=1)
    memory_mb: int = Field(ge=256)
    reserve_memory_mb: int = Field(default=2048, ge=0)
    max_cpu_pct: float = Field(default=80, gt=0, le=100)
    use_idle_cpus: bool = False


class ProjectBuildConfig(BaseModel):
    # No endpoints or worker reservations until an operator configures hosts.
    hosts: dict[str, ProjectHostQuota] = Field(default_factory=dict)
    max_source_mb: int = Field(default=512, ge=1)
    max_artifact_mb: int = Field(default=512, ge=1)
    max_checkpoint_mb: int = Field(default=32768, ge=1)
    max_modules: int = Field(default=50000, ge=1)
    lease_seconds: int = Field(default=90, ge=30)
    max_attempts: int = Field(default=3, ge=1)
    timeout_seconds: int = Field(default=MAX_MODULE_SECONDS, ge=10, le=MAX_MODULE_SECONDS)

    @model_validator(mode="after")
    def validate_hosts(self) -> ProjectBuildConfig:
        self.worker_hosts()
        return self

    def accepts_worker(self, worker: str, tier: str) -> bool:
        return tier == BACKGROUND_TIER and worker in self.worker_hosts()

    def worker_hosts(self) -> dict[str, str]:
        workers: dict[str, str] = {}
        for host, quota in self.hosts.items():
            for worker in quota.workers:
                if worker in workers:
                    raise ValueError(f"project worker {worker} is assigned more than once")
                workers[worker] = host
        return workers


class ProjectClaim(BaseModel):
    baseline: str = Field(pattern=r"^[a-f0-9]{64}$")
    cpu_pct: float = Field(ge=0, le=100)
    available_memory_mb: int = Field(ge=0)
    max_memory_mb: int = Field(ge=0)
    lanes: int = Field(ge=1, le=64)
    idle_cpu_slots: int | None = Field(default=None, ge=0)
    total_budget_mb: int | None = Field(default=None, ge=0)


class ProjectDependency(BaseModel):
    module: str
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class ProjectLease(BaseModel):
    build: str = Field(pattern=r"^[a-f0-9]{32}$")
    module: str
    token: str
    ttl_seconds: int
    limits: ResourceLimits
    source_digest: str
    max_source_bytes: int
    max_artifact_bytes: int
    dependencies: list[ProjectDependency]


class ProjectResult(BaseModel):
    outcome: Literal["failed", "retry", "cancelled"]
    diagnostic: str = Field(default="", max_length=16384)


class ProjectBuildEventInput(BaseModel, extra="forbid"):
    """An operator supplied diagnostic or repair note for a background build."""

    module: str = Field(default="", max_length=512)
    kind: Literal["note", "diagnostic", "repair"] = "note"
    diagnostic: str = Field(default="", max_length=16384)
    repair: str = Field(default="", max_length=16384)
    actor: str = Field(default="", max_length=256)


Sha256 = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class CheckpointModule(BaseModel, extra="forbid"):
    source_sha256: Sha256
    artifact_sha256: Sha256


class ProjectCheckpoint(BaseModel, extra="forbid"):
    baseline: Sha256
    modules: dict[str, CheckpointModule] = Field(min_length=1)


def module_path(module: str) -> Path:
    if not MODULE_NAME.fullmatch(module):
        raise ValueError(f"unsupported Lean module name: {module}")
    return Path(*module.split("."))


def read_module_artifact(archive: Path, destination: Path | None = None) -> None:
    """Validate a module artifact and optionally unpack it into a fresh directory."""
    seen: set[str] = set()
    with tarfile.open(archive, "r:") as bundle:
        for entry in bundle:
            name = entry.name
            if (name not in BUILD_ARTIFACT_SUFFIXES or name in seen or not entry.isfile()
                    or entry.issparse() or entry.size <= 0):
                raise ValueError(f"invalid module artifact member: {name}")
            seen.add(name)
            if destination is not None:
                content = bundle.extractfile(entry)
                if content is None:
                    raise ValueError(f"missing module artifact member: {name}")
                with content, (destination / name).open("xb") as out:
                    shutil.copyfileobj(content, out)
    if ".olean" not in seen:
        raise ValueError("module artifact has no .olean")
