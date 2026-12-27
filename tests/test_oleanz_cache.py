"""Tests for optional `oleanz-v1` specialized `.olean` cache compression."""

from __future__ import annotations

import os
import shutil
import stat
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import httpx2
import pytest

from goldbach_ci.master.app import create_app
from goldbach_ci.master.db import MasterStore
from goldbach_ci.master.db_schema import utc_now
from goldbach_ci.master.jwt_auth import issue_worker_jwt
from goldbach_ci.master.scheduler import MasterRuntime
from goldbach_ci.shared import hashing
from goldbach_ci.shared.config import CacheConfig, MasterConfig, StorageConfig, WorkerConfig
from goldbach_ci.shared.hashing import (
    OLEAN_SPLIT_COMPRESSION,
    OLEANZ_COMPRESSION,
    OLEANZ_MAGIC,
    decode_olean_file,
    pack_oleanz_bundle,
    sha256_bytes,
    unpack_oleanz_bundle,
)
from goldbach_ci.shared.protocol import (
    ArtifactDescriptor,
    ArtifactKind,
    CacheUploadedRequest,
    JobKind,
    JobResultRequest,
    ResourceLimits,
    TrustLevel,
    UploadedItem,
    Verdict,
)
from goldbach_ci.worker import cache as cache_module
from goldbach_ci.worker.cache import SharedLocalCache


def _write_fake_oleanz(tmp_path: Path, body: str, name: str = "fake-oleanz") -> Path:
    script = tmp_path / name
    script.write_text(f"#!{sys.executable}\n{textwrap.dedent(body)}", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


_STUB_OLEANZ = """
import json, pathlib, sys
args = sys.argv[1:]
cmd = args[0]
out = None
inputs = []
i = 1
while i < len(args):
    a = args[i]
    if a in ("-o", "--output"):
        out = pathlib.Path(args[i + 1]); i += 2
    elif a in ("--mode", "--level", "--max-size", "--threads"):
        i += 2
    elif a.startswith("-"):
        i += 1
    else:
        inputs.append(pathlib.Path(a)); i += 1

if cmd == "compress":
    payload = []
    for p in inputs:
        s = p.name
        suf = ".olean.private" if s.endswith(".olean.private") else (
            ".olean.server" if s.endswith(".olean.server") else ".olean"
        )
        payload.append([suf, p.read_bytes().hex()])
    out.write_bytes(b"OLNZ\\x01" + json.dumps(payload).encode())
elif cmd == "decompress":
    raw = inputs[0].read_bytes()
    assert raw.startswith(b"OLNZ\\x01")
    items = json.loads(raw[5:].decode())
    base = str(out).removesuffix(".olean")
    for suf, hx in items:
        pathlib.Path(base + suf).write_bytes(bytes.fromhex(hx))
else:
    sys.exit(2)
"""


def test_cache_storage_key_oleanz() -> None:
    assert (
        MasterRuntime.cache_storage_key(
            ArtifactKind.OLEAN, "abc", "Conjectures.Goldbach.X", compression=OLEANZ_COMPRESSION
        )
        == "artifacts/Conjectures/Goldbach/X/abc.oleanz"
    )
    assert (
        MasterRuntime.cache_storage_key(ArtifactKind.OLEAN, "abc", compression=OLEANZ_COMPRESSION)
        == "cache/olean/abc.oleanz"
    )


def test_worker_config_oleanz_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "CI_WORKER_OLEANZ_ENABLED",
        "CI_WORKER_OLEANZ_BIN",
        "CI_WORKER_OLEANZ_LEVEL",
        "CI_WORKER_OLEANZ_MODE",
    ):
        monkeypatch.delenv(key, raising=False)
    cfg = WorkerConfig.load()
    assert cfg.oleanz_enabled is False
    assert cfg.oleanz_bin == "oleanz"
    assert cfg.oleanz_level == 4
    assert cfg.oleanz_mode == "s11"

    monkeypatch.setenv("CI_WORKER_OLEANZ_ENABLED", "true")
    monkeypatch.setenv("CI_WORKER_OLEANZ_BIN", "/opt/bin/oleanz")
    monkeypatch.setenv("CI_WORKER_OLEANZ_LEVEL", "99")
    monkeypatch.setenv("CI_WORKER_OLEANZ_MODE", "s4")
    cfg2 = WorkerConfig.load()
    assert cfg2.oleanz_enabled is True
    assert cfg2.oleanz_bin == "/opt/bin/oleanz"
    assert cfg2.oleanz_level == 19
    assert cfg2.oleanz_mode == "s4"

    monkeypatch.setenv("CI_WORKER_OLEANZ_MODE", "s13")
    cfg3 = WorkerConfig.load()
    assert cfg3.oleanz_mode == "s13"

    monkeypatch.setenv("CI_WORKER_OLEANZ_MODE", "s12")
    cfg4 = WorkerConfig.load()
    assert cfg4.oleanz_mode == "s12"

    monkeypatch.setenv("CI_WORKER_OLEANZ_MODE", "invalid")
    with pytest.raises(ValueError, match="CI_WORKER_OLEANZ_MODE"):
        WorkerConfig.load()


