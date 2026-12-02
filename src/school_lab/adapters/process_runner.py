"""A supervised subprocess per sync analysis. Only JSON crosses the pipe."""

import asyncio
import json
import sys
from dataclasses import asdict

from pydantic import TypeAdapter

from school_lab.application.jobs import Work
from school_lab.domain.models import AnalysisReport

_report = TypeAdapter(AnalysisReport)


async def run_process(work: Work) -> AnalysisReport:
    """Kill and reap the child on timeout, cancellation or a broken exchange."""
    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "school_lab.adapters.worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
    )
    try:
        process = await asyncio.shield(spawn)
        assert process.stdin is not None and process.stdout is not None
        message = json.dumps(asdict(work), ensure_ascii=False).encode() + b"\n"
        process.stdin.write(message)
        await process.stdin.drain()
        output = await process.stdout.read()
        if await process.wait() != 0:
            raise RuntimeError("Analysis worker exited with an error")
        return _report.validate_json(output)
    finally:
        process = await spawn
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        # Drain remaining output, including when cancellation interrupted a read.
        await process.communicate()
