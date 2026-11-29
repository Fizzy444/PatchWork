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


@pytest.mark.asyncio
async def test_verifier_fails_when_full_suite_fails_without_pre_existing():
    await init_db()
    verifier = SandboxVerifier()

    repo_files = {
        "service.py": "def calculate(): return 42\n",
        "tests/test_service.py": "def test_calculate(): pass\n"
    }
    targeted_cmd = "pytest -v tests/test_service.py::test_calculate"

    async def mock_run_command(project_dir, command):
        if command == targeted_cmd:
            return True, "test_calculate PASSED"
        return False, "FAILED tests/test_service.py::test_other - AssertionError"

    initial_diff = "--- a/service.py\n+++ b/service.py\n@@ -1,1 +1,1 @@\n-def calculate(): return 42\n+def calculate(): return 42\n"

    with patch.object(verifier, "_run_command", side_effect=mock_run_command):
        res = await verifier.verify_and_heal(
            job_id="test-job-full-suite-fail",
            repo_files=repo_files,
            initial_diff=initial_diff,
            target_file="service.py",
            code_context="def calculate(): return 42",
            test_command=targeted_cmd,
            pre_existing_failures=[],
            max_attempts=1
        )

    assert res.success is False


@pytest.mark.asyncio
async def test_verifier_fails_when_full_suite_has_collection_error():
    await init_db()
    verifier = SandboxVerifier()

    repo_files = {
        "service.py": "def calculate(): return 42\n",
        "tests/test_service.py": "def test_calculate(): pass\n"
    }
    targeted_cmd = "pytest -v tests/test_service.py::test_calculate"

    async def mock_run_command(project_dir, command):
        if command == targeted_cmd:
            return True, "test_calculate PASSED"
        return False, "ERROR collecting tests/test_broken.py\nSyntaxError: invalid syntax"

    initial_diff = "--- a/service.py\n+++ b/service.py\n@@ -1,1 +1,1 @@\n-def calculate(): return 42\n+def calculate(): return 42\n"

    with patch.object(verifier, "_run_command", side_effect=mock_run_command):
        res = await verifier.verify_and_heal(
            job_id="test-job-collection-err",
            repo_files=repo_files,
            initial_diff=initial_diff,
            target_file="service.py",
            code_context="def calculate(): return 42",
            test_command=targeted_cmd,
            pre_existing_failures=["tests/test_other.py::test_coupon"],
            max_attempts=1
        )

    assert res.success is False