def test_oleanz_stub_roundtrip_single_and_split(tmp_path: Path) -> None:
    fake_bin = _write_fake_oleanz(tmp_path, _STUB_OLEANZ)
    cache = SharedLocalCache(tmp_path / "cache", max_gb=1.0)
    up_dir = tmp_path / "up"
    up_dir.mkdir()

    # 3-part split bundle
    src_split = tmp_path / "src_split"
    src_split.mkdir()
    mod = src_split / "Demo.olean"
    p_main, p_srv, p_prv = b"MAIN-DATA", b"SRV-DATA", b"PRV-DATA"
    mod.write_bytes(p_main)
    Path(str(mod) + ".server").write_bytes(p_srv)
    Path(str(mod) + ".private").write_bytes(p_prv)
    cached_split = cache.put_from_file(ArtifactKind.OLEAN, "k_split", mod)

    # Disabled (None) preserves legacy uncompressed olean-split-v1
    _, _, _, _, legacy_comp = cache.stage_olean_for_upload(cached_split, "k_split", up_dir, level=4)
    assert legacy_comp == OLEAN_SPLIT_COMPRESSION

    # Empty string when explicitly enabled must fail loudly (not silently fall back)
    with pytest.raises(FileNotFoundError, match="empty"):
        cache.stage_olean_for_upload(cached_split, "k_split", up_dir, oleanz_bin="")

    # Enabled compresses 3-part to .oleanz
    up_path, up_size, up_sha, up_md5, comp = cache.stage_olean_for_upload(
        cached_split, "k_split", up_dir, oleanz_bin=str(fake_bin), oleanz_mode="s11", oleanz_level=6
    )
    assert comp == OLEANZ_COMPRESSION
    assert up_path.name == "k_split.oleanz"
    assert up_size == up_path.stat().st_size
    assert up_sha == sha256_bytes(up_path.read_bytes())
    assert up_md5 is not None

    dst = tmp_path / "out" / "Demo.olean"
    prim_sz, prim_sha = decode_olean_file(up_path, dst, compression=OLEANZ_COMPRESSION, oleanz_bin=str(fake_bin))
    assert (prim_sz, prim_sha) == (len(p_main), sha256_bytes(p_main))
    assert dst.read_bytes() == p_main
    assert Path(str(dst) + ".server").read_bytes() == p_srv
    assert Path(str(dst) + ".private").read_bytes() == p_prv
    assert Path(str(dst) + ".split").is_file()

    # Single-part decoded onto same `dst` removes stale .server/.private/.split companions
    single = tmp_path / "Single.olean"
    single.write_bytes(b"ONLY-MAIN")
    cached_single = cache.put_from_file(ArtifactKind.OLEAN, "k_single", single)
    s_path, _, _, _, s_comp = cache.stage_olean_for_upload(
        cached_single, "k_single", up_dir, oleanz_bin=str(fake_bin)
    )
    assert s_comp == OLEANZ_COMPRESSION
    s_sz, s_sha = decode_olean_file(s_path, dst, compression=OLEANZ_COMPRESSION, oleanz_bin=str(fake_bin))
    assert (s_sz, s_sha) == (len(b"ONLY-MAIN"), sha256_bytes(b"ONLY-MAIN"))
    assert dst.read_bytes() == b"ONLY-MAIN"
    for suffix in (".server", ".private", ".split"):
        assert not Path(str(dst) + suffix).exists()


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("copy_only", [False, True])
def test_oleanz_concurrent_snapshot_survives_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, split: bool, copy_only: bool
) -> None:
    cache = SharedLocalCache(tmp_path / "cache")
    uploads = tmp_path / "upload"
    keys = [f"key{i}" for i in range(4)]
    suffixes = ("", ".server", ".private") if split else ("",)
    for key in keys:
        for suffix in suffixes:
            (cache.olean_dir / f"{key}.olean{suffix}").write_bytes((key + suffix).encode())

    if copy_only:
        def no_link(*args, **kwargs):
            raise OSError("cross-device link")

        monkeypatch.setattr(os, "link", no_link)

    def replace_generation():
        with cache._try_prune_lock() as acquired:
            assert acquired, "compressor still holds cache lock"
            for key in keys:
                original = cache.path_for(ArtifactKind.OLEAN, key)
                cache._remove_olean(original)
                original.write_bytes(b"replacement")

    ready = Barrier(len(keys), action=replace_generation, timeout=10)

    def pack(src, dst, **kwargs):
        ready.wait()  # all four distinct keys must reach the codec together
        parts = hashing.olean_part_paths(src)
        key = dst.stem
        assert [p.read_bytes() for p in parts] == [(key + s).encode() for s in suffixes]
        dst.write_bytes(b"wire")
        return 4, *hashing.sha256_and_md5_b64_file(dst)

    monkeypatch.setattr(cache_module, "pack_oleanz_bundle", pack)

    def stage(key):
        src = cache.path_for(ArtifactKind.OLEAN, key)
        return cache.stage_olean_for_upload(src, key, uploads, oleanz_bin="stub")

    with ThreadPoolExecutor(max_workers=len(keys)) as pool:
        results = list(pool.map(stage, keys))
    assert all(r[-1] == OLEANZ_COMPRESSION for r in results)
    assert not list(uploads.glob(".olean-snapshot-*"))


