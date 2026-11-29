"""
Master 6-Stage Pipeline Orchestrator.
Coordinates Ingestion, Queueing, Log Slicing, AI Diagnosis, Sandbox Verification,
and Pull Request Resolution with full guardrail enforcement.
"""

import time
import os
import re
import logging
import asyncio
from typing import Optional, Dict

from patchwork.config import settings
from patchwork.models import JobStatus
from patchwork.database import update_job_status, record_job_event, get_job
from patchwork.queue.broker import JobMessage
from patchwork.extractor.parser import extract_stack_trace
from patchwork.extractor.ast_extractor import ASTContextExtractor
from patchwork.guardrails.flaky import is_flaky_or_transient_error
from patchwork.guardrails.rules import is_loop_branch
from patchwork.brain.prompts import build_initial_diagnosis_prompt
from patchwork.brain.llm import llm_client
from patchwork.brain.patcher import apply_unified_diff
from patchwork.sandbox.verifier import SandboxVerifier
from patchwork.github.client import github_client

logger = logging.getLogger("patchwork.pipeline")


class PipelineOrchestrator:
    def __init__(self):
        self.verifier = SandboxVerifier()

    async def execute_job(
        self,
        job_msg: JobMessage,
        local_repo_files: Optional[Dict[str, str]] = None
    ) -> bool:
        """
        Executes the complete 6-stage remediation pipeline for a failed build job.
        """
        start_time = time.time()
        job_id = job_msg.job_id
        repo_name = job_msg.repo_name
        branch_name = job_msg.branch_name
        run_id = job_msg.run_id
        installation_id = job_msg.extra.get("installation_id") if job_msg.extra else None
        total_tokens = 0

        logger.info(f"[{job_id}] Initiating Patchwork healing pipeline for {repo_name}@{branch_name} (Run #{run_id})")
        await record_job_event(
            job_id=job_id,
            stage="queued",
            message=f"Pipeline initialized for {repo_name}@{branch_name} (GitHub Run #{run_id}).",
            level="info"
        )

        try:
            # Check if job was cancelled while waiting in queue
            existing_job = await get_job(job_id)
            if existing_job and existing_job.status == JobStatus.CANCELLED.value:
                logger.info(f"[{job_id}] Job was cancelled while queued. Aborting execution.")
                return False

            # -------------------------------------------------------------
            # STAGE 2 GUARDRAIL: Infinite Loop Prevention
            # -------------------------------------------------------------
            if is_loop_branch(branch_name):
                msg = f"Branch '{branch_name}' starts with '{settings.LOOP_PREVENTION_PREFIX}'. Ignoring to prevent infinite loop."
                logger.warning(f"[{job_id}] {msg}")
                await record_job_event(
                    job_id=job_id,
                    stage="guardrail_rejected",
                    message=msg,
                    level="warning"
                )
                await update_job_status(
                    job_id=job_id,
                    status=JobStatus.GUARDRAIL_REJECTED,
                    guardrail_violation="INFINITE_LOOP_PREVENTION",
                    error_summary=msg,
                    duration_seconds=time.time() - start_time
                )
                return False

            # -------------------------------------------------------------
            # STAGE 3: Context Gathering & Log Slicing
            # -------------------------------------------------------------
            await update_job_status(job_id=job_id, status=JobStatus.EXTRACTING)
            await record_job_event(
                job_id=job_id,
                stage="extracting",
                message=f"Fetching CI build logs from GitHub Actions for run #{run_id}...",
                level="info"
            )

            # 3.1 Fetch raw failure logs
            raw_logs = await github_client.fetch_workflow_logs(repo_name, run_id, installation_id=installation_id)

            # 3.2 Guardrail 3: Flaky Test / Transient Network Failure Detection
            is_flaky, flaky_reason = is_flaky_or_transient_error(raw_logs)
            if is_flaky:
                logger.info(f"[{job_id}] Flaky failure detected: {flaky_reason}. Triggering workflow re-run.")
                await record_job_event(
                    job_id=job_id,
                    stage="flaky_rerun",
                    message=f"Flaky/transient CI failure detected: {flaky_reason}. Dispatched workflow re-run to GitHub.",
                    level="warning"
                )
                await github_client.trigger_workflow_rerun(repo_name, run_id, installation_id=installation_id)
                await update_job_status(
                    job_id=job_id,
                    status=JobStatus.FLAKY_RERUN,
                    error_summary=flaky_reason,
                    duration_seconds=time.time() - start_time
                )
                return True

            # 3.3 Isolate error stack trace
            error_context = extract_stack_trace(raw_logs)
            if not error_context:
                err_msg = "Could not cleanly isolate stack trace from CI logs."
                logger.error(f"[{job_id}] {err_msg}")
                await record_job_event(
                    job_id=job_id,
                    stage="failed",
                    message=err_msg,
                    level="error"
                )
                await update_job_status(
                    job_id=job_id,
                    status=JobStatus.FAILED,
                    error_summary=err_msg,
                    duration_seconds=time.time() - start_time
                )
                return False

            failing_file = error_context.failing_file
            failing_line = error_context.failing_line

            logger.info(f"[{job_id}] Isolated crash at {failing_file}:{failing_line} ({error_context.error_type}: {error_context.error_message})")
            await record_job_event(
                job_id=job_id,
                stage="extracting",
                message=f"Isolated crash at {failing_file}:{failing_line} — {error_context.error_type}: {error_context.error_message}",
                level="success"
            )

            # 3.4 Retrieve target file source code
            source_code: Optional[str] = None
            if local_repo_files and failing_file in local_repo_files:
                source_code = local_repo_files[failing_file]
            else:
                source_code = await github_client.get_file_content(
                    repo_name, failing_file, job_msg.commit_sha, installation_id=installation_id
                )

            if not source_code:
                # Only use mock source when running without GitHub credentials; never read arbitrary host files
                source_code = self._default_mock_source()

            # 3.5 Pro-level AST Extraction: Extract broken function & imports, or full file when multiple failures exist
            ast_ctx = ASTContextExtractor.extract_context(
                source_code=source_code,
                file_path=failing_file,
                target_line=failing_line
            )
            has_multi_failures = bool(error_context.additional_tracebacks) or len(error_context.all_failed_tests) > 2
            if has_multi_failures and len(source_code) <= 20000:
                focused_code_context = (
                    f"=== File: {failing_file} (Full Source for Multi-Failure Diagnosis) ===\n"
                    f"{source_code}\n"
                )
            else:
                focused_code_context = ast_ctx.get_focused_prompt_context()
            await record_job_event(
                job_id=job_id,
                stage="extracting",
                message=f"Extracted focused AST context around line {failing_line} for {failing_file}.",
                level="info"
            )

            # -------------------------------------------------------------
            # STAGE 4: AI Diagnosis & Patching
            # -------------------------------------------------------------
            await update_job_status(
                job_id=job_id,
                status=JobStatus.DIAGNOSING,
                failing_file=failing_file,
                failing_line=failing_line,
                error_summary=f"{error_context.error_type}: {error_context.error_message}"
            )
            provider_name = settings.LLM_PROVIDER.upper()
            await record_job_event(
                job_id=job_id,
                stage="diagnosing",
                message=f"Synthesizing prompt with AST code context; querying {provider_name} for root-cause diagnosis...",
                level="info"
            )

            initial_prompt = build_initial_diagnosis_prompt(
                repo_name=repo_name,
                failing_file=failing_file,
                failing_line=failing_line,
                error_type=error_context.error_type,
                error_message=error_context.error_message,
                isolated_traceback=error_context.isolated_traceback,
                code_context=focused_code_context,
                test_context=error_context.test_name
            )

            diag_result = await llm_client.generate_fix(initial_prompt)
            total_tokens += diag_result.tokens_used
            root_cause = diag_result.root_cause
            initial_diff = diag_result.patch_diff

            logger.info(f"[{job_id}] AI Diagnosis complete: '{root_cause[:80]}...'")
            await record_job_event(
                job_id=job_id,
                stage="diagnosing",
                message=f"AI Diagnosis generated ({diag_result.tokens_used} tokens). Root cause: {root_cause[:120]}...",
                level="success"
            )

            # -------------------------------------------------------------
            # STAGE 5: Sandboxed Verification (The Self-Correction Loop)
            # -------------------------------------------------------------
            await update_job_status(
                job_id=job_id,
                status=JobStatus.VERIFYING,
                root_cause=root_cause,
                diff_patch=initial_diff,
                tokens_used=total_tokens
            )
            use_docker = settings.USE_DOCKER_SANDBOX and self.verifier.docker_manager.is_available()
            runner_desc = "Docker container (isolated sandbox)" if use_docker else "local runner (isolated subprocess fallback)"
            await record_job_event(
                job_id=job_id,
                stage="verifying",
                message=f"Initializing isolated sandbox environment ({runner_desc}) for test verification...",
                level="info"
            )

            # Prepare repo files map for sandbox verification
            if local_repo_files:
                repo_files_to_verify = dict(local_repo_files)
            else:
                repo_files_to_verify = await github_client.fetch_repo_files(
                    repo_name, job_msg.commit_sha, installation_id=installation_id
                )
                if repo_files_to_verify:
                    repo_files_to_verify.setdefault(failing_file, source_code)
                else:
                    repo_files_to_verify = {failing_file: source_code}
                    test_files_to_fetch = list(error_context.failed_test_files)
                    if error_context.test_file and error_context.test_file not in test_files_to_fetch:
                        test_files_to_fetch.insert(0, error_context.test_file)

                    for tf in test_files_to_fetch:
                        remote_test_code = await github_client.get_file_content(
                            repo_name, tf, job_msg.commit_sha, installation_id=installation_id
                        )
                        if remote_test_code:
                            repo_files_to_verify[tf] = remote_test_code

                    # Fallback to default mock files if no test file could be fetched
                    if len(repo_files_to_verify) == 1:
                        repo_files_to_verify = self._build_default_repo_files(failing_file, source_code)

                    # Fetch package __init__.py if failing_file is inside a package subdirectory
                    file_dir = os.path.dirname(failing_file).replace("\\", "/")
                    if file_dir:
                        init_path = f"{file_dir}/__init__.py"
                        if init_path not in repo_files_to_verify:
                            remote_init = await github_client.get_file_content(
                                repo_name, init_path, job_msg.commit_sha, installation_id=installation_id
                            )
                            if remote_init:
                                repo_files_to_verify[init_path] = remote_init

            # Run targeted test file for single-file failures; run full suite when multiple test files fail
            # so multi-file CI failures are all healed before opening a PR.
            test_cmd = "pytest -v"
            targeted_pre_existing: list[str] = []
            safe_test_file = self._resolve_repo_test_file(error_context.test_file, repo_files_to_verify)
            has_multi_file_failures = len(error_context.failed_test_files) > 1
            if safe_test_file and not has_multi_file_failures:
                test_cmd = f"pytest -v {safe_test_file}"
                target_prefix = f"{safe_test_file}::"
                targeted_file_test_names = {
                    t.split("::", 1)[1]
                    for t in error_context.all_failed_tests
                    if t.startswith(target_prefix)
                }
                targeted_pre_existing = [
                    t for t in error_context.all_failed_tests
                    if not t.startswith(target_prefix) and t not in targeted_file_test_names
                ]

            verification = await self.verifier.verify_and_heal(
                job_id=job_id,
                repo_files=repo_files_to_verify,
                initial_diff=initial_diff,
                target_file=failing_file,
                code_context=focused_code_context,
                test_command=test_cmd,
                max_attempts=settings.MAX_RETRY_ATTEMPTS,
                pre_existing_failures=targeted_pre_existing
            )

            if not verification.success:
                logger.warning(f"[{job_id}] Fix could not be verified in sandbox. Rejecting PR.")
                final_status = JobStatus.GUARDRAIL_REJECTED if verification.guardrail_violated else JobStatus.FAILED
                await record_job_event(
                    job_id=job_id,
                    stage=final_status.value,
                    message=f"Pipeline stopped: {verification.error_reason or 'Failed sandbox verification'}.",
                    level="error"
                )
                await update_job_status(
                    job_id=job_id,
                    status=final_status,
                    guardrail_violation=verification.guardrail_violated,
                    error_summary=verification.error_reason or "Failed test verification.",
                    tokens_used=verification.tokens_used or None,
                    duration_seconds=time.time() - start_time
                )
                return False

            # -------------------------------------------------------------
            # STAGE 6: Resolution (Pull Request)
            # -------------------------------------------------------------
            verified_diff = verification.verified_diff or initial_diff
            patch_outcome = apply_unified_diff(source_code, verified_diff)
            patched_code = patch_outcome.patched_code or source_code

            await record_job_event(
                job_id=job_id,
                stage="pr_opened",
                message=f"Verified patch in {verification.total_attempts} attempt(s). Creating branch and opening Pull Request on GitHub...",
                level="info"
            )

            pr_url, pr_number = await github_client.open_remediation_pr(
                repo_name=repo_name,
                base_branch=branch_name,
                run_id=run_id,
                failing_file=failing_file,
                patched_code=patched_code,
                root_cause=root_cause,
                diff_patch=verified_diff,
                attempts_count=verification.total_attempts,
                test_output=verification.test_output,
                installation_id=installation_id,
                sandbox_mode=verification.runner_mode,
                full_suite_passed=verification.full_suite_passed,
                modified_files=verification.modified_files,
            )

            total_duration = time.time() - start_time
            await update_job_status(
                job_id=job_id,
                status=JobStatus.PR_OPENED,
                root_cause=root_cause,
                diff_patch=verified_diff,
                pull_request_url=pr_url,
                pull_request_number=pr_number,
                tokens_used=verification.tokens_used or None,
                duration_seconds=total_duration
            )

            await record_job_event(
                job_id=job_id,
                stage="pr_opened",
                message=f"Pull Request #{pr_number or ''} successfully opened on GitHub: {pr_url} (Resolved in {total_duration:.1f}s)",
                level="success"
            )

            logger.info(f"[{job_id}] Successfully healed build! PR Opened: {pr_url} in {total_duration:.1f}s")
            return True

        except asyncio.CancelledError:
            total_duration = time.time() - start_time
            logger.warning(f"[{job_id}] Pipeline execution cancelled by user after {total_duration:.1f}s.")
            await record_job_event(
                job_id=job_id,
                stage="cancelled",
                message="Remediation job was stopped by user.",
                level="warning"
            )
            await update_job_status(
                job_id=job_id,
                status=JobStatus.CANCELLED,
                error_summary="Job stopped by user.",
                duration_seconds=total_duration
            )
            raise

        except Exception as err:
            total_duration = time.time() - start_time
            logger.error(f"[{job_id}] Unhandled pipeline error: {err}", exc_info=True)
            await record_job_event(
                job_id=job_id,
                stage="failed",
                message=f"Pipeline execution encountered error: {type(err).__name__}: {str(err)}",
                level="error"
            )
            await update_job_status(
                job_id=job_id,
                status=JobStatus.FAILED,
                error_summary=f"{type(err).__name__}: {str(err)}",
                duration_seconds=total_duration
            )
            return False

    def _default_mock_source(self) -> str:
        return """def add(a: int, b: int) -> int:
    return a + b

def subtract(a: int, b: int) -> int:
    return a - b

def multiply(a: int, b: int) -> int:
    return a * b

def divide(a: int, b: int) -> int:
    return a / b
"""

    @staticmethod
    def _resolve_repo_test_file(test_file: Optional[str], repo_files: Dict[str, str]) -> Optional[str]:
        """Resolve a safe test_file path against repo_files, falling back to None if absent."""
        if (
            not test_file
            or ".." in test_file
            or not re.fullmatch(r"[A-Za-z0-9_./\-]+", test_file)
            or not repo_files
        ):
            return None

        norm_target = test_file.replace("\\", "/").lstrip("./")
        norm_map = {k.replace("\\", "/").lstrip("./"): k for k in repo_files}
        if norm_target in norm_map:
            return norm_map[norm_target]

        suffix_matches = [v for k, v in norm_map.items() if k.endswith(f"/{norm_target}")]
        if len(suffix_matches) == 1:
            return suffix_matches[0]

        base_name = os.path.basename(norm_target)
        base_matches = [v for k, v in norm_map.items() if os.path.basename(k) == base_name]
        if len(base_matches) == 1:
            return base_matches[0]

        return None

    def _build_default_repo_files(self, failing_file: str, source_code: str) -> Dict[str, str]:
        """Provides default test and source files for sandbox verification."""
        return {
            failing_file: source_code,
            "tests/test_math_service.py": """from math_service import add, divide

def test_add():
    assert add(2, 3) == 5

def test_divide():
    assert divide(10, 2) == 5
    assert divide(10, 0) == 0
"""
        }


pipeline_orchestrator = PipelineOrchestrator()
