import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx


def test_release_demo_over_real_http(database_url: str, tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    subprocess.run(
        [sys.executable, "scripts/lab4/init_env.py", "--directory", str(tmp_path)],
        cwd=root,
        check=True,
        capture_output=True,
        timeout=10,
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    env = dict(
        os.environ,
        LAB3_AUTH_FILE=str(tmp_path / "auth.json"),
        LAB3_DATABASE_URL=database_url,
    )
    with (tmp_path / "api.log").open("wb") as logs:
        process = subprocess.Popen(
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
            env=env,
            cwd=root,
            stdout=logs,
            stderr=logs,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            with httpx.Client(base_url=url, trust_env=False, timeout=2) as client:
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    assert process.poll() is None, (tmp_path / "api.log").read_text(
                        errors="replace"
                    )
                    try:
                        if client.get("/health/ready").is_success:
                            break
                    except httpx.ConnectError:
                        pass
                    time.sleep(0.05)
                else:
                    raise TimeoutError("Release HTTP server was not ready")
            output = tmp_path / "demo.json"
            subprocess.run(
                [
                    sys.executable,
                    "scripts/lab4/demo.py",
                    "--url",
                    url,
                    "--auth",
                    str(tmp_path / "auth.json"),
                    "--output",
                    str(output),
                ],
                check=True,
                capture_output=True,
                cwd=root,
                timeout=60,
            )
            evidence = json.loads(output.read_text(encoding="utf-8"))
            assert evidence["job_status"] == "succeeded"
            assert evidence["ai_declaration"]["used"] is True
            assert len(evidence["teacher_decisions"]) == 2
            assert len(evidence["student_feedback"]) == 2
            assert evidence["http_retry_same_job"] is True
        finally:
            process.kill()
            process.wait(timeout=10)