def test_failed_codec_cleans_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = SharedLocalCache(tmp_path / "cache")
    src = cache.path_for(ArtifactKind.OLEAN, "key")
    src.write_bytes(b"cached")
    uploads = tmp_path / "upload"

    def fail(*args, **kwargs):
        raise RuntimeError("codec failed")

    monkeypatch.setattr(cache_module, "pack_oleanz_bundle", fail)
    with pytest.raises(RuntimeError, match="codec failed"):
        cache.stage_olean_for_upload(src, "key", uploads, oleanz_bin="stub")
    assert not list(uploads.iterdir())
    assert src.read_bytes() == b"cached"


def test_oleanz_rejects_invalid_inputs_and_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_bin = _write_fake_oleanz(tmp_path, _STUB_OLEANZ)
    dst = tmp_path / "out.olean"

    # Unpaired OLNZ magic rejected when compression metadata missing
    unpaired = tmp_path / "unpaired.bin"
    unpaired.write_bytes(OLEANZ_MAGIC + b"[]")
    with pytest.raises(ValueError, match="requires matching compression metadata"):
        decode_olean_file(unpaired, dst, compression="")

    # Wrong magic when compression=oleanz-v1
    bad_magic = tmp_path / "bad.oleanz"
    bad_magic.write_bytes(b"NOT-OLNZ")
    with pytest.raises(ValueError, match="invalid oleanz magic"):
        unpack_oleanz_bundle(bad_magic, dst, oleanz_bin=str(fake_bin))

    # Unsupported mode
    src = tmp_path / "a.olean"
    src.write_bytes(b"abc")
    with pytest.raises(ValueError, match="unsupported oleanz mode"):
        pack_oleanz_bundle(src, tmp_path / "a.oleanz", oleanz_bin=str(fake_bin), mode="bogus")

    # Missing binary
    with pytest.raises(FileNotFoundError):
        pack_oleanz_bundle(src, tmp_path / "a.oleanz", oleanz_bin=str(tmp_path / "no-such-bin"))

    # Malicious 2-part output (missing .server)
    two_part = _write_fake_oleanz(
        tmp_path,
        """
        import pathlib, sys
        out = pathlib.Path(sys.argv[sys.argv.index("-o") + 1])
        out.write_bytes(b"a")
        pathlib.Path(str(out) + ".private").write_bytes(b"b")
        """,
        name="two-part",
    )
    with pytest.raises(ValueError, match="unexpected oleanz archive members"):
        unpack_oleanz_bundle(unpaired, dst, oleanz_bin=str(two_part))

    # Extra stray file output
    stray = _write_fake_oleanz(
        tmp_path,
        """
        import pathlib, sys
        out = pathlib.Path(sys.argv[sys.argv.index("-o") + 1])
        out.write_bytes(b"a")
        (out.parent / "extra.bin").write_bytes(b"x")
        """,
        name="stray",
    )
    with pytest.raises(ValueError, match="unexpected oleanz archive members"):
        unpack_oleanz_bundle(unpaired, dst, oleanz_bin=str(stray))

    # Symlink output rejected
    sym = _write_fake_oleanz(
        tmp_path,
        """
        import os, pathlib, sys
        out = pathlib.Path(sys.argv[sys.argv.index("-o") + 1])
        os.symlink("/etc/hosts", out)
        """,
        name="sym",
    )
    with pytest.raises(ValueError, match="regular files"):
        unpack_oleanz_bundle(unpaired, dst, oleanz_bin=str(sym))

    # Non-zero exit
    fail_bin = _write_fake_oleanz(tmp_path, "import sys; sys.stderr.write('boom'); sys.exit(1)", name="fail")
    with pytest.raises(ValueError, match="boom"):
        unpack_oleanz_bundle(unpaired, dst, oleanz_bin=str(fail_bin))

    # Wire size limit
    monkeypatch.setattr(hashing, "OLEANZ_MAX_WIRE_BYTES", 2)
    with pytest.raises(ValueError, match="wire size limit exceeded"):
        unpack_oleanz_bundle(unpaired, dst, oleanz_bin=str(fake_bin))


