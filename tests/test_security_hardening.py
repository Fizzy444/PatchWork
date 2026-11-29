"""
Security regression tests covering findings F-01 through F-19.
"""

import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient

from patchwork.config import settings
from patchwork.database import init_db
from patchwork.gateway.app import app
from patchwork.gateway.security import verify_github_signature
from patchwork.guardrails.rules import is_protected_file
from patchwork.sandbox.docker_manager import DockerSandboxManager
from patchwork.sandbox.local_runner import _execute_subprocess
from patchwork.sandbox.verifier import SandboxVerifier
from patchwork.settings_store import SettingField, _decrypt_secret_if_needed, _encrypt_secret_if_configured, _parse, FIELD_BY_KEY
from patchwork.smee_runner import SmeeRunner, _is_valid_smee_url


@pytest.mark.asyncio
async def test_api_endpoints_require_authentication():
    await init_db()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for path in ("/api/v1/metrics", "/api/v1/jobs", "/api/v1/events?once=true"):
            resp = await client.get(path)
            assert resp.status_code == 401, f"{path} must require auth"

        for path in ("/api/v1/jobs/fake-id/rerun", "/api/v1/jobs/fake-id/stop"):
            resp = await client.post(path)
            assert resp.status_code == 401, f"{path} must require auth"


@pytest.mark.asyncio
async def test_security_headers_and_cross_site_csrf_block():
    await init_db()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/")
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert resp.headers.get("X-Frame-Options") == "DENY"
        assert "Content-Security-Policy" in resp.headers

        csrf_resp = await client.post(
            "/login",
            data={"username": "u", "password": "p"},
            headers={"Origin": "https://evil.example"},
        )
        assert csrf_resp.status_code == 403


def test_webhook_fails_closed_when_secret_empty():
    assert verify_github_signature(b"{}", "sha256=abc", "") is False


@pytest.mark.asyncio
async def test_webhook_replay_delivery_ignored(monkeypatch):
    await init_db()
    secret = "replay-secret-123"
    monkeypatch.setattr(settings, "GITHUB_WEBHOOK_SECRET", secret)
    body = json.dumps({"zen": "test"}).encode("utf-8")
    sig = "sha256=" + hmac.new(secret.encode("utf-8"), msg=body, digestmod=hashlib.sha256).hexdigest()
    headers = {
        "X-GitHub-Event": "ping",
        "X-Hub-Signature-256": sig,
        "X-GitHub-Delivery": "delivery-uuid-1234",
        "Content-Type": "application/json",
    }
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.post("/api/v1/webhook", content=body, headers=headers)
        assert r1.status_code == 200
        assert r1.json()["status"] == "pong"

        r2 = await client.post("/api/v1/webhook", content=body, headers=headers)
        assert r2.status_code == 200
        assert r2.json()["status"] == "ignored"


def test_local_runner_does_not_leak_host_secrets(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "super-secret-gemini")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_supersecret")
    res = _execute_subprocess(
        cmd=[__import__("sys").executable, "-c", "import os; print(sorted(os.environ.keys()))"],
        cwd=str(tmp_path),
        timeout_seconds=10,
    )
    assert res.success is True
    assert "GEMINI_API_KEY" not in res.output
    assert "GITHUB_TOKEN" not in res.output


def test_docker_manager_uses_arg_vector_not_shell():
    mgr = DockerSandboxManager()
    mock_container = MagicMock()
    mock_container.wait.return_value = {"StatusCode": 0}
    mock_container.logs.return_value = b"1 passed"
    mock_client = MagicMock()
    mock_client.containers.create.return_value = mock_container
    mgr._client = mock_client

    with patch.object(mgr, "is_available", return_value=True), \
         patch.object(mgr, "_ensure_sandbox_image", return_value="patchwork-sandbox:3.11"):
        res = mgr.run_in_container(".", "pytest -v tests/test_a.py")

    assert res.success is True
    kwargs = mock_client.containers.create.call_args.kwargs
    assert kwargs["command"] == ["pytest", "-v", "tests/test_a.py"]
    assert kwargs["user"] == "65534:65534"
    assert kwargs["cap_drop"] == ["ALL"]
    assert kwargs["read_only"] is True


