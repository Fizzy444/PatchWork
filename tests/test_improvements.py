"""
Tests for runtime settings propagation, token accounting, path safety,
patcher anchor matching, and webhook null-field handling.
"""

import hashlib
import hmac
import json
import uuid
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from patchwork.brain.patcher import apply_unified_diff
from patchwork.config import settings
from patchwork.database import create_job_record, get_job, init_db, rerun_job
from patchwork.gateway.app import app
from patchwork.github.client import GitHubClient
from patchwork.guardrails.rules import check_diff_size_limit
from patchwork.pipeline import pipeline_orchestrator
from patchwork.queue.broker import JobMessage
from patchwork.sandbox.verifier import SandboxVerifier


def test_github_client_reads_runtime_settings(monkeypatch):
    client = GitHubClient()
    monkeypatch.setattr(settings, "GITHUB_TOKEN", "runtime-pat-123")
    monkeypatch.setattr(settings, "GITHUB_APP_ID", "99999")
    assert client.token == "runtime-pat-123"
    assert client.app_id == "99999"


def test_diff_size_limit_uses_runtime_settings(monkeypatch):
    diff = "\n".join(["--- a/foo.py", "+++ b/foo.py", "@@ -1,1 +1,4 @@", "+a", "+b", "+c", "+d"])
    monkeypatch.setattr(settings, "MAX_DIFF_LINES", 2)
    passed, total, _ = check_diff_size_limit(diff)
    assert passed is False
    assert total == 4

    monkeypatch.setattr(settings, "MAX_DIFF_LINES", 10)
    passed, total, _ = check_diff_size_limit(diff)
    assert passed is True


def test_patcher_rejects_ambiguous_short_anchor():
    original = "def first():\n    return None\n\ndef second():\n    x = 1\n    return x\n"
    diff = """--- a/mod.py
+++ b/mod.py
@@ -10,3 +10,3 @@
 def missing_func():
-    do_something_else()
+    do_fixed()
     return None
"""
    res = apply_unified_diff(original, diff)
    assert res.success is False


@pytest.mark.asyncio
async def test_sandbox_rejects_path_traversal():
    verifier = SandboxVerifier()
    res = await verifier.verify_and_heal(
        job_id="job-traversal",
        repo_files={"math_service.py": "def divide(a, b):\n    return a / b\n"},
        initial_diff="--- a/../../evil.py\n+++ b/../../evil.py\n@@ -1 +1 @@\n-x\n+y\n",
        target_file="../../evil.py",
        code_context="",
    )
    assert res.success is False
    assert res.guardrail_violated == "UNSAFE_PATH"


@pytest.mark.asyncio
async def test_pipeline_does_not_double_count_tokens_and_rerun_resets():
    await init_db()
    repo_files = {
        "math_service.py": "def divide(a: int, b: int) -> int:\n    return a / b\n",
        "tests/test_math_service.py": (
            "from math_service import divide\n\n"
            "def test_divide():\n"
            "    assert divide(10, 2) == 5\n"
            "    assert divide(10, 0) == 0\n"
        ),
    }
    job_id = f"test-tokens-{uuid.uuid4().hex[:8]}"
    msg = JobMessage(
        job_id=job_id,
        repo_name="test-org/token-service",
        branch_name="main",
        commit_sha="abc123",
        workflow_name="CI",
        run_id=777,
    )
    await create_job_record(
        job_id=job_id,
        repo_name=msg.repo_name,
        branch_name=msg.branch_name,
        commit_sha=msg.commit_sha,
        workflow_name=msg.workflow_name,
        run_id=msg.run_id,
    )

    ok = await pipeline_orchestrator.execute_job(msg, local_repo_files=repo_files)
    assert ok is True

    job = await get_job(job_id)
    assert job is not None
    # Mock LLM returns 240 tokens for diagnosis; must not be double-counted as 480
    assert job.tokens_used == 240

    reset_job = await rerun_job(job_id)
    assert reset_job is not None
    assert reset_job.tokens_used == 0


@pytest.mark.asyncio
async def test_webhook_handles_null_sender_and_installation():
    await init_db()
    payload = {
        "action": "completed",
        "workflow_run": {
            "id": 4242,
            "name": "CI",
            "head_branch": "main",
            "head_sha": "deadbeef",
            "conclusion": "failure",
        },
        "repository": {"full_name": "org/repo"},
        "sender": None,
        "installation": None,
    }
    body = json.dumps(payload).encode("utf-8")
    mac = hmac.new(settings.GITHUB_WEBHOOK_SECRET.encode("utf-8"), msg=body, digestmod=hashlib.sha256)
    headers = {
        "X-GitHub-Event": "workflow_run",
        "X-Hub-Signature-256": f"sha256={mac.hexdigest()}",
    }
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/v1/webhook", content=body, headers=headers)
    assert resp.status_code == 202
    assert resp.json()["status"] == "accepted"
