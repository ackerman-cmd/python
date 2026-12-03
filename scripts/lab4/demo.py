import argparse
import json
import time
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

import httpx

from school_lab.examples.demo import example_payload


def wait_for_report(client: httpx.Client, job_id: str) -> dict:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        response = client.get(f"/jobs/{job_id}")
        response.raise_for_status()
        job = response.json()
        if job["status"] == "succeeded":
            return job
        if job["status"] in {"failed", "timed_out", "cancelled"}:
            raise RuntimeError(f"Analysis ended as {job['status']}: {job['error_code']}")
        time.sleep(0.05)
    raise TimeoutError("Analysis did not complete within 60 seconds")


def demonstrate(url: str, auth_path: Path) -> dict:
    principals = json.loads(auth_path.read_text(encoding="utf-8"))
    subjects = {user["subject"]: token for token, user in principals.items()}
    root = Path(__file__).resolve().parents[2]
    payload = example_payload(root / "data")
    submission_id = f"lab4-demo-{uuid4().hex}"
    payload["submission_id"] = submission_id
    payload["ai_declaration"] = {
        "used": True,
        "tool": "Учебный AI-инструмент",
        "purpose": "Проверка объяснения алгоритма на синтетическом примере",
        "verified_by_student": True,
    }
    with ExitStack() as stack:
        clients = {
            subject: stack.enter_context(
                httpx.Client(
                    base_url=url,
                    headers={"Authorization": f"Bearer {token}"},
                    trust_env=False,
                    timeout=10,
                )
            )
            for subject, token in subjects.items()
        }
        student = clients["student-001"]
        ready = student.get("/health/ready")
        ready.raise_for_status()
        accepted = student.post("/submissions", json=payload)
        accepted.raise_for_status()
        request = {"idempotency_key": uuid4().hex, "analyzer_id": "length"}
        path = f"/submissions/{submission_id}"
        response = student.post(path + "/analysis", json=request)
        response.raise_for_status()
        job_id = response.json()["job_id"]
        repeated = student.post(path + "/analysis", json=request)
        repeated.raise_for_status()
        if repeated.json()["job_id"] != job_id:
            raise AssertionError("Repeated request created another job")
        job = wait_for_report(student, job_id)
        reports = student.get(path + "/reports")
        reports.raise_for_status()
        (report,) = reports.json()
        report_id = report["report_id"]
        decisions_path = f"/reports/{report_id}/decisions"
        teacher = clients["teacher-001"]
        teacher_reports = teacher.get(path + "/reports")
        teacher_reports.raise_for_status()
        if teacher_reports.json() != [report]:
            raise AssertionError("Teacher did not receive the report with evidence")
        decisions = [
            (
                "teacher-001",
                "needs_clarification",
                "Поясните использование инструмента из декларации.",
            ),
            ("teacher-002", "no_issue", "Объяснение и основания отчёта проверены преподавателем."),
        ]
        for subject, outcome, rationale in decisions:
            response = clients[subject].post(
                decisions_path, json={"outcome": outcome, "rationale": rationale}
            )
            response.raise_for_status()
        history = teacher.get(decisions_path)
        history.raise_for_status()
        if len(history.json()) != 2:
            raise AssertionError("Teacher decision history was overwritten")
        feedback = student.get(f"/reports/{report_id}/feedback")
        feedback.raise_for_status()
        if len(feedback.json()) != 2 or any("teacher_id" in item for item in feedback.json()):
            raise AssertionError("Student feedback projection is invalid")
        authorization_checks = []
        for subject in ("student-002", "teacher-other"):
            client = clients[subject]
            read = client.get(path + "/reports")
            create = client.post(decisions_path, json={"outcome": "no_issue", "rationale": ""})
            if read.status_code != 404 or create.status_code != 404:
                raise AssertionError("Foreign principal accessed the report or made a decision")
            authorization_checks.append({"subject": subject, "read": 404, "decision": 404})
        own_decision = student.post(decisions_path, json={"outcome": "no_issue", "rationale": ""})
        if own_decision.status_code != 404:
            raise AssertionError("Student was allowed to make a teacher decision")
        return {
            "submission_id": submission_id,
            "ai_declaration": payload["ai_declaration"],
            "job_id": job_id,
            "job_status": job["status"],
            "http_retry_same_job": True,
            "report_id": report_id,
            "teacher_decisions": history.json(),
            "student_feedback": feedback.json(),
            "authorization_checks": authorization_checks,
        }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--auth", type=Path, default=Path("artifacts/lab4/auth.json"))
    parser.add_argument("--output", type=Path, default=Path("artifacts/lab4/demo.json"))
    args = parser.parse_args()
    result = demonstrate(args.url, args.auth)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Completed student/teacher scenario. Evidence saved at {args.output}.")


if __name__ == "__main__":
    main()
