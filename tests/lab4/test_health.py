import asyncio
import secrets
from pathlib import Path

import httpx
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from school_lab.application.submissions import Principal
from school_lab.backend_bootstrap import Settings
from school_lab.bootstrap import load_assignments
from school_lab.interfaces.api import build_api


def test_readiness_tracks_database_availability(
    postgres_admin: str, database_url: str, data_dir: Path, payload: dict
) -> None:
    token = secrets.token_urlsafe()
    api = build_api(
        Settings(
            database_url,
            {token: Principal("student", payload["student_id"])},
            load_assignments(data_dir / "assignments.json"),
        )
    )

    async def scenario() -> None:
        admin = create_async_engine(postgres_admin, isolation_level="AUTOCOMMIT")
        name = make_url(database_url).database
        assert name and name.startswith("lab3_test_") and name.isidentifier()

        async def connections(allowed: bool) -> None:
            async with admin.connect() as connection:
                flag = "true" if allowed else "false"
                await connection.execute(text(f'ALTER DATABASE "{name}" ALLOW_CONNECTIONS {flag}'))
                if not allowed:
                    await connection.execute(
                        text(
                            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            "WHERE datname=:name"
                        ),
                        {"name": name},
                    )

        async def wait_ready(client: httpx.AsyncClient, expected: int) -> None:
            async with asyncio.timeout(12):
                while (await client.get("/health/ready")).status_code != expected:
                    await asyncio.sleep(0.05)

        try:
            await connections(False)
            async with (
                api.router.lifespan_context(api),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=api),
                    base_url="http://test",
                    headers={"Authorization": f"Bearer {token}"},
                ) as client,
            ):
                assert (await client.get("/health/live")).status_code == 200
                assert (await client.get("/health/ready")).status_code == 503
                assert (await client.post("/submissions", json=payload)).status_code == 503
                await connections(True)
                await wait_ready(client, 200)
                assert (await client.post("/submissions", json=payload)).status_code == 201
                await connections(False)
                await wait_ready(client, 503)
                assert (await client.get("/health/live")).status_code == 200
                assert (await client.post("/submissions", json=payload)).status_code == 503
                await connections(True)
                await wait_ready(client, 200)
                assert (await client.post("/submissions", json=payload)).status_code == 200
        finally:
            await connections(True)
            await admin.dispose()

    asyncio.run(scenario())