@pytest.mark.asyncio
async def test_pipeline_rejects_partial_fix_and_heals_all_failures_in_file():
    import uuid
    from patchwork.database import create_job_record, get_job
    from patchwork.pipeline import pipeline_orchestrator
    from patchwork.queue.broker import JobMessage

    await init_db()
    repo_files = {
        "checkout.py": (
            "from decimal import Decimal\n\n"
            "def prune_and_sum(items):\n"
            "    total = 0\n"
            "    for x in items:\n"
            "        if x < 0:\n"
            "            items.remove(x)\n"
            "            continue\n"
            "        total += x\n"
            "    return total\n\n"
            "def calc_tax(amount, rate):\n"
            "    return amount * rate\n"
        ),
        "tests/test_checkout.py": (
            "from decimal import Decimal\n"
            "from checkout import prune_and_sum, calc_tax\n\n"
            "def test_prune():\n"
            "    assert prune_and_sum([-1, 10, 5]) == 15\n\n"
            "def test_tax():\n"
            "    assert calc_tax(Decimal('100.00'), 0.08) == Decimal('8.00')\n"
        ),
    }

    ci_log = (
        "=================================== FAILURES ===================================\n"
        "__________________________________ test_prune __________________________________\n"
        "tests/test_checkout.py:5: in test_prune\n"
        "    assert prune_and_sum([-1, 10, 5]) == 15\n"
        "E   AssertionError: assert 5 == 15\n"
        "___________________________________ test_tax ___________________________________\n"
        "tests/test_checkout.py:8: in test_tax\n"
        "    assert calc_tax(Decimal('100.00'), 0.08) == Decimal('8.00')\n"
        "checkout.py:13: in calc_tax\n"
        "    return amount * rate\n"
        "E   TypeError: unsupported operand type(s) for *: 'decimal.Decimal' and 'float'\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/test_checkout.py::test_prune - AssertionError: assert 5 == 15\n"
        "FAILED tests/test_checkout.py::test_tax - TypeError: unsupported operand type(s) for *: 'decimal.Decimal' and 'float'\n"
    )

    partial_diff = (
        "--- a/checkout.py\n"
        "+++ b/checkout.py\n"
        "@@ -12,2 +12,2 @@\n"
        " def calc_tax(amount, rate):\n"
        "-    return amount * rate\n"
        "+    return amount * Decimal(str(rate))\n"
    )
    full_diff = (
        "--- a/checkout.py\n"
        "+++ b/checkout.py\n"
        "@@ -5,6 +5,6 @@\n"
        "-    for x in items:\n"
        "+    for x in list(items):\n"
        "         if x < 0:\n"
        "             items.remove(x)\n"
        "             continue\n"
        "         total += x\n"
        "     return total\n"
        "@@ -12,2 +12,2 @@\n"
        " def calc_tax(amount, rate):\n"
        "-    return amount * rate\n"
        "+    return amount * Decimal(str(rate))\n"
    )

    llm_responses = iter([
        SimpleNamespace(root_cause="Decimal * float", patch_diff=partial_diff, tokens_used=100),
        SimpleNamespace(root_cause="Decimal * float + list mutation", patch_diff=full_diff, tokens_used=120),
    ])

    job_id = f"test-multi-bug-{uuid.uuid4().hex[:8]}"
    msg = JobMessage(
        job_id=job_id,
        repo_name="org/multi-bug",
        branch_name="main",
        commit_sha="deadbeef",
        workflow_name="CI",
        run_id=888,
    )
    await create_job_record(
        job_id=job_id,
        repo_name=msg.repo_name,
        branch_name=msg.branch_name,
        commit_sha=msg.commit_sha,
        workflow_name=msg.workflow_name,
        run_id=msg.run_id,
    )

    with patch("patchwork.pipeline.github_client.fetch_workflow_logs", new_callable=AsyncMock, return_value=ci_log), \
         patch("patchwork.pipeline.llm_client.generate_fix", new_callable=AsyncMock, side_effect=lambda *a, **kw: next(llm_responses)), \
         patch("patchwork.sandbox.verifier.llm_client.generate_fix", new_callable=AsyncMock, side_effect=lambda *a, **kw: next(llm_responses)), \
         patch("patchwork.pipeline.github_client.open_remediation_pr", new_callable=AsyncMock, return_value=("https://github.com/org/multi-bug/pull/1", 1)):
        ok = await pipeline_orchestrator.execute_job(msg, local_repo_files=repo_files)

    assert ok is True
    job = await get_job(job_id)
    assert job is not None
    assert job.attempts_count == 2
    assert job.attempts[0].passed is False
    assert job.attempts[1].passed is True


@pytest.mark.asyncio
async def test_verifier_strips_sandbox_temp_prefix_on_reflection():
    await init_db()
    verifier = SandboxVerifier()

    repo_files = {
        "ledger/inventory.py": "def f():\n    return 1 / 0\n",
        "tests/test_inventory.py": "from ledger.inventory import f\ndef test_f(): assert f() == 1\n",
    }

    diff1 = "--- a/ledger/inventory.py\n+++ b/ledger/inventory.py\n@@ -1,2 +1,2 @@\n def f():\n-    return 1 / 0\n+    return 2 / 0\n"
    diff2 = "--- a/ledger/inventory.py\n+++ b/ledger/inventory.py\n@@ -1,2 +1,2 @@\n def f():\n-    return 1 / 0\n+    return 1\n"

    call_count = 0

    async def mock_run_command(project_dir, command):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            abs_file = f"{project_dir}/ledger/inventory.py".replace("\\", "/")
            return False, (
                "_________________________ test_f _________________________\n"
                f"{abs_file}:2: in f\n"
                "    return 2 / 0\n"
                "E   ZeroDivisionError: division by zero\n"
                "FAILED tests/test_inventory.py::test_f - ZeroDivisionError\n"
            )
        return True, "1 passed"

    reflection_res = SimpleNamespace(patch_diff=diff2, tokens_used=50)

    with patch.object(verifier, "_run_command", side_effect=mock_run_command), \
         patch("patchwork.sandbox.verifier.llm_client.generate_fix", new_callable=AsyncMock, return_value=reflection_res):
        res = await verifier.verify_and_heal(
            job_id="test-strip-sandbox-prefix",
            repo_files=repo_files,
            initial_diff=diff1,
            target_file="ledger/inventory.py",
            code_context="def f():\n    return 1 / 0\n",
            test_command="pytest -v tests/test_inventory.py",
            max_attempts=2,
        )

    assert res.success is True
    assert res.target_file == "ledger/inventory.py"


