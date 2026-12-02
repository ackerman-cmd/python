"""Exercise the public API over TCP, kill its process and read the same database."""

import json
import os
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import httpx


@contextmanager
def server(directory: Path, env: dict[str, str]) -> Iterator[httpx.Client]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with (directory / "uvicorn.log").open("ab") as logs:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "school_lab.interfaces.api:create_app",
                "--factory",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--no-access-log",
            ],
            cwd=Path(__file__).resolve().parents[2],
            env=env,
            stdout=logs,
            stderr=logs,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            with httpx.Client(
                base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False
            ) as client:
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    assert proc.poll() is None, (directory / "uvicorn.log").read_text(
                        errors="replace"
                    )
                    try:
                        if client.get("/openapi.json").is_success:
                            break
                    except httpx.ConnectError:
                        pass
                    time.sleep(0.04)
                else:
                    raise AssertionError("HTTP server failed to become ready")
                yield client
        finally:
            # A hard process stop deliberately bypasses the lifespan shutdown hook.
            proc.kill()
            proc.wait(timeout=10)


def test_api_permissions_cancellation_and_real_process_restart(
    database_url: str, payload: dict[str, object], tmp_path: Path
) -> None:
    tokens = [secrets.token_urlsafe(24) for _ in range(4)]
    users = [
        {"role": "student", "subject": payload["student_id"]},
        {"role": "student", "subject": "other-student"},
        {"role": "teacher", "subject": "teacher", "assignments": [payload["assignment_id"]]},
        {"role": "teacher", "subject": "other-teacher", "assignments": ["other-assignment"]},
    ]
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps(dict(zip(tokens, users, strict=True))), encoding="utf-8")
    own, stranger, teacher, other_teacher = [{"Authorization": f"Bearer {t}"} for t in tokens]
    env = dict(
        os.environ,
        LAB3_DATABASE_URL=database_url,
        LAB3_AUTH_FILE=str(auth),
        LAB3_CONCURRENCY="1",
        LAB3_QUEUE="1",
        LAB3_DELAY_SECONDS="3600",
        LAB3_TIMEOUT="7200",
    )
    base = f"/submissions/{payload['submission_id']}"
    analyze = base + "/analysis"
    reports = base + "/reports"

    def enqueue(client: httpx.Client, key: str, **fields: str) -> dict:
        response = client.post(analyze, headers=own, json={"idempotency_key": key, **fields})
        assert response.status_code == 202, response.text
        return response.json()

    def poll(client: httpx.Client, job: dict, expected: str) -> dict:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            response = client.get("/jobs/" + job["job_id"], headers=own)
            response.raise_for_status()
            actual = response.json()
            if actual["status"] == expected:
                return actual
            assert actual["status"] in ("pending", "running"), actual
            time.sleep(0.025)
        raise AssertionError(f"Job did not reach {expected}")

    with server(tmp_path, env) as client:
        assert client.post("/submissions", json=payload).status_code == 401
        assert client.post("/submissions", headers=stranger, json=payload).status_code == 404
        assert client.post("/submissions", headers=own, json=payload).status_code == 201
        assert client.post("/submissions", headers=own, json=payload).status_code == 200
        assert (
            client.post(
                "/submissions", headers=own, json={**payload, "text": "changed"}
            ).status_code
            == 409
        )
        assert (
            client.post(
                "/submissions", headers=stranger, json={**payload, "student_id": "other-student"}
            ).status_code
            == 404
        )
        assert client.post(analyze, headers=own, json={}).status_code == 422
        # Long controlled delay keeps the job running through all access checks.
        a = enqueue(client, "cancel")
        poll(client, a, "running")
        job_path = "/jobs/" + a["job_id"]
        for foreign in (stranger, other_teacher):
            for denied, missing in [
                (
                    client.get(reports, headers=foreign),
                    client.get("/submissions/missing/reports", headers=foreign),
                ),
                (
                    client.get(job_path, headers=foreign),
                    client.get(f"/jobs/{uuid4()}", headers=foreign),
                ),
                (
                    client.post(job_path + "/cancel", headers=foreign),
                    client.post(f"/jobs/{uuid4()}/cancel", headers=foreign),
                ),
                (
                    client.post(analyze, headers=foreign, json={"idempotency_key": "foreign"}),
                    client.post(
                        "/submissions/missing/analysis",
                        headers=foreign,
                        json={"idempotency_key": "foreign"},
                    ),
                ),
            ]:
                assert denied.status_code == missing.status_code == 404
                assert denied.json() == missing.json()
        assert client.post(job_path + "/cancel", headers=teacher).json()["status"] == "cancelled"
        assert client.get(reports, headers=own).json() == []
    with server(tmp_path, dict(env, LAB3_DELAY_SECONDS="0")) as client:
        good = enqueue(client, "success")
        assert enqueue(client, "success")["job_id"] == good["job_id"]
        conflict = client.post(
            analyze, headers=own, json={"idempotency_key": "success", "analyzer_id": "template"}
        )
        assert conflict.status_code == 409
        poll(client, good, "succeeded")
        previous = client.get(reports, headers=teacher).json()
        assert len(previous) == 1 and previous[0]["submission_hash"] == good["submission_hash"]
        for foreign in (stranger, other_teacher):
            assert client.get(reports, headers=foreign).status_code == 404
    with server(tmp_path, env) as client:
        running = enqueue(client, "crash")
        poll(client, running, "running")
        pending = enqueue(client, "pending")
        assert (
            client.post(analyze, headers=own, json={"idempotency_key": "overflow"}).status_code
            == 429
        )
        assert enqueue(client, "pending")["job_id"] == pending["job_id"]

    with server(tmp_path, dict(env, LAB3_DELAY_SECONDS="0", LAB3_CONFIG_VERSION="new")) as client:
        assert poll(client, running, "failed")["error_code"] == "interrupted"
        assert poll(client, a, "cancelled")["finished_at"]
        assert poll(client, good, "succeeded")["finished_at"]
        poll(client, pending, "succeeded")
        saved = client.get(reports, headers=own).json()
        assert len(saved) == 2 and saved[0] == previous[0]
        assert saved[1]["config_hash"] == pending["config_hash"]
        fresh = enqueue(client, "fresh")
        assert fresh["config_hash"] != pending["config_hash"]
        assert fresh["attempt_no"] == 1
        assert client.get(reports, headers=other_teacher).status_code == 404


def test_defence_commands_reopen_identical_report(database_url: str, tmp_path: Path) -> None:
    scripts = Path(__file__).resolve().parents[2] / "scripts" / "lab3"
    subprocess.run([sys.executable, scripts / "init_auth.py"], cwd=tmp_path, check=True)
    env = dict(
        os.environ,
        LAB3_DATABASE_URL=database_url,
        LAB3_DELAY_SECONDS="1",
        LAB3_AUTH_FILE=str(tmp_path / "artifacts/lab3/auth.json"),
    )
    for phase in ("before", "after"):
        with server(tmp_path, env) as client:
            subprocess.run(
                [sys.executable, scripts / "demo.py", phase, "--url", str(client.base_url)],
                cwd=tmp_path,
                env=env,
                check=True,
                timeout=40,
            )
