"""
Sandboxed Verification & The 3-Strike Self-Correction Loop.
"""

import os
import re
import shutil
import tempfile
import logging
from typing import Optional, List, Dict, Tuple
from pydantic import BaseModel

from patchwork.config import settings
from patchwork.guardrails.rules import is_protected_file, validate_proposed_patch
from patchwork.brain.patcher import apply_unified_diff, extract_diff_from_llm_response, extract_target_file_from_diff
from patchwork.brain.prompts import build_reflection_prompt
from patchwork.brain.llm import llm_client
from patchwork.extractor.ast_extractor import ASTContextExtractor
from patchwork.extractor.parser import extract_stack_trace
from patchwork.sandbox.docker_manager import DockerSandboxManager
from patchwork.sandbox.local_runner import run_local_test
from patchwork.database import record_patch_attempt, record_job_event, clear_patch_attempts

logger = logging.getLogger("patchwork.sandbox.verifier")


class VerificationResult(BaseModel):
    success: bool
    verified_diff: Optional[str] = None
    target_file: Optional[str] = None
    modified_files: Dict[str, str] = {}
    total_attempts: int = 0
    tokens_used: int = 0
    test_output: str = ""
    guardrail_violated: Optional[str] = None
    error_reason: Optional[str] = None
    runner_mode: str = "Local Runner"
    full_suite_passed: bool = True