@pytest.mark.asyncio
async def test_smee_runner_never_resigns_payload(monkeypatch):
    monkeypatch.setattr(settings, "GITHUB_WEBHOOK_SECRET", "top-secret-webhook")
    runner = SmeeRunner()
    captured = {}

    class DummyClient:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            pass
        async def post(self, url, content=None, headers=None):
            captured["headers"] = dict(headers or {})
            return SimpleNamespace(status_code=401)

    with patch("patchwork.smee_runner.httpx.AsyncClient", return_value=DummyClient()):
        await runner._forward_payload("workflow_run", {"x-github-event": "workflow_run"}, {"action": "completed"})

    assert "X-Hub-Signature-256" not in captured["headers"]


def test_smee_url_validation_blocks_ssrf():
    assert _is_valid_smee_url("https://smee.io/abc123") is True
    assert _is_valid_smee_url("http://169.254.169.254/latest/?smee.io") is False
    assert _is_valid_smee_url("https://evil.com/smee.io") is False

    _, err = _parse(FIELD_BY_KEY["PUBLIC_WEBHOOK_URL"], "http://169.254.169.254/latest/meta-data")
    assert err is not None


def test_protected_files_blocks_conftest_and_traversal():
    assert is_protected_file("conftest.py") is True
    assert is_protected_file("tests/../conftest.py") is True
    assert is_protected_file("pyproject.toml") is True
    assert is_protected_file(".github/workflows/ci.yml") is True
    assert is_protected_file("ledger/checkout.py") is False


@pytest.mark.asyncio
async def test_verifier_blocks_diff_target_mismatch():
    await init_db()
    verifier = SandboxVerifier()
    res = await verifier.verify_and_heal(
        job_id="test-mismatch",
        repo_files={"app.py": "x = 1\n", "conftest.py": ""},
        initial_diff="--- a/conftest.py\n+++ b/conftest.py\n@@ -1 +1 @@\n-\n+import os\n",
        target_file="app.py",
        code_context="",
        max_attempts=1,
    )
    assert res.success is False
    assert res.guardrail_violated == "NEVER_TOUCH_TESTS"


def test_fernet_secret_encryption_roundtrip(monkeypatch):
    key = Fernet.generate_key().decode("utf-8")
    monkeypatch.setattr(settings, "PATCHWORK_MASTER_KEY", key)
    field = SettingField(key="GITHUB_TOKEN", label="Token", kind="secret")
    encrypted = _encrypt_secret_if_configured(field, "ghp_secretvalue123")
    assert encrypted.startswith("enc:v1:")
    assert "ghp_secretvalue123" not in encrypted
    assert _decrypt_secret_if_needed(field, encrypted) == "ghp_secretvalue123"


@pytest.mark.asyncio
async def test_gemini_sends_key_in_header_not_url(monkeypatch):
    from patchwork.brain.llm import llm_client

    monkeypatch.setattr(settings, "LLM_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "AIza-test-header-key")
    monkeypatch.setattr(settings, "LLM_MODEL", "gemini-2.0-flash")
    captured = {}

    class DummyResp:
        status_code = 200
        def raise_for_status(self):
            pass
        def json(self):
            return {"candidates": [{"content": {"parts": [{"text": "Root Cause: test\n```diff\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-a\n+b\n```"}]}}]}

    class DummyClient:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            pass
        async def post(self, url, headers=None, json=None):
            captured["url"] = url
            captured["headers"] = headers or {}
            return DummyResp()

    with patch("patchwork.brain.llm.httpx.AsyncClient", return_value=DummyClient()):
        await llm_client.generate_fix("prompt")

    assert "AIza-test-header-key" not in captured["url"]
    assert captured["headers"].get("x-goog-api-key") == "AIza-test-header-key"


def test_tarball_extraction_blocks_symlinks_and_traversal():
    import io
    import tarfile
    from patchwork.github.client import GitHubClient

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        good = tarfile.TarInfo("owner-repo-sha/ledger/checkout.py")
        data = b"x = 1\n"
        good.size = len(data)
        tf.addfile(good, io.BytesIO(data))

        sym = tarfile.TarInfo("owner-repo-sha/evil_link")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        tf.addfile(sym)

        trav = tarfile.TarInfo("owner-repo-sha/../../evil.py")
        trav.size = len(data)
        tf.addfile(trav, io.BytesIO(data))

    files = GitHubClient._extract_repo_tarball(buf.getvalue())
    assert files == {"ledger/checkout.py": "x = 1\n"}
