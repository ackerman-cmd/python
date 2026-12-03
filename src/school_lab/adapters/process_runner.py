import asyncio
import json
import sys
from dataclasses import asdict

from pydantic import TypeAdapter

from school_lab.adapters.worker import INVALID_SOURCE_EXIT
from school_lab.application.jobs import Work
from school_lab.domain.errors import InvalidSource
from school_lab.domain.models import AnalysisReport

_report = TypeAdapter(AnalysisReport)


async def run_process(work: Work) -> AnalysisReport:
    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "school_lab.adapters.worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    )
    try:
        process = await asyncio.shield(spawn)
        assert process.stdin is not None and process.stdout is not None
        message = json.dumps(asdict(work), ensure_ascii=False).encode() + b"\n"
        process.stdin.write(message)
        await process.stdin.drain()
        output = await process.stdout.read()
        code = await process.wait()
        if code == INVALID_SOURCE_EXIT:
            raise InvalidSource()
        if code != 0:
            raise RuntimeError("Analysis worker exited with an error")
        return _report.validate_json(output)
    finally:
        process = await spawn
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.communicate()
