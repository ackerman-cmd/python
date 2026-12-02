"""Concurrent HTTP requests use separate sessions against the migrated database."""

import asyncio
import json
import secrets
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from school_lab.adapters.process_runner import run_process
from school_lab.application.jobs import Work
from school_lab.domain.models import AnalysisReport
from school_lab.interfaces.api import Settings, build_api


def test_parallel_http_replay_failure_retry_and_immutable_submission(
    database_url: str, payload: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = secrets.token_urlsafe(32)
    auth = tmp_path / "principals.json"
    auth.write_text(json.dumps({token: {"role": "student", "subject": payload["student_id"]}}))
    monkeypatch.setenv("LAB3_AUTH_FILE", str(auth))
    monkeypatch.setenv("LAB3_DATABASE_URL", database_url)
    monkeypatch.setenv("LAB3_CONCURRENCY", "1")
    monkeypatch.setenv("LAB3_QUEUE", "0")
    monkeypatch.setenv("LAB3_DELAY_SECONDS", "0")
    settings = Settings.from_env()

    async def scenario() -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def controlled(work: Work) -> AnalysisReport:
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
                raise RuntimeError("controlled analyzer failure")
            return await run_process(work)

        api = build_api(settings, controlled)
        async with (
            api.router.lifespan_context(api),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api),
                base_url="http://test",
                headers={"Authorization": f"Bearer {token}"},
            ) as client,
        ):
            path = f"/submissions/{payload['submission_id']}"
            url = path + "/analysis"
            assert (await client.get(path + "/reports")).status_code == 404
            assert (await client.get(f"/jobs/{uuid4()}")).status_code == 404
            assert (
                await client.post(
                    "/submissions",
                    json=payload,
                    headers={"Authorization": f"Bearer {secrets.token_urlsafe(12)}"},
                )
            ).status_code == 401
            assert (await client.post("/submissions", json=payload)).status_code == 201
            assert (await client.post("/submissions", json=payload)).status_code == 200
            changed = dict(payload, text="different content")
            assert (await client.post("/submissions", json=changed)).status_code == 409
            assert (
                await client.post(url, json={"analyzer_id": "bad", "idempotency_key": "key"})
            ).status_code == 422
            assert (await client.post(url, json={})).status_code == 422
            replies = await asyncio.gather(
                *(client.post(url, json={"idempotency_key": "race"}) for _ in range(12))
            )
            assert {r.status_code for r in replies} == {202}
            assert len({r.json()["job_id"] for r in replies}) == 1
            jid = replies[0].json()["job_id"]
            await asyncio.wait_for(entered.wait(), 5)
            assert (
                await client.post(url, json={"idempotency_key": "race", "analyzer_id": "template"})
            ).status_code == 409
            assert (await client.post(url, json={"idempotency_key": "extra"})).status_code == 429
            release.set()

            async def terminal(job_id: str) -> dict:
                async with asyncio.timeout(15):
                    while True:
                        state = (await client.get(f"/jobs/{job_id}")).json()
                        if state["finished_at"] is not None:
                            return state
                        await asyncio.sleep(0)

            assert (await terminal(jid))["error_code"] == "analysis_error"
            replay = (await client.post(url, json={"idempotency_key": "race"})).json()
            assert replay["job_id"] == jid and replay["status"] == "failed"
            retry = (await client.post(url, json={"idempotency_key": "retry"})).json()
            assert retry["attempt_no"] == 2 and retry["job_id"] != jid
            assert (await terminal(retry["job_id"]))["status"] == "succeeded"
            assert len((await client.get(path + "/reports")).json()) == 1
            repeated = await client.post(f"/jobs/{retry['job_id']}/cancel")
            assert repeated.json()["status"] == "succeeded" and calls == 2

    asyncio.run(scenario())
