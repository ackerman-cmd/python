import asyncio
from dataclasses import replace
from unittest.mock import patch

import pytest

from school_lab.adapters.dto import parse_submission
from school_lab.adapters.memory_jobs import MemoryJobs
from school_lab.adapters.process_runner import run_process
from school_lab.analyzers.basic import LengthAnalyzer
from school_lab.application.jobs import (
    Dispatcher,
    KeyConflict,
    QueueFull,
    ReportRejected,
    Status,
    Work,
)
from school_lab.domain.models import AnalysisContext, AnalysisReport


class ControlledAnalyzer:
    """A closed gate can hold a job indefinitely or release it with an error."""

    def __init__(self) -> None:
        self.started: asyncio.Queue[str] = asyncio.Queue()
        self.gate = asyncio.Event()
        self.active = 0
        self.peak = 0
        self.cancelled = asyncio.Event()

    async def __call__(self, work: Work) -> AnalysisReport:
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.started.put_nowait(work.submission.submission_id)
        try:
            await self.gate.wait()
            if work.submission.submission_id == "fail":
                raise ValueError("Controlled failure")
            return LengthAnalyzer().analyze(work.submission, work.context)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        finally:
            self.active -= 1


@pytest.fixture
def work(payload: dict[str, object], context: AnalysisContext) -> Work:
    return Work(parse_submission(payload), context, "length", "1.0")


async def settled(store: MemoryJobs) -> None:
    async with asyncio.timeout(5):
        while any(j.status in (Status.PENDING, Status.RUNNING) for j in store.jobs.values()):
            await asyncio.sleep(0)


def test_twenty_jobs_three_slots_collect_errors(work: Work) -> None:
    async def scenario() -> None:
        store, runner = MemoryJobs(), ControlledAnalyzer()
        dispatcher = Dispatcher(store, runner, concurrency_limit=3, queue_limit=17)
        await dispatcher.start()
        try:
            for i in range(20):
                submission = replace(work.submission, submission_id=str(i) if i else "fail")
                await dispatcher.enqueue(replace(work, submission=submission), "student", str(i))
            for _ in range(3):
                await asyncio.wait_for(runner.started.get(), 2)
            assert runner.active == 3
            assert sum(j.status == Status.PENDING for j in store.jobs.values()) == 17
            with pytest.raises(QueueFull):
                await dispatcher.enqueue(work, "student", "overflow")
            runner.gate.set()
            await settled(store)
            assert runner.peak == 3 and runner.active == 0
            assert len(store.reports) == 19
            (failure,) = [j for j in store.jobs.values() if j.status == Status.FAILED]
            assert failure.error_code == "analysis_error"
            assert all(j.started_at and j.finished_at for j in store.jobs.values())
        finally:
            await dispatcher.close()

    asyncio.run(scenario())


def test_cancel_before_and_during_execution_and_shutdown(work: Work) -> None:
    async def scenario() -> None:
        store, runner = MemoryJobs(), ControlledAnalyzer()
        dispatcher = Dispatcher(store, runner, concurrency_limit=1, queue_limit=1)
        await dispatcher.start()
        first = await dispatcher.enqueue(work, "s", "1")
        await asyncio.wait_for(runner.started.get(), 2)
        pending = await dispatcher.enqueue(work, "s", "2")
        cancelled = await dispatcher.cancel(pending.job_id)
        assert cancelled.status == Status.CANCELLED and cancelled.started_at is None
        second = await dispatcher.enqueue(work, "s", "3")
        await dispatcher.cancel(first.job_id)
        assert runner.cancelled.is_set()
        assert (await dispatcher.status(first.job_id)).status == Status.CANCELLED
        await asyncio.wait_for(runner.started.get(), 2)
        await dispatcher.close()
        assert runner.active == 0 and not store.reports
        assert (await dispatcher.status(second.job_id)).status == Status.CANCELLED

    asyncio.run(scenario())


