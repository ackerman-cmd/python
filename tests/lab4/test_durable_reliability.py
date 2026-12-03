import asyncio
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from school_lab.adapters.database import Execution, PostgresJobs, SavedReport
from school_lab.adapters.dto import parse_submission
from school_lab.analyzers.basic import LengthAnalyzer
from school_lab.application.jobs import ReportRejected, Status, Work
from school_lab.application.reporting import utc_now
from school_lab.domain.models import AnalysisContext


def test_canonical_write_replay_and_recovery_history(
    database_url: str, payload: dict[str, object], context: AnalysisContext
) -> None:
    async def scenario() -> None:
        store = PostgresJobs.connect(database_url)
        work = Work(parse_submission(payload), context, "length", "1.0")
        report = LengthAnalyzer().analyze(work.submission, context)
        try:
            async with store.leadership():
                await store.accept(work.submission)
                job = await store.admit(work, "s", "one", 3)
                await store.claim()
                await store.finish(job.job_id, Status.SUCCEEDED, report=report)
                first = await store.get(job.job_id)
                await store.finish(job.job_id, Status.SUCCEEDED, report=report)
                assert await store.get(job.job_id) == first
                with pytest.raises(ReportRejected, match="Conflicting"):
                    await store.finish(
                        job.job_id, Status.SUCCEEDED, report=replace(report, report_id=str(uuid4()))
                    )
                second = await store.admit(work, "s", "interrupted", 3)
                await store.claim()
                await store.recover(3)
                assert (await store.get(second.job_id)).status == Status.RETRY_WAIT
                assert (await store.history(second.job_id))[0]["status"] == "interrupted"
                retried, _ = await store.claim()
                assert retried.job_id == second.job_id and retried.execution_no == 2
                await store.retry(second.job_id, "transient_error", utc_now(), 3)
                assert (await store.claim())[0].execution_no == 3
                await store.recover(3)
                failed = await store.get(second.job_id)
                assert failed.status == Status.FAILED
                assert [r["status"] for r in await store.history(second.job_id)] == [
                    "interrupted",
                    "failed",
                    "interrupted",
                ]
                assert await store.ready()
                summary = await store.summary()
                assert summary["retry_count"] == 2
                assert summary["jobs_by_status"] == {"succeeded": 1, "failed": 1}
                async with store.sessions() as session:
                    assert len(list(await session.scalars(select(SavedReport)))) == 1
                    assert len(list(await session.scalars(select(Execution)))) == 4
        finally:
            await store.engine.dispose()

    asyncio.run(scenario())


def test_migration_preserves_lab3_reports_and_attempt_number(
    database_url: str, payload: dict[str, object], context: AnalysisContext
) -> None:
    work = Work(parse_submission(payload), context, "length", "1.0")
    report = LengthAnalyzer().analyze(work.submission, context)

    async def seed():
        store = PostgresJobs.connect(database_url)
        try:
            async with store.leadership():
                await store.accept(work.submission)
                job = await store.admit(work, "s", "retained", 2)
                await store.claim()
                await store.finish(job.job_id, Status.SUCCEEDED, report=report)
                return job.job_id
        finally:
            await store.engine.dispose()

    job_id = asyncio.run(seed())
    env = dict(os.environ, LAB3_DATABASE_URL=database_url)
    for args in (["downgrade", "0001_analysis"], ["upgrade", "head"], ["check"]):
        subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            env=env,
            cwd=Path(__file__).resolve().parents[2],
            check=True,
            capture_output=True,
            timeout=30,
        )

    async def verify() -> None:
        store = PostgresJobs.connect(database_url)
        try:
            async with store.leadership():
                migrated = await store.get(job_id)
                assert migrated.attempt_no == migrated.execution_no == 1
                assert migrated.status == Status.SUCCEEDED
                assert migrated.correlation_id == str(job_id)
                assert len(await store.reports(work.submission.submission_id)) == 1
                assert (await store.history(job_id))[0]["status"] == Status.SUCCEEDED
                assert (await store.admit(work, "s", "retained", 2)).job_id == job_id
        finally:
            await store.engine.dispose()

    asyncio.run(verify())
