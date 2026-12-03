"""gateway_state.json ``active_agents`` returns to 0 when a cron run ends (hermes-agent-dkt.78).

Live 2026-12-03: a cron job ran and completed, and afterwards the state file kept
``active_agents: 1`` (so ``/api/status`` said busy) while the control socket's ``active-work``
said 0. The count is computed live (``_active_work_count`` includes cron's running-job set) but is
only persisted at turn boundaries. The owner drain that runs a cron turn persists when it ends,
while the scheduler still holds the job's registration, so the file recorded the job as live work;
the release that followed persisted nothing.

These drive a cron-style run through the real dispatch (``cron.scheduler._submit_with_guard``: its
registration and the release in its ``finally``) and the real count/persist path on the runner.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from gateway import status
from tests.gateway.restart_test_helpers import make_restart_runner


@pytest.fixture(autouse=True)
def _clean_cron_running_set():
    import cron.scheduler as sched

    def clear():
        sched._running_job_ids.clear()
        sched._running_fire_owners.clear()
        sched._running_since.clear()
        sched._running_futures.clear()
        sched._running_registration_owners.clear()
        sched.set_running_set_listener(None)

    clear()
    yield
    clear()


def _persisted_active_agents() -> int:
    assert status.flush_runtime_status(timeout=5.0)
    return (status.read_runtime_status() or {}).get("active_agents")


async def _settle(loop_turns: int = 5) -> None:
    for _ in range(loop_turns):
        await asyncio.sleep(0)


async def _run_cron_job(runner, body):
    """Dispatch one cron job; mid-run the owner loop persists the count (as the owner drain's done
    callback does for a cron turn), then ``body()`` finishes the job (returns or raises)."""
    import cron.scheduler as sched

    loop = asyncio.get_running_loop()
    seen_mid_run = []

    def process_job(_job):
        async def turn_boundary():
            runner._persist_active_agents()

        asyncio.run_coroutine_threadsafe(turn_boundary(), loop).result(timeout=5)
        seen_mid_run.append(_persisted_active_agents())
        return body()

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = sched._submit_with_guard({"id": "price-watch", "name": "price-watch"}, pool, process_job)
        assert fut is not None
        try:
            await asyncio.wrap_future(fut)
        except RuntimeError:
            pass
    await _settle()
    return seen_mid_run


@pytest.mark.asyncio
async def test_cron_run_end_republishes_zero_active_agents():
    runner, _adapter = make_restart_runner()
    runner._watch_cron_work_count(asyncio.get_running_loop())
    status.write_runtime_status(gateway_state="running", active_agents=0)

    seen_mid_run = await _run_cron_job(runner, lambda: True)

    assert seen_mid_run == [1], "the in-flight cron job is counted while it runs"
    assert runner._active_work_count() == 0, "the live count (control socket) is 0 once the job ends"
    assert _persisted_active_agents() == 0, "gateway_state.json must agree with the live count"
    assert status.read_runtime_status()["gateway_state"] == "running"


@pytest.mark.asyncio
async def test_cron_run_that_raises_still_republishes_zero():
    runner, _adapter = make_restart_runner()
    runner._watch_cron_work_count(asyncio.get_running_loop())
    status.write_runtime_status(gateway_state="running", active_agents=0)

    def boom():
        raise RuntimeError("cron turn failed")

    seen_mid_run = await _run_cron_job(runner, boom)

    assert seen_mid_run == [1]
    assert runner._active_work_count() == 0
    assert _persisted_active_agents() == 0


@pytest.mark.asyncio
async def test_listener_cleared_leaves_cron_bookkeeping_working():
    """Without a gateway listener (CLI ticks, after shutdown) registration and release still work."""
    import cron.scheduler as sched

    assert sched.try_register_running_job("solo")
    assert "solo" in sched.get_running_job_ids()
    sched.release_running_job("solo")
    assert "solo" not in sched.get_running_job_ids()


def test_failing_listener_never_breaks_registration():
    import cron.scheduler as sched

    def broken():
        raise RuntimeError("listener down")

    sched.set_running_set_listener(broken)
    assert sched.try_register_running_job("solo")
    sched.release_running_job("solo")
    assert "solo" not in sched.get_running_job_ids()
