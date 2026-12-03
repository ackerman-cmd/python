import asyncio
import json
import os
import sys
from pathlib import Path

from school_lab.adapters.dto import parse_submission
from school_lab.application.jobs import Status
from school_lab.application.submissions import Principal
from school_lab.backend_bootstrap import Settings, build_backend
from school_lab.bootstrap import load_assignments
from school_lab.examples.demo import example_payload


async def run(point: str, receipt: Path) -> None:
    data = Path(__file__).resolve().parents[2] / "data"
    submission = parse_submission(example_payload(data))
    backend = build_backend(
        Settings(os.environ["LAB3_DATABASE_URL"], {}, load_assignments(data / "assignments.json"))
    )
    finish = backend.store.finish

    async def crash(job_id, status, code=None, report=None):
        if status != Status.SUCCEEDED or report is None:
            raise RuntimeError("Expected a computed report")
        if point == "after_commit":
            await finish(job_id, status, code, report)
        receipt.write_text(json.dumps([str(job_id), report.report_id]), encoding="utf-8")
        os._exit(73)

    backend.store.finish = crash
    user = Principal("student", submission.student_id)
    async with backend.lifespan(None):
        await backend.submissions.accept(submission, user)
        await backend.submissions.enqueue(submission.submission_id, "length", "crash-demo", user)
        await asyncio.wait_for(asyncio.Event().wait(), 15)


if __name__ == "__main__":
    asyncio.run(run(sys.argv[1], Path(sys.argv[2])))