@pytest.mark.asyncio
async def test_e2e_master_worker_oleanz_upload_and_register(tmp_path: Path) -> None:
    cfg = MasterConfig(
        public_url="http://testserver",
        db_path=str(tmp_path / "master.sqlite"),
        logs_dir=str(tmp_path / "logs"),
        jwt_secret="o" * 40,
        web_token="web-secret-token-1234",
        admin_token="admin-secret-token",
        tiers={"standard": ResourceLimits(cpus=4, memory_mb=4096, compile_timeout_s=60, replay_timeout_s=60)},
        cache=CacheConfig(remote_sync=True),
        storage=StorageConfig(backend="local", local_dir=str(tmp_path / "storage")),
    )
    cfg.ensure_runtime_secrets()
    app = create_app(cfg, start_loops=False)
    store: MasterStore = app.state.store

    wire_bytes = OLEANZ_MAGIC + b"fake-wire-payload"
    wire_sha = sha256_bytes(wire_bytes)
    ckey = "c" * 64

    store.create_job(
        job_id="job-oleanz-1",
        task_id="T-1",
        kind=JobKind.VERIFY_PROOF,
        tier="standard",
        module="Conjectures.Goldbach.OleanzTest",
        entry_file="lean/Conjectures/Goldbach/OleanzTest.lean",
        frozen_statement="theorem t : True := trivial",
        statement_sha256="0" * 64,
        statement_imports=[],
        submission_dag={"Conjectures.Goldbach.OleanzTest": []},
        external_dag={},
        external_sources_sha256={},
        submitter="tester",
        submitter_github_id=1,
        submitted_at=utc_now(),
        model="m",
        harness="h",
        harness_version="1",
        callback_url=None,
        bundle_key=None,
        bundle_sha256=None,
        file_count=1,
        max_attempts=1,
        target_main_sha="1" * 40,
    )
    leased = store.lease_next_job(worker_id="w-1", tier="standard", base_snapshot_id=None, lease_timeout_s=300)
    assert leased is not None
    lease_token = leased["lease_token"]
    jwt_tok = issue_worker_jwt(
        secret=cfg.jwt_secret, worker_id="w-1", tier="standard", trust=TrustLevel.TRUSTED
    ).jwt
    headers = {"Authorization": f"Bearer {jwt_tok}"}

    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.post(
            "/api/worker/v1/jobs/job-oleanz-1/result",
            headers=headers,
            json=JobResultRequest(
                lease_token=lease_token,
                verdict=Verdict.ACCEPTED,
                new_artifacts=[
                    ArtifactDescriptor(
                        cache_key=ckey,
                        module="Conjectures.Goldbach.OleanzTest",
                        kind=ArtifactKind.OLEAN,
                        size_bytes=len(wire_bytes),
                        sha256=wire_sha,
                        compression=OLEANZ_COMPRESSION,
                    )
                ],
            ).model_dump(mode="json"),
        )
        assert res.status_code == 200
        grants = res.json()["upload_grants"]
        assert len(grants) == 1
        assert grants[0]["url"].split("?")[0].endswith(".oleanz")
        assert grants[0]["compression"] == OLEANZ_COMPRESSION

        put_resp = await client.put(grants[0]["url"], content=wire_bytes)
        assert put_resp.status_code in (200, 201)

        up_resp = await client.post(
            "/api/worker/v1/jobs/job-oleanz-1/cache-uploaded",
            headers=headers,
            json=CacheUploadedRequest(
                lease_token=lease_token,
                uploaded=[
                    UploadedItem(
                        cache_key=ckey,
                        kind=ArtifactKind.OLEAN,
                        module="Conjectures.Goldbach.OleanzTest",
                        size_bytes=len(wire_bytes),
                        sha256=wire_sha,
                        compression=OLEANZ_COMPRESSION,
                    )
                ],
            ).model_dump(mode="json"),
        )
        assert up_resp.status_code == 200
        assert up_resp.json() == {"registered": 1, "failed": []}

        rec = store.lookup_cache_object(ckey, ArtifactKind.OLEAN)
        assert rec is not None
        assert rec["storage_key"].endswith(".oleanz")
        assert rec["compression"] == OLEANZ_COMPRESSION
    store.close()