def test_timeout_replay_conflict_and_new_attempt(work: Work) -> None:
    async def scenario() -> None:
        store, runner = MemoryJobs(), ControlledAnalyzer()
        dispatcher = Dispatcher(store, runner, concurrency_limit=1, queue_limit=0, timeout=0.1)
        await dispatcher.start()
        try:
            job = await dispatcher.enqueue(work, "s", "one")
            assert (await dispatcher.enqueue(work, "s", "one")).job_id == job.job_id
            with pytest.raises(KeyConflict):
                await dispatcher.enqueue(replace(work, analyzer_id="template"), "s", "one")
            await asyncio.wait_for(runner.cancelled.wait(), 2)
            await settled(store)
            timed_out = await dispatcher.status(job.job_id)
            assert (timed_out.status, timed_out.error_code) == (Status.TIMED_OUT, "timeout")
            runner.gate.set()
            retry = await dispatcher.enqueue(work, "s", "two")
            assert retry.attempt_no == 2 and retry.job_id != job.job_id
            await settled(store)
            assert (await dispatcher.cancel(retry.job_id)).status == Status.SUCCEEDED
        finally:
            await dispatcher.close()

    asyncio.run(scenario())


def test_real_process_report_and_reaping(work: Work) -> None:
    async def scenario() -> None:
        async with asyncio.timeout(15):
            report = await run_process(work)
            assert report.submission_hash == work.fingerprint[0]
            created = asyncio.Event()
            processes = []
            original_spawn = asyncio.create_subprocess_exec

            async def launch(*args, **kwargs):
                child = await original_spawn(
                    args[0], "-c", "import sys; sys.stdin.buffer.read()", **kwargs
                )
                processes.append(child)
                created.set()
                return child

            with patch("school_lab.adapters.process_runner.asyncio.create_subprocess_exec", launch):
                task = asyncio.create_task(run_process(work))
                await created.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert processes[0].returncode is not None

    asyncio.run(scenario())


def test_failed_report_save_does_not_lose_next_job(work: Work) -> None:
    class FaultyStore(MemoryJobs):
        async def finish(self, job_id, status, code=None, report=None):
            if status == Status.SUCCEEDED and not self.reports and report.submission_id == "broken":
                raise ReportRejected("report constraint violation")
            await super().finish(job_id, status, code, report)

    async def scenario() -> None:
        store, runner = FaultyStore(), ControlledAnalyzer()
        runner.gate.set()
        dispatcher = Dispatcher(store, runner, concurrency_limit=1)
        await dispatcher.start()
        try:
            broken = replace(work, submission=replace(work.submission, submission_id="broken"))
            first = await dispatcher.enqueue(broken, "s", "first")
            second = await dispatcher.enqueue(work, "s", "second")
            await settled(store)
            assert (await store.get(first.job_id)).error_code == "persistence_error"
            assert list(store.reports) == [second.job_id]
        finally:
            await dispatcher.close()

    asyncio.run(scenario())


