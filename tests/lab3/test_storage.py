import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from school_lab.adapters.database import Attempt, PostgresJobs
from school_lab.adapters.dto import parse_submission
from school_lab.analyzers.basic import LengthAnalyzer
from school_lab.application.jobs import KeyConflict, QueueFull, Status, Work
from school_lab.domain.models import AnalysisContext


def test_concurrent_admission_atomic_rollback_and_restart(
    database_url: str, payload: dict[str, object], context: AnalysisContext
) -> None:
    async def scenario() -> None:
        store = PostgresJobs.connect(database_url)
        work = Work(parse_submission(payload), context, "length", "1.0")
        original = work.submission
        try:
            saved = await asyncio.gather(*(store.accept(original) for _ in range(4)))
            assert sum(created for _, created in saved) == 1
            assert all(value == original for value, _ in saved)
            async with store.leadership():
                with pytest.raises(RuntimeError, match="already active"):
                    async with store.leadership():
                        pytest.fail("second dispatcher entered")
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
            with pytest.raises(IntegrityError):
                await store.finish(second.job_id, Status.SUCCEEDED, report=report)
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
        finally:
            await store.engine.dispose()

    asyncio.run(scenario())