def test_oleanz_real_binary_roundtrip_if_available(tmp_path: Path) -> None:
    real_bin = os.environ.get("GOLDBACH_TEST_OLEANZ_BIN") or shutil.which("oleanz")
    if not real_bin or not Path(real_bin).is_file():
        pytest.skip("oleanz binary not installed (set GOLDBACH_TEST_OLEANZ_BIN to enable)")

    src = tmp_path / "Sample.olean"
    sample_env = os.environ.get("GOLDBACH_TEST_OLEAN_SAMPLE")
    if sample_env and Path(sample_env).is_file():
        base_sample = Path(sample_env)
        p_main = base_sample.read_bytes()
        p_srv = Path(str(base_sample) + ".server").read_bytes()
        p_prv = Path(str(base_sample) + ".private").read_bytes()
    else:
        p_main = b"olean\x02\x01" + b"\x00" * 89
        p_srv = b"server-fallback-bytes"
        p_prv = b"private-fallback-bytes"

    src.write_bytes(p_main)
    Path(str(src) + ".server").write_bytes(p_srv)
    Path(str(src) + ".private").write_bytes(p_prv)

    modes_to_test: tuple[str, ...] = ("s11", "s4")
    import subprocess as _sp

    ver_out = _sp.run([real_bin, "--version"], capture_output=True, text=True, check=False).stdout.strip()
    if "0.4." in ver_out or "0.5." in ver_out:
        modes_to_test = ("s13", "s12", "s11", "s4")
    elif "0.3." in ver_out:
        modes_to_test = ("s12", "s11", "s4")

    for mode in modes_to_test:
        arch = tmp_path / f"Sample.{mode}.oleanz"
        sz, sha, _ = pack_oleanz_bundle(src, arch, oleanz_bin=real_bin, mode=mode, level=4)
        assert sz == arch.stat().st_size
        assert sha == sha256_bytes(arch.read_bytes())

        out = tmp_path / f"out_{mode}" / "Sample.olean"
        prim_sz, prim_sha = decode_olean_file(arch, out, compression=OLEANZ_COMPRESSION, oleanz_bin=real_bin)
        assert (prim_sz, prim_sha) == (len(p_main), sha256_bytes(p_main))
        assert out.read_bytes() == p_main
        assert Path(str(out) + ".server").read_bytes() == p_srv
        assert Path(str(out) + ".private").read_bytes() == p_prv
        assert Path(str(out) + ".split").is_file()

    # Tampered archive fails SHA-256 verification inside oleanz
    tampered = tmp_path / "tampered.oleanz"
    data = bytearray((tmp_path / "Sample.s11.oleanz").read_bytes())
    data[-1] ^= 0xFF
    tampered.write_bytes(bytes(data))
    with pytest.raises(ValueError, match="oleanz decompress failed"):
        unpack_oleanz_bundle(tampered, tmp_path / "bad_out.olean", oleanz_bin=real_bin)