def test_resolve_repo_test_file():
    from patchwork.pipeline import PipelineOrchestrator

    repo_files = {
        "math_service.py": "",
        "backend/tests/test_math_service.py": "",
        "tests/test_other.py": "",
    }
    assert PipelineOrchestrator._resolve_repo_test_file("tests/test_other.py", repo_files) == "tests/test_other.py"
    assert PipelineOrchestrator._resolve_repo_test_file("tests/test_math_service.py", repo_files) == "backend/tests/test_math_service.py"
    assert PipelineOrchestrator._resolve_repo_test_file("test_math_service.py", repo_files) == "backend/tests/test_math_service.py"
    assert PipelineOrchestrator._resolve_repo_test_file("tests/missing_test.py", repo_files) is None
    assert PipelineOrchestrator._resolve_repo_test_file("../evil.py", repo_files) is None


@pytest.mark.asyncio
async def test_verifier_refreshes_numbered_context_on_diff_apply_failure():
    await init_db()
    verifier = SandboxVerifier()

    repo_files = {
        "math_service.py": "def divide(a: int, b: int) -> int:\n    return a / b\n",
        "tests/test_math_service.py": "from math_service import divide\ndef test_divide(): assert divide(10, 2) == 5\n",
    }
    bad_diff = (
        "--- a/math_service.py\n"
        "+++ b/math_service.py\n"
        "@@ -1,2 +1,4 @@\n"
        " def divide(a: int, b: int) -> float:\n"
        "+    if b == 0:\n"
        "+        raise ValueError('zero')\n"
        "     return a / b\n"
    )
    good_diff = (
        "--- a/math_service.py\n"
        "+++ b/math_service.py\n"
        "@@ -1,2 +1,4 @@\n"
        " def divide(a: int, b: int) -> int:\n"
        "+    if b == 0:\n"
        "+        raise ValueError('zero')\n"
        "     return a / b\n"
    )

    captured_prompts = []

    async def fake_generate_fix(prompt):
        captured_prompts.append(prompt)
        return SimpleNamespace(patch_diff=good_diff, tokens_used=25)

    async def mock_run_command(project_dir, command):
        return True, "1 passed"

    with patch.object(verifier, "_run_command", side_effect=mock_run_command), \
         patch("patchwork.sandbox.verifier.llm_client.generate_fix", side_effect=fake_generate_fix):
        res = await verifier.verify_and_heal(
            job_id="test-diff-apply-refresh",
            repo_files=repo_files,
            initial_diff=bad_diff,
            target_file="math_service.py",
            code_context="def divide(a: int, b: int) -> float:\n    return a / b\n",
            test_command="pytest -v tests/test_math_service.py",
            max_attempts=2,
        )

    assert res.success is True
    assert res.total_attempts == 2
    assert len(captured_prompts) == 1
    assert "1: def divide(a: int, b: int) -> int:" in captured_prompts[0]


@pytest.mark.asyncio
async def test_verifier_pivots_to_imported_module_on_test_assertion_failure():
    await init_db()
    verifier = SandboxVerifier()

    repo_files = {
        "ledger/inventory.py": "def ok():\n    return 0\n",
        "ledger/reconciliation.py": "def to_cents(x):\n    return 1998\n",
        "tests/test_inventory.py": "from ledger.inventory import ok\ndef test_ok(): assert ok() == 1\n",
        "tests/test_reconciliation.py": "from ledger.reconciliation import to_cents\ndef test_rec(): assert to_cents(19.99) == 1999\n",
    }

    diff1 = "--- a/ledger/inventory.py\n+++ b/ledger/inventory.py\n@@ -1,2 +1,2 @@\n def ok():\n-    return 0\n+    return 1\n"
    diff2 = "--- a/ledger/reconciliation.py\n+++ b/ledger/reconciliation.py\n@@ -1,2 +1,2 @@\n def to_cents(x):\n-    return 1998\n+    return 1999\n"

    call_count = 0

    async def mock_run_command(project_dir, command):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return False, (
                "_________________________ test_rec _________________________\n"
                "tests/test_reconciliation.py:2: in test_rec\n"
                "    assert to_cents(19.99) == 1999\n"
                "E   AssertionError: assert 1998 == 1999\n"
                "FAILED tests/test_reconciliation.py::test_rec - AssertionError\n"
            )
        return True, "2 passed"

    reflection_res = SimpleNamespace(patch_diff=diff2, tokens_used=40)

    with patch.object(verifier, "_run_command", side_effect=mock_run_command), \
         patch("patchwork.sandbox.verifier.llm_client.generate_fix", new_callable=AsyncMock, return_value=reflection_res):
        res = await verifier.verify_and_heal(
            job_id="test-multi-file-pivot",
            repo_files=repo_files,
            initial_diff=diff1,
            target_file="ledger/inventory.py",
            code_context="def ok():\n    return 0\n",
            test_command="pytest -v",
            max_attempts=3,
        )

    assert res.success is True
    assert res.total_attempts == 2
    assert "ledger/inventory.py" in res.modified_files
    assert "ledger/reconciliation.py" in res.modified_files