class SandboxVerifier:
    def __init__(self):
        self.docker_manager = DockerSandboxManager()
        self._last_runner_mode: str = "Local Runner"

    async def _run_command(self, project_dir: str, command: str) -> Tuple[bool, str]:
        if settings.USE_DOCKER_SANDBOX and self.docker_manager.is_available():
            try:
                exec_res = self.docker_manager.run_in_container(
                    project_dir=project_dir,
                    test_command=command
                )
            except Exception as exc:
                logger.warning(f"Docker sandbox execution failed: {exc}. Falling back to local runner.")
            else:
                if exec_res.error and not exec_res.timed_out:
                    logger.warning(f"Docker sandbox error: {exec_res.error}. Falling back to local runner.")
                else:
                    self._last_runner_mode = "Docker Container"
                    return exec_res.success, (exec_res.output or exec_res.error or "")

        self._last_runner_mode = "Local Subprocess Runner"
        exec_res = await run_local_test(
            project_dir=project_dir,
            test_command=command
        )
        return exec_res.success, (exec_res.output or exec_res.error or "")

    @staticmethod
    def _extract_failed_tests(output: str) -> List[str]:
        failed = set()
        # Progress format: path/to/file.py::test_name FAILED
        for m in re.finditer(r'([a-zA-Z0-9_\-./\\]+\.py::[^\s]+)\s+FAILED', output):
            t_id = m.group(1).replace("\\", "/")
            failed.add(t_id)
            if "::" in t_id:
                failed.add(t_id.split("::")[-1])
        # Summary format: FAILED path/to/file.py::test_name
        for m in re.finditer(r'FAILED\s+([a-zA-Z0-9_\-./\\]+\.py::[^\s\-]+)', output):
            t_id = m.group(1).replace("\\", "/")
            failed.add(t_id)
            if "::" in t_id:
                failed.add(t_id.split("::")[-1])
        return list(failed)

    @staticmethod
    def _looks_like_patch(text: str) -> bool:
        """Guards against an LLM reflection that returns prose instead of a diff."""
        if not text:
            return False
        if "@@" in text:
            return True
        lines = text.splitlines()
        has_header = "--- " in text and "+++ " in text
        has_change = any(
            (line.startswith("+") and not line.startswith("+++")) or
            (line.startswith("-") and not line.startswith("---"))
            for line in lines
        )
        return has_header and has_change

    async def verify_and_heal(
        self,
        job_id: str,
        repo_files: Dict[str, str],  # relative_path -> content
        initial_diff: str,
        target_file: str,
        code_context: str,
        test_command: str = "pytest -v",
        max_attempts: Optional[int] = None,
        pre_existing_failures: Optional[List[str]] = None
    ) -> VerificationResult:
        """
        Coordinates the 3-strike self-correction loop.
        Applies fix in an ephemeral sandbox, executes tests, and feeds errors
        back to LLM if tests fail.
        """
        if max_attempts is None:
            max_attempts = settings.MAX_RETRY_ATTEMPTS
        current_diff = extract_diff_from_llm_response(initial_diff)
        current_target_file = target_file
        current_code_context = code_context
        last_test_output = ""
        reflection_tokens = 0
        modified_files: Dict[str, str] = {}
        best_failure_count: Optional[int] = None

        # Create temporary working directory for the sandbox
        temp_sandbox_dir = tempfile.mkdtemp(prefix="patchwork_sandbox_")

        try:
            # 0. Ensure fresh patch attempts slate for this job
            await clear_patch_attempts(job_id)

            # 1. Populate initial sandbox workspace with repository files
            self._write_repo_files(temp_sandbox_dir, repo_files)

            use_docker = settings.USE_DOCKER_SANDBOX and self.docker_manager.is_available()
            runner_tag = "Docker Sandbox" if use_docker else "Local Runner"

            for attempt in range(1, max_attempts + 1):
                logger.info(f"[{job_id}] Starting Sandbox Verification - Attempt {attempt}/{max_attempts} ({runner_tag})")
                await record_job_event(
                    job_id=job_id,
                    stage="verifying",
                    message=f"Sandbox Attempt {attempt}/{max_attempts} ({runner_tag}): Validating guardrails and applying patch to {current_target_file}...",
                    level="info"
                )

                # 2. Check Guardrails for proposed patch (check both target_file and diff header target)
                diff_target = extract_target_file_from_diff(current_diff)
                effective_target = diff_target or current_target_file
                norm_diff_target = diff_target.replace("\\", "/").lstrip("./") if diff_target else None
                norm_cur_target = current_target_file.replace("\\", "/").lstrip("./")
                if norm_diff_target and norm_diff_target != norm_cur_target:
                    guardrail_res = validate_proposed_patch(diff_target, current_diff)
                    allow_reflection_pivot = False
                    if guardrail_res.passed and attempt > 1:
                        try:
                            cand_disk = self._safe_sandbox_path(temp_sandbox_dir, norm_diff_target)
                            if os.path.isfile(cand_disk):
                                allow_reflection_pivot = True
                                current_target_file = norm_diff_target
                        except ValueError:
                            allow_reflection_pivot = False
                    if guardrail_res.passed and not allow_reflection_pivot:
                        from patchwork.guardrails.rules import GuardrailCheckResult
                        guardrail_res = GuardrailCheckResult(
                            passed=False,
                            violation_code="TARGET_MISMATCH",
                            reason=f"Patch targets '{diff_target}' instead of diagnosed file '{current_target_file}'.",
                        )
                else:
                    guardrail_res = validate_proposed_patch(effective_target, current_diff)
                if not guardrail_res.passed:
                    logger.warning(f"[{job_id}] Patch rejected by guardrail: {guardrail_res.reason}")
                    await record_job_event(
                        job_id=job_id,
                        stage="guardrail_rejected",
                        message=f"Attempt {attempt}: Patch violated guardrail ({guardrail_res.reason})",
                        level="error"
                    )
                    await record_patch_attempt(
                        job_id=job_id,
                        attempt_number=attempt,
                        patch_diff=current_diff,
                        test_output=f"GUARDRAIL REJECTED: {guardrail_res.reason}",
                        passed=False
                    )
                    return VerificationResult(
                        success=False,
                        total_attempts=attempt,
                        tokens_used=reflection_tokens,
                        guardrail_violated=guardrail_res.violation_code,
                        error_reason=guardrail_res.reason
                    )

                # 3. Apply patch to file in sandbox workspace
                try:
                    file_disk_path = self._safe_sandbox_path(temp_sandbox_dir, current_target_file)
                except ValueError as path_err:
                    logger.warning(f"[{job_id}] Unsafe target file path: {path_err}")
                    return VerificationResult(
                        success=False,
                        total_attempts=attempt,
                        tokens_used=reflection_tokens,
                        guardrail_violated="UNSAFE_PATH",
                        error_reason=str(path_err),
                    )

                if not os.path.exists(file_disk_path):
                    error_msg = f"Target file '{current_target_file}' not found in sandbox."
                    logger.error(error_msg)
                    return VerificationResult(
                        success=False,
                        total_attempts=attempt,
                        error_reason=error_msg
                    )

                with open(file_disk_path, "r", encoding="utf-8") as f:
                    orig_content = f.read()

                patch_res = apply_unified_diff(orig_content, current_diff)
                if not patch_res.success:
                    logger.warning(f"[{job_id}] Failed to apply diff: {patch_res.error}")
                    last_test_output = f"Diff application error: {patch_res.error}"
                else:
                    with open(file_disk_path, "w", encoding="utf-8") as f:
                        f.write(patch_res.patched_code)

                    # 4. Run tests inside isolated container or local runner
                    tests_passed, last_test_output = await self._run_command(temp_sandbox_dir, test_command)
                    full_suite_passed = tests_passed

                    # If targeted test passed, perform regression check against full test suite
                    if tests_passed and test_command.strip() != "pytest -v":
                        full_passed, full_output = await self._run_command(temp_sandbox_dir, "pytest -v")
                        if full_passed:
                            last_test_output = full_output
                            full_suite_passed = True
                        elif pre_existing_failures:
                            suite_failures = self._extract_failed_tests(full_output)
                            pre_existing_set = set(pre_existing_failures)
                            new_regressions = [
                                f for f in suite_failures
                                if f not in pre_existing_set and ("::" not in f or f.split("::")[-1] not in pre_existing_set)
                            ]
                            if suite_failures and not new_regressions:
                                logger.info(f"[{job_id}] Target test passed and all remaining failures are pre-existing in unrelated tests.")
                                tests_passed = True
                                full_suite_passed = False
                                last_test_output = f"{last_test_output}\n\n[Full suite check: unrelated pre-existing failures unchanged]\n{full_output}"
                            else:
                                details = new_regressions if new_regressions else ["Full test suite failed"]
                                logger.warning(f"[{job_id}] Patch failed full-suite regression check: {details}")
                                tests_passed = False
                                full_suite_passed = False
                                last_test_output = "Regressions detected in test suite:\n" + "\n".join(details) + f"\n\n{full_output}"
                        else:
                            logger.warning(f"[{job_id}] Full test suite failed after targeted test passed.")
                            tests_passed = False
                            full_suite_passed = False
                            last_test_output = full_output

                # 5. Record attempt outcome in database
                await record_patch_attempt(
                    job_id=job_id,
                    attempt_number=attempt,
                    patch_diff=current_diff,
                    test_output=last_test_output,
                    passed=tests_passed if patch_res.success else False
                )

                # 6. Branch on test outcome
                if patch_res.success and tests_passed:
                    modified_files[current_target_file] = patch_res.patched_code
                    logger.info(f"[{job_id}] Fix VERIFIED successfully on attempt {attempt}!")
                    await record_job_event(
                        job_id=job_id,
                        stage="verifying",
                        message=f"Sandbox Attempt {attempt}/{max_attempts} ({self._last_runner_mode}): ALL TESTS PASSED! Fix verified.",
                        level="success"
                    )
                    return VerificationResult(
                        success=True,
                        verified_diff=current_diff,
                        target_file=current_target_file,
                        modified_files=modified_files,
                        total_attempts=attempt,
                        tokens_used=reflection_tokens,
                        test_output=last_test_output,
                        runner_mode=self._last_runner_mode,
                        full_suite_passed=full_suite_passed,
                    )

                # Tests failed: if we have attempts remaining, feed back output to LLM for reflection
                if attempt < max_attempts:
                    failure_count = len({f.split("::")[-1] for f in self._extract_failed_tests(last_test_output)})
                    new_ctx = extract_stack_trace(last_test_output) if patch_res.success else None
                    new_target = None
                    norm_cur = current_target_file.replace("\\", "/").lstrip("./")
                    if new_ctx and new_ctx.failing_file:
                        norm_new = self._to_sandbox_relative_path(temp_sandbox_dir, new_ctx.failing_file)
                        if norm_new and norm_new != norm_cur and not is_protected_file(norm_new):
                            try:
                                cand_path = self._safe_sandbox_path(temp_sandbox_dir, norm_new)
                                if os.path.isfile(cand_path):
                                    new_target = norm_new
                            except ValueError:
                                new_target = None
                    if new_target is None and new_ctx:
                        test_ref = new_ctx.test_file or new_ctx.failing_file
                        if test_ref:
                            norm_test = self._to_sandbox_relative_path(temp_sandbox_dir, test_ref)
                            new_target = self._infer_target_from_test_file(temp_sandbox_dir, norm_test, norm_cur)

                    made_progress = patch_res.success and (
                        new_target is not None
                        or (best_failure_count is not None and failure_count > 0 and failure_count < best_failure_count)
                    )
                    if best_failure_count is None and patch_res.success and failure_count > 0:
                        best_failure_count = failure_count

                    if made_progress:
                        modified_files[current_target_file] = patch_res.patched_code
                        if failure_count > 0:
                            best_failure_count = failure_count
                        if new_target:
                            current_target_file = new_target
                        target_disk = self._safe_sandbox_path(temp_sandbox_dir, current_target_file)
                        with open(target_disk, "r", encoding="utf-8") as f:
                            latest_src = f.read()
                        if len(latest_src) <= 20000:
                            current_code_context = (
                                f"=== File: {current_target_file} (Current Source) ===\n{latest_src}\n"
                            )
                        else:
                            t_line = new_ctx.failing_line if new_ctx else 1
                            current_code_context = ASTContextExtractor.extract_context(
                                latest_src, current_target_file, t_line
                            ).get_focused_prompt_context()
                    elif patch_res.success:
                        with open(file_disk_path, "w", encoding="utf-8") as f:
                            f.write(orig_content)
                    else:
                        # Refresh context with exact line numbers so reflection can fix diff mismatches
                        if len(orig_content) <= 20000:
                            numbered_src = "\n".join(
                                f"{idx}: {line}" for idx, line in enumerate(orig_content.splitlines(), 1)
                            )
                            current_code_context = (
                                f"=== File: {current_target_file} (Exact Source With Line Numbers) ===\n{numbered_src}\n"
                            )

                    logger.info(f"[{job_id}] Attempt {attempt} failed. Triggering Self-Correction reflection loop.")
                    if not patch_res.success:
                        fail_event_msg = (
                            f"Sandbox Attempt {attempt}/{max_attempts} ({runner_tag}): "
                            f"Patch failed to apply ({patch_res.error}). Feeding error to AI for reflection..."
                        )
                    else:
                        err_match = re.search(r"^(ERROR:\s+.+)$", last_test_output, re.MULTILINE)
                        if err_match:
                            fail_event_msg = (
                                f"Sandbox Attempt {attempt}/{max_attempts} ({self._last_runner_mode}): "
                                f"Tests failed ({err_match.group(1)[:120]}). Feeding test feedback to AI for reflection..."
                            )
                        else:
                            fail_event_msg = (
                                f"Sandbox Attempt {attempt}/{max_attempts} ({self._last_runner_mode}): "
                                f"Tests failed. Feeding test feedback to AI for reflection..."
                            )
                    await record_job_event(
                        job_id=job_id,
                        stage="verifying",
                        message=fail_event_msg,
                        level="warning"
                    )
                    reflection_error_tail = (
                        last_test_output[-3500:] if len(last_test_output) > 3500 else last_test_output
                    )
                    prev_patch_for_prompt = (
                        f"# Pivoted to {current_target_file} to fix remaining test failures."
                        if new_target
                        else current_diff
                    )
                    reflection_prompt = build_reflection_prompt(
                        previous_patch=prev_patch_for_prompt,
                        container_test_error=reflection_error_tail,
                        code_context=current_code_context,
                        attempt_number=attempt + 1
                    )
                    diag_res = await llm_client.generate_fix(reflection_prompt)
                    reflection_tokens += diag_res.tokens_used
                    candidate_diff = extract_diff_from_llm_response(diag_res.patch_diff or "")
                    if self._looks_like_patch(candidate_diff):
                        current_diff = candidate_diff
                    elif new_target:
                        logger.warning(f"[{job_id}] Reflection did not return a usable diff for '{current_target_file}'.")
                        current_diff = ""
                        await record_job_event(
                            job_id=job_id,
                            stage="verifying",
                            message=f"Sandbox Attempt {attempt}/{max_attempts} ({self._last_runner_mode}): AI reflection returned no usable patch for {current_target_file}.",
                            level="warning"
                        )
                    else:
                        logger.warning(f"[{job_id}] Reflection did not return a usable diff; retrying with the previous patch.")
                        await record_job_event(
                            job_id=job_id,
                            stage="verifying",
                            message=f"Sandbox Attempt {attempt}/{max_attempts} ({self._last_runner_mode}): AI reflection returned no usable patch; retrying the previous patch.",
                            level="warning"
                        )

            # All attempts exhausted
            logger.warning(f"[{job_id}] All {max_attempts} attempts failed sandbox verification.")
            await record_job_event(
                job_id=job_id,
                stage="verifying",
                message=f"Sandbox verification ({runner_tag}) failed after {max_attempts} attempts.",
                level="error"
            )
            return VerificationResult(
                success=False,
                total_attempts=max_attempts,
                tokens_used=reflection_tokens,
                test_output=last_test_output,
                error_reason=f"Exceeded maximum self-correction retry attempts ({max_attempts} strikes)."
            )

        finally:
            # Ephemeral destruction: Clean up temporary sandbox directory
            try:
                shutil.rmtree(temp_sandbox_dir, ignore_errors=True)
                logger.info(f"[{job_id}] Sandbox directory cleanly destroyed.")
            except Exception:
                pass

    @staticmethod
    def _to_sandbox_relative_path(base_dir: str, raw_path: str) -> str:
        """Strip sandbox root prefix (local temp dir or Docker /workspace) from a traceback path."""
        norm = raw_path.replace("\\", "/")
        abs_base = os.path.abspath(base_dir).replace("\\", "/").rstrip("/") + "/"
        if norm.lower().startswith(abs_base.lower()):
            norm = norm[len(abs_base):]
        elif norm.startswith("/workspace/"):
            norm = norm[len("/workspace/"):]
        while norm.startswith("./"):
            norm = norm[2:]
        return norm.lstrip("/")

    @staticmethod
    def _safe_sandbox_path(base_dir: str, rel_path: str) -> str:
        """Resolves a relative path inside base_dir, rejecting path traversal and drive-letter escapes."""
        clean_rel = rel_path.replace("\\", "/").lstrip("/")
        if os.path.isabs(clean_rel) or (len(clean_rel) >= 2 and clean_rel[1] == ":"):
            raise ValueError(f"Path '{rel_path}' escapes sandbox directory.")
        abs_base = os.path.abspath(base_dir)
        abs_target = os.path.abspath(os.path.join(abs_base, clean_rel))
        if abs_target != abs_base and not abs_target.startswith(abs_base + os.sep):
            raise ValueError(f"Path '{rel_path}' escapes sandbox directory.")
        return abs_target

    def _infer_target_from_test_file(
        self,
        base_dir: str,
        test_rel_path: str,
        current_target: str,
    ) -> Optional[str]:
        """Infer the source module under test from imports in a failing test file."""
        try:
            test_disk_path = self._safe_sandbox_path(base_dir, test_rel_path)
        except ValueError:
            return None
        if not os.path.isfile(test_disk_path):
            return None

        try:
            with open(test_disk_path, "r", encoding="utf-8") as f:
                test_src = f.read()
        except OSError:
            return None

        candidates: List[str] = []
        for match in re.finditer(r"^\s*(?:from|import)\s+([a-zA-Z0-9_.]+)", test_src, re.MULTILINE):
            mod = match.group(1)
            mod_path = mod.replace(".", "/")
            candidates.append(f"{mod_path}.py")
            candidates.append(f"{mod_path}/__init__.py")

        for cand in candidates:
            if cand == current_target or is_protected_file(cand):
                continue
            try:
                cand_disk = self._safe_sandbox_path(base_dir, cand)
            except ValueError:
                continue
            if os.path.isfile(cand_disk):
                return cand
        return None

    def _write_repo_files(self, target_dir: str, files: Dict[str, str]) -> None:
        """Writes repo file dictionary into destination sandbox directory."""
        for rel_path, content in files.items():
            full_path = self._safe_sandbox_path(target_dir, rel_path)
            os.makedirs(os.path.dirname(full_path), exist_ok=True)
            with open(full_path, "w", encoding="utf-8") as f:
                f.write(content)