@pytest.mark.asyncio
async def test_worker_dual_mode_download_and_stage_wiring(tmp_path: Path) -> None:
    from goldbach_ci.worker.agent import WorkerAgent

    fake_bin = _write_fake_oleanz(tmp_path, _STUB_OLEANZ)
    src = tmp_path / "Mod.olean"
    src.write_bytes(b"M1")
    Path(str(src) + ".server").write_bytes(b"S1")
    Path(str(src) + ".private").write_bytes(b"P1")

    up_cfg = WorkerConfig(
        worker_id="w-up",
        master_url="http://master.local",
        jwt_token="tok",
        work_dir=str(tmp_path / "w_up"),
        cache_dir=str(tmp_path / "c_up"),
        base_dir=str(tmp_path / "base"),
        goal_env_dir=str(tmp_path / "goal-env"),
        oleanz_enabled=True,
        oleanz_bin=str(fake_bin),
        oleanz_mode="s4",
        oleanz_level=7,
    )
    up_client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda req: httpx2.Response(404)), base_url="http://master.local"
    )
    w_up = WorkerAgent(up_cfg, http_client=up_client)
    try:
        cached = w_up.cache.put_from_file(ArtifactKind.OLEAN, "k1", src)
        up_path, up_sz, up_sha, _, up_comp = w_up._stage_olean_for_upload(
            cached, "k1", 2, sha256_bytes(b"M1"), None, tmp_path / "stage"
        )
        assert up_comp == OLEANZ_COMPRESSION
        wire_bytes = up_path.read_bytes()
    finally:
        await w_up.close()
        await up_client.aclose()

    # Worker with oleanz_enabled=False (Phase 1 rollout) still decodes oleanz-v1 downloads
    dl_cfg = WorkerConfig(
        worker_id="w-dl",
        master_url="http://master.local",
        jwt_token="tok",
        work_dir=str(tmp_path / "w_dl"),
        cache_dir=str(tmp_path / "c_dl"),
        base_dir=str(tmp_path / "base"),
        goal_env_dir=str(tmp_path / "goal-env"),
        oleanz_enabled=False,
        oleanz_bin=str(fake_bin),
    )
    dl_client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda req: httpx2.Response(200, content=wire_bytes)),
        base_url="http://master.local",
    )
    w_dl = WorkerAgent(dl_cfg, http_client=dl_client)
    try:
        out = tmp_path / "dl" / "Mod.olean"
        w_sz, w_sha, r_sz, r_sha = await w_dl._download_olean_to_file(
            "http://master.local/api/storage/v1/obj/k1.oleanz",
            out,
            compression=OLEANZ_COMPRESSION,
            client=dl_client,
        )
        assert (w_sz, w_sha) == (up_sz, up_sha)
        assert (r_sz, r_sha) == (2, sha256_bytes(b"M1"))
        assert out.read_bytes() == b"M1"
        assert Path(str(out) + ".server").read_bytes() == b"S1"
        assert Path(str(out) + ".private").read_bytes() == b"P1"
        assert Path(str(out) + ".split").is_file()
    finally:
        await w_dl.close()
        await dl_client.aclose()


