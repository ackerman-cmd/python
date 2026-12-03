import asyncio
import secrets
from pathlib import Path

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from school_lab.application.submissions import Principal
from school_lab.backend_bootstrap import Settings
from school_lab.bootstrap import load_assignments
from school_lab.interfaces.api import build_api


def test_disconnected_write_and_permanent_input_errors(
    database_url: str, payload: dict, data_dir: Path, caplog
) -> None:
    token = secrets.token_urlsafe()
    settings = Settings(
        database_url,
        {token: Principal("student", payload["student_id"])},
        load_assignments(data_dir / "assignments.json"),
    )
    api = build_api(settings)
    bad = {**payload, "code": "def invalid_source_exam_marker(:"}
    path = "/submissions/" + payload["submission_id"]

    async def scenario() -> None:
        observer = create_async_engine(database_url)
        try:
            async with (
                api.router.lifespan_context(api),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=api),
                    base_url="http://test",
                    headers={"Authorization": f"Bearer {token}"},
                ) as client,
            ):
                assert (
                    await client.post("/submissions", json={**bad, "code": 7})
                ).status_code == 422
                async with observer.begin() as lock:
                    await lock.execute(text("LOCK TABLE submissions IN ACCESS EXCLUSIVE MODE"))
                    write = asyncio.create_task(client.post("/submissions", json=bad))
                    async with asyncio.timeout(8):
                        while not await lock.scalar(
                            text("""
                            SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                            WHERE datname = current_database() AND wait_event_type = 'Lock'
                              AND query LIKE 'INSERT INTO submissions%'
                        """)
                        ):
                            await lock.execute(text("SELECT pg_stat_clear_snapshot()"))
                            await asyncio.sleep(0.02)
                    response = await write
                    assert response.status_code == 503
                    assert response.json() == {"detail": "dispatcher_unavailable"}
                assert (await client.post("/submissions", json=bad)).status_code == 201
                response = await client.post(
                    path + "/analysis", json={"idempotency_key": "invalid"}
                )
                assert response.status_code == 202
                job_path = "/jobs/" + response.json()["job_id"]
                async with asyncio.timeout(10):
                    while not (result := (await client.get(job_path)).json())["finished_at"]:
                        await asyncio.sleep(0.02)
                assert (result["status"], result["execution_no"], result["error_code"]) == (
                    "failed",
                    1,
                    "invalid_code",
                )
                assert (await client.get(path + "/reports")).json() == []
                assert token not in caplog.text and bad["code"] not in caplog.text
        finally:
            await observer.dispose()

    asyncio.run(scenario())
