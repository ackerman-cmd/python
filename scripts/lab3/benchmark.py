"""Compare identical finite batches through the Stage A dispatcher."""

import argparse
import asyncio
import json
import platform
import statistics
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path

from school_lab.adapters.dto import parse_submission
from school_lab.adapters.memory_jobs import MemoryJobs
from school_lab.adapters.process_runner import run_process
from school_lab.application.jobs import Dispatcher, Status, Work
from school_lab.bootstrap import build_application, load_assignments
from school_lab.domain.hashing import stable_hash
from school_lab.domain.models import AnalysisReport
from school_lab.examples.demo import example_payload


def run_in_thread(work: Work) -> AnalysisReport:
    app = build_application()
    app.submission_service.accept(work.submission)
    return app.analysis_service.run(work.submission.submission_id, work.analyzer_id, work.context)


async def trial(
    batch: list[Work], slots: int, backend: str, delay: float
) -> dict[str, float | int]:
    store = MemoryJobs()

    async def execute(work: Work) -> AnalysisReport:
        await asyncio.sleep(delay)
        if backend == "process":
            return await run_process(work)
        return await asyncio.to_thread(run_in_thread, work)

    dispatcher = Dispatcher(store, execute, concurrency_limit=slots, queue_limit=len(batch))
    await dispatcher.start()
    started = time.perf_counter()
    try:
        for i, work in enumerate(batch):
            await dispatcher.enqueue(work, "benchmark", str(i))
        while any(job.finished_at is None for job in store.jobs.values()):
            await asyncio.sleep(0.005)
    finally:
        await dispatcher.close()
    elapsed = time.perf_counter() - started
    errors = sum(j.status != Status.SUCCEEDED for j in store.jobs.values())
    return {
        "wall_seconds": round(elapsed, 4),
        "jobs_per_second": round(len(batch) / elapsed, 4),
        "errors": errors,
    }


async def measure(repeats: int) -> dict[str, object]:
    data = Path(__file__).resolve().parents[2] / "data"
    base = parse_submission(example_payload(data))
    assignment = load_assignments(data / "assignments.json")[base.assignment_id]
    context = build_application().context(assignment)
    batch = [
        Work(
            replace(base, submission_id=f"bench-{i:02}", code=base.code * 32),
            context,
            "length",
            "1.0",
        )
        for i in range(20)
    ]
    modes = [("thread", 1), ("thread", 3), ("process", 1), ("process", 3)]
    samples: dict[str, list[dict[str, float | int]]] = {}
    for repeat in range(repeats):
        for backend, slots in modes[repeat:] + modes[:repeat]:
            samples.setdefault(f"{backend}_{slots}", []).append(
                await trial(batch, slots, backend, 0.1)
            )
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "jobs": len(batch),
        "load": "async I/O delay + LengthAnalyzer, fresh process per CPU job",
        "lines_of_code_per_job": len(batch[0].submission.code.splitlines()),
        "delay_seconds": 0.1,
        "repeats": repeats,
        "dataset_sha256": stable_hash([asdict(w.submission) for w in batch]),
        "modes": {
            name: {
                "samples": results,
                "median_wall_seconds": statistics.median(v["wall_seconds"] for v in results),
                "median_jobs_per_second": statistics.median(v["jobs_per_second"] for v in results),
                "total_errors": sum(v["errors"] for v in results),
            }
            for name, results in samples.items()
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("repeats must be positive")
    result = json.dumps(asyncio.run(measure(args.repeats)), indent=2)
    if args.output:
        args.output.write_text(result + "\n", encoding="utf-8")
    print(result)
