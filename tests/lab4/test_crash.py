import asyncio
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from school_lab.adapters.database import PostgresJobs
from school_lab.application.submissions import Principal
from school_lab.backend_bootstrap import Settings
from school_lab.bootstrap import load_assignments
from school_lab.interfaces.api import build_api


@pytest.mark.parametrize("point", ["before_commit", "after_commit"])
def test_restart_at_commit_boundary(
    point: str, database_url: str, data_dir: Path, payload: dict, tmp_path: Path, record_property
) -> None:
    receipt = tmp_path / "receipt.json"
    child = subprocess.run(
        [sys.executable, Path(__file__).with_name("crash_worker.py"), point, receipt],
        env=dict(os.environ, LAB3_DATABASE_URL=database_url),
        timeout=25,
        capture_output=True,
    )
    assert child.returncode == 73, child.stderr.decode(errors="replace")
    job_id, first_report = json.loads(receipt.read_text(encoding="utf-8"))
    path = f"/submissions/{payload['submission_id']}"
    token = secrets.token_urlsafe()
    settings = Settings(
        database_url,
        {token: Principal("student", payload["student_id"])},
        load_assignments(data_dir / "assignments.json"),
    )

    async def restart() -> None:
        store = PostgresJobs.connect(database_url)
        api = build_api(settings)
        try:
            before = await store.reports(payload["submission_id"])
            assert len(before) == int(point == "after_commit")
            started = time.perf_counter()
            async with (
                api.router.lifespan_context(api),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=api),
                    base_url="http://test",
                    headers={"Authorization": f"Bearer {token}"},
                ) as client,
            ):
                replay = await client.post(
                    path + "/analysis", json={"idempotency_key": "crash-demo"}
                )
                assert replay.status_code == 202 and replay.json()["job_id"] == job_id
                async with asyncio.timeout(15):
                    while (await client.get("/jobs/" + job_id)).json()["status"] != "succeeded":
                        await asyncio.sleep(0.02)
                elapsed = (time.perf_counter() - started) * 1000
                reports = (await client.get(path + "/reports")).json()
                (report,) = reports
                attempts = await store.history(UUID(job_id))
                statuses = [a["status"] for a in attempts]
                if point == "after_commit":
                    assert statuses == ["succeeded"] and report["report_id"] == first_report
                    assert reports == before
                else:
                    assert statuses == ["interrupted", "succeeded"]
                summary = await store.summary()
                assert summary["retry_count"] == len(attempts) - 1
                record_property("restart_to_result_ms", round(elapsed, 2))
                record_property("mean_execution_ms", round(float(summary["mean_duration_ms"]), 2))
                record_property("executions", len(attempts))
                record_property("reports", len(reports))
        finally:
            await store.engine.dispose()

    asyncio.run(restart())
