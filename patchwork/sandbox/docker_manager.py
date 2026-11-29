"""
Docker Ephemeral Sandbox Manager.
Spins up disposable, resource-constrained, isolated containers to run tests.
"""

import os
import shlex
import shutil
import tempfile
import logging
from typing import Tuple, Optional
from pydantic import BaseModel

from patchwork.config import settings

logger = logging.getLogger("patchwork.sandbox.docker")


class ContainerExecutionResult(BaseModel):
    success: bool
    exit_code: int
    output: str
    timed_out: bool = False
    error: Optional[str] = None


class DockerSandboxManager:
    def __init__(self):
        self._client = None
        self._docker_available: Optional[bool] = None

    def is_available(self) -> bool:
        """Checks if Docker engine is reachable dynamically without locking into a negative cache."""
        try:
            import docker
            if self._client is None:
                self._client = docker.from_env()
            self._client.ping()
            if not self._docker_available:
                logger.info("Docker daemon is active and connected.")
            self._docker_available = True
            return True
        except Exception as e:
            if self._docker_available or self._docker_available is None:
                logger.warning(f"Docker daemon not reachable ({e}). Will use local runner fallback.")
            self._docker_available = False
            self._client = None
            return False

    def _image_has_pytest(self, image: str) -> bool:
        """Verifies that an image can actually execute pytest before using it."""
        container = None
        try:
            container = self._client.containers.create(
                image=image,
                command="python -m pytest --version",
                auto_remove=False
            )
            container.start()
            wait_result = container.wait(timeout=30)
            logs = container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
            return wait_result.get("StatusCode", 1) == 0 and "pytest" in logs
        except Exception as exc:
            logger.debug(f"Sandbox image '{image}' failed its pytest probe: {exc}")
            return False
        finally:
            if container:
                try:
                    container.remove(force=True)
                except Exception:
                    pass

    def _ensure_sandbox_image(self, image: str = "patchwork-sandbox:3.11") -> str:
        """Ensures that a sandbox image with pytest pre-installed is available."""
        from docker.errors import ImageNotFound

        try:
            self._client.images.get(image)
            if self._image_has_pytest(image):
                return image
            logger.warning(f"Sandbox image '{image}' is missing pytest; rebuilding it.")
            try:
                self._client.images.remove(image, force=True)
            except Exception as exc:
                logger.warning(f"Could not remove stale sandbox image '{image}': {exc}")
        except ImageNotFound:
            pass

        # Prepare the sandbox image from python:3.11-slim. Never fall back to a
        # bare image without pytest: that produces misleading "pytest: not found"
        # failures instead of a clean local-runner fallback.
        try:
            logger.info(f"Sandbox image '{image}' not found locally. Preparing base with pytest...")
            try:
                self._client.images.get("python:3.11-slim")
            except ImageNotFound:
                logger.info("Pulling base image 'python:3.11-slim'...")
                self._client.images.pull("python:3.11-slim")

            setup_container = self._client.containers.run(
                image="python:3.11-slim",
                command="pip install --no-cache-dir pytest pytest-asyncio",
                detach=True
            )
            try:
                wait_result = setup_container.wait(timeout=180)
                exit_code = wait_result.get("StatusCode", 1)
                setup_logs = setup_container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
                if exit_code != 0:
                    raise RuntimeError(f"pytest installation failed (exit {exit_code}): {setup_logs[-2000:]}")
                setup_container.commit(repository="patchwork-sandbox", tag="3.11")
            finally:
                setup_container.remove(force=True)

            if not self._image_has_pytest(image):
                raise RuntimeError(f"Sandbox image '{image}' did not pass the pytest availability check.")

            logger.info(f"Successfully prepared sandbox image '{image}'.")
            return image
        except Exception as e:
            logger.error(f"Failed to prepare sandbox image '{image}': {e}")
            raise RuntimeError(f"Could not prepare Docker sandbox image: {e}") from e

    def run_in_container(
        self,
        project_dir: str,
        test_command: str = "pytest -v",
        image: str = "patchwork-sandbox:3.11",
        timeout_seconds: Optional[int] = None
    ) -> ContainerExecutionResult:
        """
        Runs tests inside a disposable container with strict CPU, RAM, and network boundaries.
        Always destroys container after execution.
        """
        if timeout_seconds is None:
            timeout_seconds = settings.SANDBOX_TIMEOUT_SECONDS
        if not self.is_available():
            raise RuntimeError("Docker daemon is not available.")

        import docker
        from docker.errors import ContainerError, APIError, ImageNotFound

        container = None
        try:
            # Ensure base image is available
            actual_image = self._ensure_sandbox_image(image)

            # Prepare volume mount (mount project dir to /workspace inside container)
            abs_project_dir = os.path.abspath(project_dir)
            volumes = {
                abs_project_dir: {"bind": "/workspace", "mode": "rw"}
            }

            # Security and resource limits
            mem_limit = settings.SANDBOX_MEMORY_LIMIT
            cpu_quota = int(settings.SANDBOX_CPU_LIMIT * 100000)  # CFS quota
            cpu_period = 100000

            logger.info(f"Spinning up ephemeral container ({actual_image}) for project: {abs_project_dir}")

            # Pass argument vector directly without invoking a shell (prevents command injection)
            cmd = shlex.split(test_command)

            # Set PYTHONPATH so the workspace root is importable, and direct pytest cache to /tmp
            environment = {
                "PYTHONPATH": "/workspace",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTEST_ADDOPTS": "-o cache_dir=/tmp/pytest_cache",
            }

            container = self._client.containers.create(
                image=actual_image,
                command=cmd,
                volumes=volumes,
                working_dir="/workspace",
                environment=environment,
                user="65534:65534",
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                pids_limit=64,
                read_only=True,
                tmpfs={"/tmp": "rw,noexec,nosuid,size=64m"},
                mem_limit=mem_limit,
                cpu_quota=cpu_quota,
                cpu_period=cpu_period,
                network_disabled=settings.SANDBOX_NETWORK_DISABLED,
                auto_remove=False,
            )

            container.start()

            # Wait with timeout
            try:
                res = container.wait(timeout=timeout_seconds)
                exit_code = res.get("StatusCode", 1)
                logs = container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")

                return ContainerExecutionResult(
                    success=(exit_code == 0),
                    exit_code=exit_code,
                    output=logs,
                    timed_out=False
                )
            except Exception as wait_err:
                # Timeout triggered
                container.kill()
                return ContainerExecutionResult(
                    success=False,
                    exit_code=-1,
                    output=f"Test execution exceeded {timeout_seconds}-second safety timeout (Infinite Loop Prevention).",
                    timed_out=True,
                    error=str(wait_err)
                )

        except Exception as e:
            return ContainerExecutionResult(
                success=False,
                exit_code=1,
                output="",
                error=f"Container execution error: {e}"
            )
        finally:
            if container:
                try:
                    container.remove(force=True)
                    logger.info("Disposable container destroyed cleanly.")
                except Exception:
                    pass
