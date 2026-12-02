import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError

from school_lab.adapters.database import Attempt, PostgresJobs
from school_lab.adapters.dto import parse_submission
from school_lab.analyzers.basic import LengthAnalyzer
from school_lab.application.jobs import (
    DispatcherUnavailable,
    KeyConflict,
    QueueFull,
    ReportRejected,
    Status,
    Work,
)
from school_lab.application.submissions import Principal
from school_lab.backend_bootstrap import Settings, build_backend
from school_lab.domain.models import AnalysisContext, AnalysisReport, Submission


def test_concurrent_admission_atomic_rollback_and_restart(
    database_url: str, payload: dict[str, object], context: AnalysisContext
) -> None:
    async def scenario() -> None:
        store = PostgresJobs.connect(database_url)
        work = Work(parse_submission(payload), context, "length", "1.0")
        original = work.submission
        try:
            async with store.leadership():
                await check_transactions(store, work, original)
        finally:
            await store.engine.dispose()

    async def check_transactions(store: PostgresJobs, work: Work, original: Submission) -> None:
        saved = await asyncio.gather(*(store.accept(original) for _ in range(4)))
        assert sum(created for _, created in saved) == 1
        assert all(value == original for value, _ in saved)
        other = PostgresJobs.connect(database_url)
        try:
            with pytest.raises(RuntimeError, match="already active"):
                async with other.leadership():
                    pytest.fail("second dispatcher entered")
        finally:
            await other.engine.dispose()
        gate = asyncio.Event()

        async def simultaneous(key: str):
            await gate.wait()
            return await store.admit(work, "s", key, 2)

        tasks = [asyncio.create_task(simultaneous("same")) for _ in range(12)]
        gate.set()
        jobs = await asyncio.gather(*tasks)
        job = jobs[0]
        assert all(j == job for j in jobs)
        changed = replace(work, context=replace(context, config_version="changed"))
        with pytest.raises(KeyConflict):
            await store.admit(changed, "s", "same", 2)
        second = await store.admit(work, "s", "next", 2)
        with pytest.raises(QueueFull):
            await store.admit(work, "s", "full", 2)
        assert await store.submission(original.submission_id) == original
        assert (await store.claim())[0].job_id == job.job_id
        report = LengthAnalyzer().analyze(original, context)
        await store.finish(job.job_id, Status.SUCCEEDED, report=report)
        assert (await store.claim())[0].job_id == second.job_id
        # A duplicate report_id fails during the commit, after the job update.
        with pytest.raises(ReportRejected) as rejected:
            await store.finish(second.job_id, Status.SUCCEEDED, report=report)
        assert isinstance(rejected.value.__cause__, IntegrityError)
        assert (await store.get(second.job_id)).status == Status.RUNNING
        assert len(await store.reports(original.submission_id)) == 1
        pending = await store.admit(work, "s", "queued-before-crash", 2)
        await store.recover()
        failed = await store.get(second.job_id)
        assert failed.status == Status.FAILED and failed.error_code == "interrupted"
        assert (await store.admit(work, "s", "next", 2)) == failed
        retry = await store.admit(work, "s", "retry", 2)
        assert retry.attempt_no == 4 and retry.job_id != failed.job_id
        recovered, snapshot = await store.claim()
        assert recovered.job_id == pending.job_id and snapshot == work
        async with store.sessions() as session:
            assert len(list(await session.scalars(select(Attempt)))) == 4

    asyncio.run(scenario())


def test_connection_loss_stops_workers_and_fences_old_dispatcher(
    database_url: str, payload: dict[str, object], context: AnalysisContext
) -> None:
    async def scenario() -> None:
        started, stopped = asyncio.Event(), asyncio.Event()
        original = parse_submission(payload)
        user = Principal("student", original.student_id)
        settings = Settings(
            database_url,
            {},
            {original.assignment_id: context.assignment},
            concurrency_limit=1,
            queue_limit=1,
        )

        async def hold(work: Work) -> AnalysisReport:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
            raise AssertionError("unreachable")

        old = build_backend(settings, hold)
        replacement = build_backend(settings)
        connections = []

        @event.listens_for(old.store.engine.sync_engine, "connect")
        def opened(dbapi_connection, _record):
            connections.append(dbapi_connection.driver_connection)

        async with old.lifespan(None):
            await old.submissions.accept(original, user)
            first = await old.submissions.enqueue(original.submission_id, "length", "one", user)
            await asyncio.wait_for(started.wait(), 3)
            second = await old.submissions.enqueue(original.submission_id, "length", "two", user)
            # Disconnect just the real PostgreSQL session that acquired the advisory lock.
            await connections[0].close()
            await asyncio.wait_for(stopped.wait(), 3)
            async with replacement.lifespan(None):
                for op in (
                    old.store.claim(),
                    old.store.finish(second.job_id, Status.CANCELLED),
                    old.submissions.enqueue(original.submission_id, "length", "three", user),
                ):
                    with pytest.raises(DispatcherUnavailable):
                        await op
                assert (await replacement.store.get(first.job_id)).error_code == "interrupted"
                async with asyncio.timeout(15):
                    while (await replacement.store.get(second.job_id)).finished_at is None:
                        await asyncio.sleep(0.01)
                assert (await replacement.store.get(second.job_id)).status == Status.SUCCEEDED
                assert len(await replacement.submissions.reports(original.submission_id, user)) == 1

    asyncio.run(scenario())
