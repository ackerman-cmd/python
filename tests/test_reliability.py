import asyncio
import errno
import json
import logging
from dataclasses import replace
from unittest.mock import patch

import pytest

from school_lab.adapters.dto import parse_submission
from school_lab.adapters.memory_jobs import MemoryJobs
from school_lab.analyzers.basic import LengthAnalyzer
from school_lab.application.jobs import Dispatcher, DispatcherUnavailable, Status, Work
from school_lab.application.retry import RetryPolicy, TransientFailure, is_transient
from school_lab.domain.models import AnalysisContext, AnalysisReport


@pytest.fixture
def work(payload: dict[str, object], context: AnalysisContext) -> Work:
    return Work(parse_submission(payload), context, "length", "1.0")


async def terminal(store: MemoryJobs, job_id) -> None:
    async with asyncio.timeout(5):
        while (await store.get(job_id)).status in (
            Status.PENDING,
            Status.RUNNING,
            Status.RETRY_WAIT,
        ):
            await asyncio.sleep(0)


@pytest.mark.parametrize("failures", [0, 1, 2, 3])
def test_finite_attempts_keep_same_job_and_history(work: Work, failures: int) -> None:
    async def scenario() -> None:
        calls = 0

        async def run(value: Work) -> AnalysisReport:
            nonlocal calls
            calls += 1
            if calls <= failures:
                raise TransientFailure("secret input must not appear in logs")
            return LengthAnalyzer().analyze(value.submission, value.context)

        store = MemoryJobs()
        dispatcher = Dispatcher(store, run, retry_policy=RetryPolicy(base_delay=0))
        await dispatcher.start()
        try:
            job = await dispatcher.enqueue(work, "s", "retry")
            await terminal(store, job.job_id)
            final = await store.get(job.job_id)
            assert calls == min(failures + 1, 3)
            assert final.execution_no == calls
            assert final.status == (Status.FAILED if failures == 3 else Status.SUCCEEDED)
            assert final.error_code == ("retries_exhausted" if failures == 3 else None)
            assert len(await store.history(job.job_id)) == calls
            assert len(store.jobs) == 1
            assert len(store.reports) == int(failures < 3)
            assert (await dispatcher.enqueue(work, "s", "retry")).job_id == job.job_id
        finally:
            await dispatcher.close()

    asyncio.run(scenario())


def test_permanent_is_not_retried_and_logs_are_safe(work: Work, caplog) -> None:
    async def scenario() -> None:
        calls = 0

        async def run(value: Work) -> AnalysisReport:
            nonlocal calls
            calls += 1
            raise ValueError("a-secret-token")

        store = MemoryJobs()
        dispatcher = Dispatcher(store, run)
        await dispatcher.start()
        try:
            job = await dispatcher.enqueue(work, "s", "permanent")
            await terminal(store, job.job_id)
            assert calls == 1
            events = [json.loads(r.message) for r in caplog.records if r.message.startswith("{")]
            assert {
                "correlation_id",
                "job_id",
                "attempt_no",
                "status",
                "duration_ms",
                "error_code",
                "analyzer_version",
            } <= events[-1].keys()
            assert events[-1]["error_code"] == "analysis_error"
            assert "a-secret-token" not in caplog.text
            assert work.submission.code not in caplog.text
        finally:
            await dispatcher.close()

    with caplog.at_level(logging.INFO, logger="school_lab.application.jobs"):
        asyncio.run(scenario())


def test_exhausted_writes_make_dispatcher_unready_and_release_slots(work: Work) -> None:
    async def run(value: Work) -> AnalysisReport:
        return LengthAnalyzer().analyze(value.submission, value.context)

    async def scenario() -> None:
        store = MemoryJobs()
        dispatcher = Dispatcher(store, run, retry_policy=RetryPolicy(base_delay=0))
        await dispatcher.start()
        try:
            with patch.object(store, "finish", side_effect=OSError("secret-db-dsn")) as write:
                job = await dispatcher.enqueue(work, "s", "outage")
                await asyncio.wait_for(dispatcher.recovery_needed.wait(), 2)
                assert write.call_count == 3
                assert not dispatcher.ready and not dispatcher._active
                with pytest.raises(DispatcherUnavailable):
                    await dispatcher.enqueue(work, "s", "blocked")
                assert (await store.get(job.job_id)).status == Status.RUNNING
        finally:
            await dispatcher.close()
        restored = Dispatcher(store, run, retry_policy=RetryPolicy(base_delay=0))
        await restored.start()
        try:
            await terminal(store, job.job_id)
            assert (await store.get(job.job_id)).execution_no == 2
            assert len(store.reports) == 1
            assert (await store.history(job.job_id))[0]["status"] == "interrupted"
        finally:
            await restored.close()

    asyncio.run(scenario())


def test_retry_delay_is_bounded_and_deterministic() -> None:
    policy = RetryPolicy(base_delay=1, max_delay=3, random_value=lambda: 0.5)
    assert [policy.delay(i) for i in range(1, 5)] == [0.5, 1, 1.5, 1.5]
    with pytest.raises(ValueError):
        RetryPolicy(max_attempts=0)
    with pytest.raises(ValueError):
        replace(policy, base_delay=float("inf"))
    with pytest.raises(ValueError):
        replace(policy, random_value=lambda: -1).delay(1)


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(errno.EACCES, "denied"),
        FileNotFoundError(errno.ENOENT, "missing"),
        OSError(errno.EINVAL, "bad input"),
    ],
)
def test_invalid_local_operation_is_permanent(error: OSError) -> None:
    assert not is_transient(error)


def test_cancel_during_retry_transition_stays_cancelled(work: Work) -> None:
    async def scenario() -> None:
        store = MemoryJobs()
        entered, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def run(value: Work) -> AnalysisReport:
            nonlocal calls
            calls += 1
            raise TransientFailure("temporary")

        original_retry = store.retry

        async def delayed_retry(*args, **kwargs):
            entered.set()
            await release.wait()
            await original_retry(*args, **kwargs)

        dispatcher = Dispatcher(store, run, retry_policy=RetryPolicy(base_delay=0))
        with patch.object(store, "retry", side_effect=delayed_retry):
            await dispatcher.start()
            try:
                job = await dispatcher.enqueue(work, "s", "cancel-transient")
                await asyncio.wait_for(entered.wait(), 2)
                cancel = asyncio.create_task(dispatcher.cancel(job.job_id))
                await asyncio.sleep(0)
                release.set()
                assert (await asyncio.wait_for(cancel, 2)).status == Status.CANCELLED
                await asyncio.sleep(0)
                assert calls == 1 and not store.reports
                assert (await store.get(job.job_id)).status == Status.CANCELLED
            finally:
                release.set()
                await dispatcher.close()

    asyncio.run(scenario())


def test_interrupted_shutdown_recovers_other_inflight_job(work: Work) -> None:
    async def scenario() -> None:
        started = asyncio.Event()

        async def hold(value: Work) -> AnalysisReport:
            started.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        store = MemoryJobs()
        dispatcher = Dispatcher(store, hold)
        await dispatcher.start()
        job = await dispatcher.enqueue(work, "s", "inflight")
        await asyncio.wait_for(started.wait(), 2)
        await dispatcher.close(interrupted=True)
        assert (await store.get(job.job_id)).status == Status.RUNNING
        await store.recover(3)
        assert (await store.get(job.job_id)).status == Status.RETRY_WAIT
        assert (await store.history(job.job_id))[0]["status"] == "interrupted"

    asyncio.run(scenario())
