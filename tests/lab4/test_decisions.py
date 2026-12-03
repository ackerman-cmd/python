import asyncio
import json
import time
from dataclasses import replace
from datetime import datetime
from typing import cast
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine

from school_lab.adapters.decision_records import PostgresDecisions, SavedDecision
from school_lab.analyzers.basic import LengthAnalyzer
from school_lab.application.jobs import Work
from school_lab.application.submissions import Principal
from school_lab.backend_bootstrap import Settings
from school_lab.domain.decisions import DecisionOutcome, TeacherDecision, validate_decision
from school_lab.domain.models import AnalysisContext, AnalysisReport
from school_lab.interfaces.api import build_api


@pytest.mark.parametrize("rationale", ["", " ", "\n\t", "x" * 4001, "\x00", "\ud800"])
def test_invalid_policy_violation_rationale_is_rejected(rationale: str) -> None:
    with pytest.raises(ValueError):
        validate_decision("policy_violation", rationale)


def test_decision_rejects_invalid_outcome_identifiers_and_naive_time() -> None:
    with pytest.raises(ValueError, match="outcome"):
        validate_decision(cast(DecisionOutcome, "automatic_sanction"), "why")
    value = TeacherDecision(
        uuid4(), "report", "teacher", "no_issue", "", datetime.fromisoformat("2026-01-01T00:00Z")
    )
    for fields in ({"report_id": " "}, {"teacher_id": ""}, {"created_at": datetime(2026, 1, 1)}):
        with pytest.raises(ValueError):
            replace(value, **fields)
    for field in ("report_id", "teacher_id"):
        for invalid in ("\x00", "\ud800"):
            with pytest.raises(ValueError):
                replace(value, **{field: invalid})


def test_teacher_decisions_are_authorized_append_only_and_visible_as_feedback(
    database_url: str, payload: dict[str, object], context: AnalysisContext
) -> None:
    users = {
        "student": Principal("student", str(payload["student_id"])),
        "other-student": Principal("student", "other-student"),
        "teacher": Principal("teacher", "teacher001", (str(payload["assignment_id"]),)),
        "teacher-two": Principal("teacher", "teacher002", (str(payload["assignment_id"]),)),
        "other-teacher": Principal("teacher", "outsider", ("other-assignment",)),
    }

    async def analyze(work: Work) -> AnalysisReport:
        return LengthAnalyzer().analyze(work.submission, work.context)

    settings = Settings(database_url, users, {context.assignment.assignment_id: context.assignment})
    app = build_api(settings, analyze)

    def headers(token: str) -> dict[str, str]:
        return {"Authorization": "Bearer " + token}

    async def scenario() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            assert (
                await client.post("/submissions", headers=headers("student"), json=payload)
            ).status_code == 201
            response = await client.post(
                f"/submissions/{payload['submission_id']}/analysis",
                headers=headers("student"),
                json={"idempotency_key": "decisions"},
            )
            assert response.status_code == 202
            job_id = response.json()["job_id"]
            deadline = time.monotonic() + 5
            while (await client.get("/jobs/" + job_id, headers=headers("student"))).json()[
                "status"
            ] != "succeeded":
                assert time.monotonic() < deadline
                await asyncio.sleep(0.01)
            report = (
                await client.get(
                    f"/submissions/{payload['submission_id']}/reports", headers=headers("student")
                )
            ).json()[0]
            path = f"/reports/{report['report_id']}"
            assert (await client.get(path + "/decisions")).status_code == 401
            assert (await client.get(path + "/decisions", headers=headers("teacher"))).json() == []
            assert (await client.get(path + "/feedback", headers=headers("student"))).json() == []
            assert (
                await client.post(
                    path + "/decisions",
                    headers=headers("teacher"),
                    json={"outcome": "policy_violation", "rationale": "   "},
                )
            ).status_code == 422
            for rationale in ("sensitive-null\x00", "sensitive-surrogate\ud800", "x" * 4001):
                response = await client.post(
                    path + "/decisions",
                    headers={**headers("teacher"), "Content-Type": "application/json"},
                    content=json.dumps({"outcome": "no_issue", "rationale": rationale}),
                )
                assert response.status_code == 422
                assert response.json() in (
                    {"detail": "invalid_decision"},
                    {"detail": "invalid_request"},
                )
                assert "sensitive-" not in response.text
            for extra in ({"teacher_id": "forged"}, {"score": 1}, {"created_at": "2020-01-01"}):
                assert (
                    await client.post(
                        path + "/decisions",
                        headers=headers("teacher"),
                        json={"outcome": "no_issue", **extra},
                    )
                ).status_code == 422
            for name in ("decision_id", "teacher_id", "created_at", "report_id"):
                for bad_value in ("sensitive-null\x00", "sensitive-surrogate\ud800", {"nested": 1}):
                    response = await client.post(
                        path + "/decisions",
                        headers={**headers("teacher"), "Content-Type": "application/json"},
                        content=json.dumps({"outcome": "no_issue", name: bad_value}),
                    )
                    assert response.status_code == 422
                    assert response.json() == {"detail": "invalid_request"}
            for token in ("student", "other-student", "other-teacher"):
                for report_id in (report["report_id"], "missing"):
                    base = f"/reports/{report_id}/decisions"
                    assert (await client.get(base, headers=headers(token))).status_code == 404
                    assert (
                        await client.post(
                            base, headers=headers(token), json={"outcome": "no_issue"}
                        )
                    ).status_code == 404
            for token in ("other-student", "other-teacher"):
                assert (
                    await client.get(path + "/feedback", headers=headers(token))
                ).status_code == 404
            assert (
                await client.get("/reports/missing/feedback", headers=headers("student"))
            ).status_code == 404
            assert (
                await client.get("/reports/missing/decisions", headers=headers("teacher"))
            ).status_code == 404
            first = await client.post(
                path + "/decisions",
                headers=headers("teacher"),
                json={"outcome": "needs_clarification", "rationale": "  Explain the evidence. "},
            )
            assert first.status_code == 201, first.text
            first_value = first.json()
            assert first_value["teacher_id"] == "teacher001"
            assert first_value["rationale"] == "Explain the evidence."
            second = await client.post(
                path + "/decisions",
                headers=headers("teacher-two"),
                json={"outcome": "policy_violation", "rationale": "Reviewed with the student."},
            )
            assert second.status_code == 201, second.text
            assert second.json()["teacher_id"] == "teacher002"
            assert first_value["decision_id"] != second.json()["decision_id"]
            expected = [first_value, second.json()]
            assert (
                await client.get(path + "/decisions", headers=headers("teacher"))
            ).json() == expected
            feedback = (await client.get(path + "/feedback", headers=headers("student"))).json()
            assert feedback == [
                {k: v for k, v in value.items() if k != "teacher_id"} for value in expected
            ]
            assert (
                await client.get(path + "/feedback", headers=headers("teacher"))
            ).json() == feedback
            assert (
                await client.put(path + "/decisions", headers=headers("teacher"), json={})
            ).status_code == 405

        async def persisted() -> None:
            engine = create_async_engine(database_url)
            try:
                records = PostgresDecisions(engine)
                assert (
                    await records.report_submission(report["report_id"])
                ).submission_id == payload["submission_id"]
                assert len(await records.decisions(report["report_id"])) == 2
                with pytest.raises(KeyError):
                    await records.report_submission("missing")
                async with records.sessions() as session:
                    assert (
                        await session.scalar(select(func.count()).select_from(SavedDecision)) == 2
                    )
            finally:
                await engine.dispose()

        await persisted()

    asyncio.run(scenario())
