"""
Local Isolated Sandbox Runner.
Fallback when Docker daemon is not active. Executes tests in an isolated
subprocess with strict timeout enforcement.
"""

import os
import sys
import asyncio
import subprocess
import logging
from typing import Optional
from pydantic import BaseModel

from patchwork.config import settings

logger = logging.getLogger("patchwork.sandbox.local")


class LocalExecutionResult(BaseModel):
    success: bool
    exit_code: int
    output: str
    timed_out: bool = False
    error: Optional[str] = None


def _execute_subprocess(
    cmd: list,
    cwd: str,
    timeout_seconds: int
) -> LocalExecutionResult:
    """Executes test subprocess synchronously in a worker thread."""
    try:
        env = os.environ.copy()
        existing_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{cwd}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else cwd

        proc = subprocess.run(
            cmd,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=float(timeout_seconds),
            env=env
        )
        return LocalExecutionResult(
            success=(proc.returncode == 0),
            exit_code=proc.returncode,
            output=proc.stdout or "",
            timed_out=False
        )
    except subprocess.TimeoutExpired as e:
        output = (e.stdout or "") if isinstance(e.stdout, str) else (e.stdout.decode("utf-8", errors="replace") if e.stdout else "")
        return LocalExecutionResult(
            success=False,
            exit_code=-1,
            output=f"Test execution exceeded {timeout_seconds}-second safety timeout (Infinite Loop Prevention).\n{output}",
            timed_out=True
        )
    except Exception as e:
        return LocalExecutionResult(
            success=False,
            exit_code=1,
            output="",
            error=f"Local execution failed: {type(e).__name__}: {e}"
        )


async def run_local_test(
    project_dir: str,
    test_command: str = "pytest -v",
    timeout_seconds: int = settings.SANDBOX_TIMEOUT_SECONDS
) -> LocalExecutionResult:
    """
    Executes tests locally using current python/venv interpreter within the project directory.
    Runs in a worker thread to ensure compatibility across all asyncio event loop implementations
    (including Windows SelectorEventLoop under Uvicorn reload mode).
    """
    cmd_parts = test_command.split()
    if cmd_parts and cmd_parts[0] == "pytest":
        venv_scripts = os.path.dirname(sys.executable)
        venv_pytest = os.path.join(venv_scripts, "pytest.exe") if sys.platform == "win32" else os.path.join(venv_scripts, "pytest")
        if os.path.isfile(venv_pytest):
            full_command = [venv_pytest] + cmd_parts[1:]
        else:
            full_command = [sys.executable, "-m", "pytest"] + cmd_parts[1:]
    else:
        full_command = cmd_parts

    logger.info(f"Running isolated local tests in {project_dir}: {' '.join(full_command)}")

    return await asyncio.to_thread(
        _execute_subprocess,
        cmd=full_command,
        cwd=project_dir,
        timeout_seconds=timeout_seconds
    )

