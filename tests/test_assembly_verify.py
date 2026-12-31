import hashlib
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from goldbach_ci.shared.protocol import ProofManifest, Verdict

ENTRY = "Conjectures.Desk.Assembly.Part"
DEP = "Conjectures.Desk.Support"


@pytest.fixture
def batch(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "tools"))
    v = importlib.import_module("assembly_verify")
    for key, path in {"ROOT": tmp_path, "SRC": tmp_path / "src", "OUT": tmp_path / "out"}.items():
        monkeypatch.setattr(v.build, key, path)
    sources = {}
    for name, raw in [(ENTRY, f"module\npublic import {DEP}\n".encode()), (DEP, b"import Mathlib\n")]:
        source = v.build.SRC / Path(*name.split(".")).with_suffix(".lean")
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(raw)
        sources[name] = hashlib.sha256(raw).hexdigest()
    request = {"exports": [ENTRY], "sources": sources}
    (tmp_path / "batch.json").write_text(json.dumps(request))
    return v, request


@pytest.mark.parametrize("case", ["source", "extra", "cached", "omitted", "disconnected", "injection", "duplicate"])
def test_reject_unreviewed_input(batch, tmp_path, case):
    v, req = batch
    if case == "source":
        req["sources"][DEP] = "0" * 64
    elif case == "extra":
        (tmp_path / "src" / "other.olean").touch()
    elif case == "cached":
        (tmp_path / "out").mkdir()
    elif case == "omitted":
        del req["sources"][DEP]
    elif case == "disconnected":
        req["exports"] = [DEP]
    elif case == "injection":
        req["exports"] = [ENTRY + "\n#eval 0"]
    elif case == "duplicate":
        req["exports"].append(ENTRY)
    (tmp_path / "batch.json").write_text(json.dumps(req))
    with pytest.raises(ValueError):
        v.load_batch()
    assert not (tmp_path / "verified.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "build", "split", "audit", "replay", "partial", "manifest", "smoke", "drift"])
async def test_all_stages_are_required(batch, tmp_path, monkeypatch, failure):
    v, req = batch
    calls = []

    async def build(**kwargs):
        calls.append("build")
        if failure == "build":
            raise RuntimeError("build failed")
        for name in req["sources"]:
            p = tmp_path / "out" / Path(*name.split(".")).with_suffix(".olean")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.touch()
            if name == ENTRY:
                p.with_suffix(".olean.server").touch()
                if failure != "split":
                    p.with_suffix(".olean.private").touch()

    async def audit():
        calls.append("audit")
        if failure == "audit":
            raise ValueError("audit rejected")

    manifest = ProofManifest(module=ENTRY, theorem="", axioms=[], entry_sha256=req["sources"][ENTRY],
                             files_sha256=req["sources"] if failure != "manifest" else {})

    async def replay(**kw):
        calls.append("replay")
        assert kw["kind"] == "verify_project"
        assert kw["compiled_modules"] == sorted(req["sources"])
        assert kw["submission_modules"] == set(req["sources"])
        assert kw["files_sha256"] == req["sources"]
        return SimpleNamespace(verdict=Verdict.REJECTED if failure == "replay" else Verdict.ACCEPTED,
                               manifest=manifest, diagnostic="rejection",
                               replayed_modules={ENTRY} if failure == "partial" else set(req["sources"]))

    async def sandbox(argv, **kw):
        calls.append("consumer")
        consumer = Path(argv[-1])
        assert consumer.read_text() == f"import {ENTRY}\n"
        assert consumer in kw["readonly_paths"] and v.build.OUT in kw["readonly_paths"]
        assert kw["readwrite_paths"] == [tmp_path / "consume"]
        if failure == "drift":
            next((tmp_path / "src").rglob("*.lean")).write_bytes(b"changed")
        return SimpleNamespace(returncode=int(failure == "smoke"), stderr="error", stdout="")

    monkeypatch.setattr(v.build, "build", build)
    monkeypatch.setattr(v.owner_audit, "audit", audit)
    monkeypatch.setattr(v, "LeckRunner", Mock(return_value=SimpleNamespace(verify_submission=AsyncMock(side_effect=replay))))
    monkeypatch.setattr(v, "discover_base_olean_dirs", lambda _: [])
    monkeypatch.setattr(v.build.BOX, "run", sandbox)
    result = tmp_path / "verified.json"
    if failure:
        with pytest.raises((ValueError, RuntimeError)):
            await v.verify()
        assert not result.exists()
    else:
        await v.verify()
        assert calls == ["build", "audit", "replay", "consumer"]
        assert json.loads(result.read_bytes()) == dict(req, verdict="accepted", manifest=manifest.model_dump(mode="json"))
