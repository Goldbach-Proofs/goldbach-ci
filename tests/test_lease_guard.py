"""Attempt-scoped lease expiry, pool ceilings and cgroup IO sampling."""
import asyncio
import time
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest

from goldbach_ci.shared.config import WorkerConfig
from goldbach_ci.shared.protocol import (
    ActiveJobProgress,
    JobKind,
    JobPhase,
    JobResultRequest,
    ResourceLimits,
    Verdict,
    WorkerLeaseResponse,
)
from goldbach_ci.worker import sandbox
from goldbach_ci.worker.agent import WorkerAgent, _LeaseGuard


@pytest.fixture
def worker(tmp_path):
    return WorkerAgent(WorkerConfig(
        work_dir=str(tmp_path / 'work'), cache_dir=str(tmp_path / 'cache'),
        base_dir=str(tmp_path / 'base'), mock_executor=True, expected_lean_version='4.36.0',
    ), http_client=AsyncMock())


def lease(seconds=300):
    return WorkerLeaseResponse(
        job_id='job_test', task_id='test', attempt=1, lease_token='attempt-A',
        lease_expires_at=time.time() + seconds, kind=JobKind.VERIFY_PROOF,
        tier='grh', module='Conjectures.Test', resource_limits=ResourceLimits(
            cpus=8, memory_mb=65536, compile_timeout_s=1800, replay_timeout_s=1800,
        ),
    )


def active(worker, job):
    worker._current_job = ActiveJobProgress(job_id=job.job_id, lease_token=job.lease_token, stage='starting')
    worker._current_cancel = asyncio.Event()
    worker._lease_guard = _LeaseGuard(job, worker._current_cancel)
    return worker._lease_guard


def response(code=200, **kwargs):
    return httpx2.Response(code, json={'server_time': time.time(), **kwargs},
                           request=httpx2.Request('POST', 'http://localhost/'))


@pytest.mark.asyncio
async def test_expired_delivery_is_never_started(worker):
    worker._run_mock_job = AsyncMock()
    await worker._execute_leased_job(lease(-10))
    worker._run_mock_job.assert_not_called()
    assert worker._current_job is None


@pytest.mark.asyncio
@pytest.mark.parametrize('raise_on_cancel', [True, False])
async def test_expiry_cancels_without_false_result_or_upload(worker, raise_on_cancel):
    stopped = asyncio.Event()

    async def compute(job, root, log, cancel):
        await cancel.wait()
        stopped.set()
        assert worker._current_job is None
        if raise_on_cancel:
            raise RuntimeError('cancelled')
        return JobResultRequest(lease_token=job.lease_token, verdict=Verdict.REJECTED), {}

    worker._run_mock_job = compute
    worker._client.post.return_value = response(accepted_offset=0)
    await asyncio.wait_for(worker._execute_leased_job(lease(0.25)), 3)
    assert stopped.is_set() and worker._lease_guard is None and not worker._stop.is_set()
    assert all(call.args[0].endswith('/logs') for call in worker._client.post.await_args_list)
    assert not any(t.get_name() == 'worker-lease-watch' for t in asyncio.all_tasks())


@pytest.mark.asyncio
async def test_master_restart_then_graceful_drain_renews_lease(worker):
    job = lease(20)
    guard = active(worker, job)
    worker.request_graceful_stop()
    worker._client.post.side_effect = [TimeoutError(), response(lease_extended_s=120),
                                       response(accepted=True, lease_extended_s=300)]
    before = guard.deadline
    with pytest.raises(TimeoutError):
        await worker.send_heartbeat_once()
    assert guard.deadline == before and not guard.cancel.is_set()
    await worker.send_heartbeat_once()
    assert guard.deadline > before + 90
    await worker._report_phase(job, JobPhase.COMPILING)
    assert guard.deadline > before + 270 and not guard.cancel.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('code', [200, 401, 403])
async def test_cancel_and_auth_failure_stop_active_lease(worker, code):
    job = lease()
    guard = active(worker, job)
    worker._client.post.return_value = response(code, cancel_jobs=[job.job_id])
    await worker.send_heartbeat_once()
    assert guard.lost and guard.cancel.is_set() and worker._current_job is None
    assert worker._stop.is_set() == (code != 200)


@pytest.mark.asyncio
async def test_old_heartbeat_must_not_cancel_or_renew_new_attempt(worker):
    job = lease()
    active(worker, job)
    pending = asyncio.Event()
    release = asyncio.Event()

    async def delayed(*args, **kwargs):
        pending.set()
        await release.wait()
        return response(cancel_jobs=[job.job_id], lease_extended_s=900)

    worker._client.post.side_effect = delayed
    task = asyncio.create_task(worker.send_heartbeat_once())
    await asyncio.wait_for(pending.wait(), 3)
    guard = active(worker, job.model_copy(update={'lease_token': 'attempt-B'}))
    before = guard.deadline
    release.set()
    await task
    assert guard.deadline == before and not guard.cancel.is_set()