def test_shutdown_reaps_every_runner_even_when_storage_is_down(work: Work) -> None:
    async def scenario() -> None:
        store, runner = MemoryJobs(), ControlledAnalyzer()
        dispatcher = Dispatcher(store, runner, concurrency_limit=2)
        await dispatcher.start()
        for key in ("first", "second"):
            await dispatcher.enqueue(work, "s", key)
            await asyncio.wait_for(runner.started.get(), 2)
        with patch.object(store, "finish", side_effect=OSError("database unavailable")):
            with pytest.raises(OSError):
                await dispatcher.close()
        assert runner.active == 0
        await store.recover()
        assert all(job.error_code == "interrupted" for job in store.jobs.values())

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "expected", [Status.SUCCEEDED, Status.FAILED, Status.TIMED_OUT, Status.CANCELLED]
)
def test_retries_only_the_terminal_write(work: Work, expected: Status) -> None:
    async def scenario() -> None:
        store = MemoryJobs()
        attempted, resume_write = asyncio.Event(), asyncio.Event()
        calls = 0
        writes = 0

        async def runner(value: Work) -> AnalysisReport:
            nonlocal calls
            calls += 1
            if expected == Status.FAILED:
                raise ValueError("analysis failure")
            if expected == Status.TIMED_OUT:
                await asyncio.Event().wait()
            if expected == Status.CANCELLED:
                raise asyncio.CancelledError
            return LengthAnalyzer().analyze(value.submission, value.context)

        original_finish = store.finish

        async def transient(*args, **kwargs):
            nonlocal writes
            writes += 1
            if writes == 1:
                attempted.set()
                raise OSError("first transaction unavailable")
            await resume_write.wait()
            await original_finish(*args, **kwargs)

        service = Dispatcher(store, runner, concurrency_limit=1, queue_limit=0, timeout=0.1)
        with patch.object(store, "finish", side_effect=transient):
            await service.start()
            try:
                job = await service.enqueue(work, "s", "first")
                await asyncio.wait_for(attempted.wait(), 2)
                with pytest.raises(QueueFull):
                    await service.enqueue(work, "s", "second")
                resume_write.set()
                await settled(store)
                assert (await service.status(job.job_id)).status == expected
                assert len(store.reports) == int(expected == Status.SUCCEEDED)
                assert calls == 1 and writes == 2
                assert (await service.enqueue(work, "s", "second")).attempt_no == 2
            finally:
                resume_write.set()
                await service.close()

    asyncio.run(scenario())


def test_cancel_reserves_capacity_until_cleanup_even_if_client_leaves(work: Work) -> None:
    async def scenario() -> None:
        store = MemoryJobs()
        started, cleaning, released = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def runner(value: Work) -> AnalysisReport:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await released.wait()
            return LengthAnalyzer().analyze(value.submission, value.context)

        service = Dispatcher(store, runner, concurrency_limit=1, queue_limit=0, timeout=0.1)
        await service.start()
        try:
            job = await service.enqueue(work, "s", "one")
            await asyncio.wait_for(started.wait(), 2)
            request = asyncio.create_task(service.cancel(job.job_id))
            await asyncio.wait_for(cleaning.wait(), 2)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            # Keep cleanup open across the deadline and a second cancellation request.
            second = asyncio.create_task(service.cancel(job.job_id))
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(second), 0.15)
            assert (await service.status(job.job_id)).status == Status.RUNNING
            with pytest.raises(QueueFull):
                await service.enqueue(work, "s", "two")
            released.set()
            assert (await asyncio.wait_for(second, 2)).status == Status.CANCELLED
            assert not store.reports
            assert (await service.enqueue(work, "s", "two")).attempt_no == 2
        finally:
            released.set()
            await service.close()

    asyncio.run(scenario())


def test_timeout_stays_terminal_when_cancel_arrives_during_cleanup(work: Work) -> None:
    async def scenario() -> None:
        store = MemoryJobs()
        cleaning, release = asyncio.Event(), asyncio.Event()

        async def runner(value: Work) -> AnalysisReport:
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await release.wait()
            return LengthAnalyzer().analyze(value.submission, value.context)

        dispatcher = Dispatcher(store, runner, concurrency_limit=1, queue_limit=0, timeout=0.05)
        await dispatcher.start()
        try:
            job = await dispatcher.enqueue(work, "s", "timeout-first")
            await asyncio.wait_for(cleaning.wait(), 2)
            request = asyncio.create_task(dispatcher.cancel(job.job_id))
            await asyncio.sleep(0)
            assert not request.done()
            with pytest.raises(QueueFull):
                await dispatcher.enqueue(work, "s", "next")
            release.set()
            terminal = await asyncio.wait_for(request, 2)
            assert (terminal.status, terminal.error_code) == (Status.TIMED_OUT, "timeout")
            assert not store.reports
        finally:
            release.set()
            await dispatcher.close()

    asyncio.run(scenario())
