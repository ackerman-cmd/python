import asyncio
import os
import secrets
import shutil
import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from school_lab.bootstrap import Application, build_application
from school_lab.domain.models import AnalysisContext, Assignment
from school_lab.examples.demo import example_payload

ROOT = Path(__file__).resolve().parents[1]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="session")
def postgres_admin(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    if url := os.getenv("LAB3_TEST_ADMIN_URL"):
        yield url
        return
    if not (initdb := shutil.which("initdb")) or not (ctl := shutil.which("pg_ctl")):
        pytest.fail("Install PostgreSQL binaries or set LAB3_TEST_ADMIN_URL (see README)")
    root = tmp_path_factory.mktemp("lab3-postgres")
    password = secrets.token_hex(24)
    pwfile = root / "initial-password"
    pwfile.write_text(password, encoding="ascii")
    pwfile.chmod(0o600)
    data = root / "pgdata"
    try:
        subprocess.run(
            [
                initdb,
                "-D",
                data,
                "-U",
                "lab3test",
                "--auth=scram-sha-256",
                "--pwfile",
                pwfile,
                "--locale=C",
                "--encoding=UTF8",
            ],
            check=True,
            capture_output=True,
            timeout=90,
        )
    finally:
        pwfile.unlink(missing_ok=True)
    port = free_port()
    with (data / "postgresql.conf").open("a", encoding="ascii") as config:
        config.write("\nunix_socket_directories = ''\n")
    options = f"-h 127.0.0.1 -p {port}"
    with (root / "controller.log").open("wb") as log:
        subprocess.run(
            [ctl, "-D", data, "-l", root / "postgres.log", "-o", options, "-w", "start"],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=90,
        )
    try:
        yield f"postgresql+asyncpg://lab3test:{password}@127.0.0.1:{port}/postgres"
    finally:
        subprocess.run(
            [ctl, "-D", data, "-m", "fast", "-w", "stop"],
            check=True,
            capture_output=True,
            timeout=60,
        )


@pytest.fixture
def database_url(postgres_admin: str) -> Iterator[str]:
    name = "lab3_test_" + uuid4().hex
    url = make_url(postgres_admin).set(database=name).render_as_string(hide_password=False)

    async def ddl(statement: str) -> None:
        engine = create_async_engine(postgres_admin, isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as conn:
                await conn.execute(text(statement))
        finally:
            await engine.dispose()

    asyncio.run(ddl(f"CREATE DATABASE {name}"))
    try:
        env = dict(os.environ, LAB3_DATABASE_URL=url)
        for args in (["upgrade", "head"], ["check"]):
            subprocess.run(
                [sys.executable, "-m", "alembic", *args],
                cwd=ROOT,
                env=env,
                check=True,
                capture_output=True,
                timeout=30,
            )
        yield url
    finally:
        asyncio.run(ddl(f"DROP DATABASE {name} WITH (FORCE)"))


@pytest.fixture
def data_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "data"


@pytest.fixture
def payload(data_dir: Path) -> dict[str, object]:
    return example_payload(data_dir)


@pytest.fixture
def app() -> Application:
    return build_application()


@pytest.fixture
def context() -> AnalysisContext:
    return AnalysisContext(Assignment("assignment-01", "from typing import Iterable\n", ("solve",)))
