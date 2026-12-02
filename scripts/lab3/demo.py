"""Run 'before', restart Uvicorn, then run 'after' against the same PostgreSQL."""

import argparse
import json
import os
import time
from pathlib import Path
from uuid import uuid4

import httpx

from school_lab.domain.hashing import stable_hash
from school_lab.examples.demo import example_payload


def wait_for(client: httpx.Client, job_id: str, expected: str) -> dict:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        response = client.get(f"/jobs/{job_id}")
        response.raise_for_status()
        job = response.json()
        if job["status"] == expected:
            return job
        if job["finished_at"]:
            raise RuntimeError(
                f"Expected {expected}, received {job['status']} ({job['error_code']})"
            )
        time.sleep(0.05)
    raise TimeoutError(f"Job {job_id} did not reach {expected}")


def before(client: httpx.Client, payload: dict[str, object]) -> dict[str, str]:
    submission_id = f"demo-{uuid4().hex}"
    path = f"/submissions/{submission_id}"
    accepted = client.post("/submissions", json=dict(payload, submission_id=submission_id))
    accepted.raise_for_status()

    def enqueue() -> str:
        response = client.post(path + "/analysis", json={"idempotency_key": uuid4().hex})
        response.raise_for_status()
        return str(response.json()["job_id"])

    cancelled_id = enqueue()
    wait_for(client, cancelled_id, "running")
    cancel = client.post(f"/jobs/{cancelled_id}/cancel")
    cancel.raise_for_status()
    if cancel.json()["status"] != "cancelled":
        raise RuntimeError("Set LAB3_DELAY_SECONDS=3 and restart Uvicorn before the demonstration")
    completed_id = enqueue()
    wait_for(client, completed_id, "succeeded")
    reports = client.get(path + "/reports")
    reports.raise_for_status()
    (report,) = reports.json()
    return {
        "submission_id": submission_id,
        "cancelled_job": cancelled_id,
        "completed_job": completed_id,
        "report_id": report["report_id"],
        "report_sha256": stable_hash(report),
    }


def after(client: httpx.Client, state: dict[str, str]) -> None:
    wait_for(client, state["completed_job"], "succeeded")
    wait_for(client, state["cancelled_job"], "cancelled")
    response = client.get(f"/submissions/{state['submission_id']}/reports")
    response.raise_for_status()
    matches = [r for r in response.json() if r["report_id"] == state["report_id"]]
    if len(matches) != 1 or stable_hash(matches[0]) != state["report_sha256"]:
        raise RuntimeError("Persisted report does not match the original")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("before", "after"))
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--state", type=Path, default=Path("artifacts/lab3/demo.json"))
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    payload = example_payload(root / "data")
    principals = json.loads(
        Path(os.getenv("LAB3_AUTH_FILE", "artifacts/lab3/auth.json")).read_text(encoding="utf-8")
    )
    token = next(
        token
        for token, user in principals.items()
        if user["role"] == "student" and user["subject"] == payload["student_id"]
    )
    with httpx.Client(
        base_url=args.url, headers={"Authorization": f"Bearer {token}"}, trust_env=False
    ) as client:
        if args.phase == "before":
            state = before(client, payload)
            args.state.parent.mkdir(parents=True, exist_ok=True)
            args.state.write_text(json.dumps(state, indent=2), encoding="utf-8")
            print(f"Cancelled job {state['cancelled_job']}. Saved report {state['report_id']}.")
        else:
            state = json.loads(args.state.read_text(encoding="utf-8"))
            after(client, state)
            print(f"Reopened report {state['report_id']}, SHA-256 {state['report_sha256']}.")