@pytest.mark.asyncio
async def test_phase_denial_stops_lease_and_suppresses_later_phase(worker):
    job = lease()
    guard = active(worker, job)
    worker._client.post.return_value = response(403)
    await worker._report_phase(job, JobPhase.COMPILING)
    assert guard.lost and guard.cancel.is_set()
    await worker._report_phase(job, JobPhase.COMPILED)
    assert worker._client.post.await_count == 1


@pytest.mark.asyncio
async def test_watchdog_rechecks_renewal_and_ignores_late_ack(worker):
    guard = active(worker, lease(300))
    guard.deadline = time.monotonic() + 0.05
    watch = asyncio.create_task(worker._watch_lease(guard))
    await asyncio.sleep(0)
    guard.renew(time.monotonic(), 60)
    await asyncio.sleep(0.08)
    assert not guard.cancel.is_set()
    watch.cancel()
    await asyncio.gather(watch, return_exceptions=True)
    guard.deadline = time.monotonic() - 1
    await worker._watch_lease(guard)
    guard.renew(time.monotonic(), 300)
    assert guard.deadline < time.monotonic() and guard.lost


@pytest.mark.asyncio
async def test_cancellation_while_applying_limits_prevents_sandbox_spawn(monkeypatch, tmp_path):
    runner = sandbox.SandboxRunner(mode='subprocess')
    cancel = asyncio.Event()
    launch = AsyncMock()
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', launch)
    monkeypatch.setattr(runner, 'ensure_pool_limits', lambda _: cancel.set())
    result = await runner.run(['lean'], cwd=tmp_path, env={}, limits=lease().resource_limits,
                              timeout_s=2, cancel_event=cancel)
    assert result.cancelled
    launch.assert_not_called()


@pytest.fixture
def pool(monkeypatch):
    monkeypatch.setattr(sandbox.platform, 'system', lambda: 'Linux')
    monkeypatch.setenv('CI_WORKER_POOL_MEMORY_MAX_MB', '28672')
    monkeypatch.setenv('CI_WORKER_POOL_SWAP_MAX_MB', '8192')
    return sandbox.SandboxRunner(worker_id='grh-1', sandbox_slice='goldbach-ci-workers.slice', sandbox_swap_mb=65536)


def test_operator_limits_survive_different_jobs(pool, monkeypatch):
    run = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(sandbox.subprocess, 'run', run)
    lim = lease().resource_limits
    for size in (65536, 4096, 65536):
        pool.ensure_pool_limits(lim.model_copy(update={'memory_mb': size}))
        cmd = run.call_args.args[0]
        assert f'MemoryMax={min(size, 28672)}M' in cmd and 'MemorySwapMax=8192M' in cmd
    assert run.call_count == 3
    monkeypatch.setenv('CI_WORKER_POOL_SWAP_MAX_MB', '0')
    pool.ensure_pool_limits(lim)
    assert 'MemorySwapMax=0' in run.call_args.args[0]
    assert sandbox.SandboxRunner(background=True, worker_id='background').pool_limits(65536) == (65536, 0, False)
    assert sandbox.SandboxRunner().pool_limits(65536) == (65536, 0, False)


@pytest.mark.asyncio
async def test_caps_published_to_heartbeat(worker, pool):
    worker.sandbox = pool
    worker.cfg.max_memory_mb = 65536
    worker._client.post.return_value = response()
    await worker.send_heartbeat_once()
    body = worker._client.post.call_args.kwargs['json']
    assert (body['worker_mem_limit_mb'], body['worker_swap_limit_mb']) == (28672, 8192)


@pytest.mark.asyncio
async def test_explicit_cap_failure_never_launches_uncapped(pool, monkeypatch, tmp_path):
    launch = AsyncMock()
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', launch)
    monkeypatch.setattr(sandbox.subprocess, 'run', Mock(return_value=Mock(returncode=1)))
    with pytest.raises(RuntimeError, match='uncapped'):
        await pool.run(['lean'], cwd=tmp_path, env={}, limits=lease().resource_limits, timeout_s=2)
    launch.assert_not_called()
    assert pool._configured_pool_key is None
    monkeypatch.setenv('CI_WORKER_POOL_MEMORY_MAX_MB', '0')
    with pytest.raises(ValueError):
        pool.ensure_pool_limits(lease().resource_limits)


def test_pool_io_pressure_optional(pool, tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, '_slice_cgroup_dir', lambda _: tmp_path)
    (tmp_path / 'memory.pressure').write_text('some avg60=2.3\nfull avg60=1.1\n')
    assert pool.sample_pool_pressure().io_full_avg60 == 0.0
    (tmp_path / 'io.pressure').write_text('some avg60=99.0\nfull avg60=89.3\n')
    sample = pool.sample_pool_pressure()
    assert sample.io_full_avg60 == 89.3 and sample.psi_full_avg60 == 1.1
