"""
Tests for SandboxVerifier targeted test execution and pre-existing failure tolerance.
"""

import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from patchwork.sandbox.verifier import SandboxVerifier, VerificationResult
from patchwork.sandbox.docker_manager import ContainerExecutionResult
from patchwork.sandbox.local_runner import LocalExecutionResult
from patchwork.database import init_db


@pytest.mark.asyncio
async def test_verifier_tolerates_pre_existing_failures_when_target_passes():
    await init_db()
    verifier = SandboxVerifier()

    repo_files = {
        "service.py": "def calculate(): return 42\n",
        "tests/test_service.py": "def test_calculate(): pass\n"
    }

    # Simulate: targeted test passes, full suite has pre-existing failure
    targeted_cmd = "pytest -v tests/test_service.py::test_calculate"
    full_output = (
        "FAILED tests/test_other.py::test_coupon - AssertionError\n"
        "1 failed, 1 passed in 0.1s"
    )

    async def mock_run_command(project_dir, command):
        if command == targeted_cmd:
            return True, "test_calculate PASSED"
        elif command == "pytest -v":
            return False, full_output
        return True, ""

    initial_diff = """--- a/service.py
+++ b/service.py
@@ -1,1 +1,1 @@
-def calculate(): return 42
+def calculate(): return 42
"""

    with patch.object(verifier, "_run_command", side_effect=mock_run_command):
        res = await verifier.verify_and_heal(
            job_id="test-job-pre-existing",
            repo_files=repo_files,
            initial_diff=initial_diff,
            target_file="service.py",
            code_context="def calculate(): return 42",
            test_command=targeted_cmd,
            pre_existing_failures=["tests/test_other.py::test_coupon", "test_coupon"],
            max_attempts=1
        )

    assert res.success is True
    assert res.total_attempts == 1


@pytest.mark.asyncio
async def test_verifier_rejects_patch_introducing_new_regression():
    await init_db()
    verifier = SandboxVerifier()

    repo_files = {
        "service.py": "def calculate(): return 42\n",
        "tests/test_service.py": "def test_calculate(): pass\n"
    }

    targeted_cmd = "pytest -v tests/test_service.py::test_calculate"
    full_output = (
        "FAILED tests/test_regression.py::test_unexpected - AssertionError\n"
        "1 failed in 0.1s"
    )

    async def mock_run_command(project_dir, command):
        if command == targeted_cmd:
            return True, "test_calculate PASSED"
        elif command == "pytest -v":
            return False, full_output
        return True, ""

    initial_diff = """--- a/service.py
+++ b/service.py
@@ -1,1 +1,1 @@
-def calculate(): return 42
+def calculate(): return 42
"""

    with patch.object(verifier, "_run_command", side_effect=mock_run_command):
        res = await verifier.verify_and_heal(
            job_id="test-job-regression",
            repo_files=repo_files,
            initial_diff=initial_diff,
            target_file="service.py",
            code_context="def calculate(): return 42",
            test_command=targeted_cmd,
            pre_existing_failures=["tests/test_other.py::test_coupon"],
            max_attempts=1
        )

    assert res.success is False
    assert res.total_attempts == 1
    assert "Exceeded maximum self-correction retry attempts" in res.error_reason


@pytest.mark.asyncio
async def test_verifier_clears_previous_attempts_on_rerun():
    from patchwork.database import record_patch_attempt, get_job, create_job_record
    await init_db()
    verifier = SandboxVerifier()

    job_id = "test-job-clear-attempts"
    await create_job_record(
        job_id=job_id,
        repo_name="org/repo",
        branch_name="main",
        commit_sha="abc1234",
        workflow_name="CI",
        run_id=999
    )

    # Seed 3 old failed attempts
    await record_patch_attempt(job_id, 1, "diff1", "fail1", False)
    await record_patch_attempt(job_id, 2, "diff2", "fail2", False)
    await record_patch_attempt(job_id, 3, "diff3", "fail3", False)

    job_before = await get_job(job_id)
    assert len(job_before.attempts) == 3

    # Now run verifier with a mock that succeeds on attempt 1
    repo_files = {
        "service.py": "def calculate(): return 42\n",
        "tests/test_service.py": "def test_calculate(): pass\n"
    }
    initial_diff = """--- a/service.py
+++ b/service.py
@@ -1,1 +1,1 @@
-def calculate(): return 42
+def calculate(): return 42
"""

    async def mock_run_command(project_dir, command):
        return True, "PASSED"

    with patch.object(verifier, "_run_command", side_effect=mock_run_command):
        res = await verifier.verify_and_heal(
            job_id=job_id,
            repo_files=repo_files,
            initial_diff=initial_diff,
            target_file="service.py",
            code_context="def calculate(): return 42",
            test_command="pytest -v",
            max_attempts=1
        )

    assert res.success is True
    # The previous 3 attempts must be gone, only the new 1 attempt remains
    job_after = await get_job(job_id)
    assert len(job_after.attempts) == 1
    assert job_after.attempts[0].attempt_number == 1
    assert job_after.attempts[0].passed is True


@pytest.mark.asyncio
async def test_run_command_falls_back_to_local_on_docker_infrastructure_error():
    verifier = SandboxVerifier()
    docker_result = ContainerExecutionResult(
        success=False, exit_code=1, output="", error="Sandbox image missing pytest"
    )

    with patch.object(verifier.docker_manager, "is_available", return_value=True), \
         patch.object(verifier.docker_manager, "run_in_container", return_value=docker_result), \
         patch("patchwork.sandbox.verifier.run_local_test", new_callable=AsyncMock) as mock_local:
        mock_local.return_value = LocalExecutionResult(success=True, exit_code=0, output="local PASSED")
        ok, output = await verifier._run_command("/tmp/project", "pytest -v")

    assert ok is True
    assert output == "local PASSED"
    mock_local.assert_awaited_once()


@pytest.mark.asyncio
async def test_reflection_without_diff_keeps_previous_patch():
    from patchwork.database import create_job_record, get_job

    await init_db()
    job_id = "test-job-reflection-no-diff"
    await create_job_record(
        job_id=job_id,
        repo_name="org/repo",
        branch_name="main",
        commit_sha="abc1234",
        workflow_name="CI",
        run_id=1001
    )

    verifier = SandboxVerifier()
    repo_files = {
        "service.py": "def calculate(): return 42\n",
        "tests/test_service.py": "def test_calculate(): pass\n"
    }
    initial_diff = """--- a/service.py
+++ b/service.py
@@ -1,1 +1,1 @@
-def calculate(): return 42
+def calculate(): return 42
"""
    bad_reflection = SimpleNamespace(
        patch_diff="The failure was environmental; no code patch is required.",
        tokens_used=1
    )

    targeted_results = iter([(False, "pytest not found"), (True, "PASSED")])
    targeted_cmd = "pytest -v tests/test_service.py::test_calculate"

    async def mock_run_command(project_dir, command):
        if command == targeted_cmd:
            return next(targeted_results)
        return True, "full suite PASSED"

    with patch.object(
        verifier, "_run_command", side_effect=mock_run_command
    ), patch(
        "patchwork.sandbox.verifier.llm_client.generate_fix",
        new_callable=AsyncMock,
        return_value=bad_reflection
    ):
        res = await verifier.verify_and_heal(
            job_id=job_id,
            repo_files=repo_files,
            initial_diff=initial_diff,
            target_file="service.py",
            code_context="def calculate(): return 42",
            test_command=targeted_cmd,
            max_attempts=2
        )

    assert res.success is True
    job = await get_job(job_id)
    assert job.attempts[1].patch_diff == initial_diff.strip()