def test_pack_bootstrap_olnz_slim_cache_and_roundtrip(tmp_path: Path) -> None:
    import importlib.util
    import sqlite3

    tool_path = Path(__file__).resolve().parents[1] / "tools" / "pack_bootstrap_olnz.py"
    spec = importlib.util.spec_from_file_location("pack_bootstrap_olnz", tool_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # 1. Test slim_local_olean_cache (dry-run vs apply)
    cache_dir = tmp_path / "cache"
    olean_dir = cache_dir / "olean"
    olean_dir.mkdir(parents=True)
    (olean_dir / "hot_key.olean").write_bytes(b"H" * 100)
    (olean_dir / "recent_key.olean").write_bytes(b"R" * 100)
    (olean_dir / "cold_old.olean").write_bytes(b"C" * 200)
    (olean_dir / "evicted_key.olean").write_bytes(b"E" * 300)

    db_path = tmp_path / "master.sqlite"
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE cache_objects (cache_key TEXT, kind TEXT, status TEXT, hit_count INT, last_hit_at TEXT, created_at TEXT)"
    )
    now_iso = utc_now().isoformat().replace("+00:00", "Z")
    con.executemany(
        "INSERT INTO cache_objects VALUES (?, 'olean', ?, ?, ?, ?)",
        [
            ("hot_key", "available", 3, "2025-01-01T00:00:00Z", "2025-01-01T00:00:00Z"),
            ("recent_key", "available", 0, None, now_iso),
            ("cold_old", "available", 0, None, "2025-01-01T00:00:00Z"),
            ("evicted_key", "evicted", 0, None, now_iso),
        ],
    )
    con.commit()
    con.close()

    dry = mod.slim_local_olean_cache(cache_dir, db_path, keep_recent_days=14, apply=False)
    assert dry["keep_files"] == 2
    assert dry["prune_candidate_files"] == 2
    assert dry["deleted_files"] == 0
    assert (olean_dir / "cold_old.olean").exists()

    applied = mod.slim_local_olean_cache(cache_dir, db_path, keep_recent_days=14, apply=True)
    assert applied["deleted_files"] == 2
    assert (olean_dir / "hot_key.olean").exists()
    assert (olean_dir / "recent_key.olean").exists()
    assert not (olean_dir / "cold_old.olean").exists()
    assert not (olean_dir / "evicted_key.olean").exists()

    # 2. Test pack_base -> unpack_base with real oleanz v0.4.0 if available
    real_bin = os.environ.get("GOLDBACH_TEST_OLEANZ_BIN") or shutil.which("oleanz")
    if real_bin and Path(real_bin).is_file():
        import subprocess as _sp

        ver_out = _sp.run([real_bin, "--version"], capture_output=True, text=True, check=False).stdout.strip()
        if "0.4." in ver_out or "0.5." in ver_out:
            src_tree = tmp_path / "base_src"
            (src_tree / "lib" / "Pkg").mkdir(parents=True)
            (src_tree / "lib" / "Pkg" / "A.olean").write_bytes(b"olean\x02\x01" + b"\x00" * 89)
            (src_tree / "lib" / "Pkg" / "A.olean.server").write_bytes(b"srv-data")
            (src_tree / "lib" / "Pkg" / "A.olean.private").write_bytes(b"prv-data")
            (src_tree / "lib" / "Pkg" / "A.ir").write_bytes(b"ir-payload")
            (src_tree / "lakefile.toml").write_text('name = "test"\n', encoding="utf-8")

            bundle = tmp_path / "bundle"
            manifest = mod.pack_base(src_tree, bundle, oleanz_bin=real_bin, mode="s13", level=4, threads=2)
            assert manifest["olean_files"] == 3
            assert manifest["non_olean_files"] == 2

            dst_tree = tmp_path / "base_dst"
            mod.unpack_base(bundle, dst_tree, oleanz_bin=real_bin, threads=2)
            for rel in ("lib/Pkg/A.olean", "lib/Pkg/A.olean.server", "lib/Pkg/A.olean.private", "lib/Pkg/A.ir", "lakefile.toml"):
                assert (dst_tree / rel).read_bytes() == (src_tree / rel).read_bytes()
