"""
GitHub App Client and REST API Automation.
Handles GitHub App RS256 authentication, log downloading, workflow re-runs,
branch creation, commits, and Pull Request generation.
"""

import os
import io
import tarfile
import time
import base64
import logging
from typing import Optional, Dict, Any, Tuple, List
import httpx
import jwt

from patchwork.config import settings

logger = logging.getLogger("patchwork.github")


class GitHubClient:
    def __init__(self):
        self._app_id_override: Optional[str] = None
        self._private_key_override: Optional[str] = None
        self._token_override: Optional[str] = None

    @property
    def app_id(self) -> str:
        return settings.GITHUB_APP_ID if self._app_id_override is None else self._app_id_override

    @app_id.setter
    def app_id(self, value: str) -> None:
        self._app_id_override = value

    @property
    def private_key(self) -> str:
        return settings.GITHUB_PRIVATE_KEY if self._private_key_override is None else self._private_key_override

    @private_key.setter
    def private_key(self, value: str) -> None:
        self._private_key_override = value

    @property
    def token(self) -> str:
        return settings.GITHUB_TOKEN if self._token_override is None else self._token_override

    @token.setter
    def token(self, value: str) -> None:
        self._token_override = value

    def _generate_app_jwt(self) -> Optional[str]:
        """Generates RS256 JWT for GitHub App authentication."""
        if not self.app_id or not self.private_key:
            return None

        # If private_key is a file path, read file
        key_content = self.private_key
        if os.path.exists(self.private_key):
            with open(self.private_key, "r", encoding="utf-8") as f:
                key_content = f.read()

        key_content = key_content.strip()
        if not key_content.startswith("-----BEGIN"):
            key_content = f"-----BEGIN RSA PRIVATE KEY-----\n{key_content}\n-----END RSA PRIVATE KEY-----"

        now = int(time.time())
        payload = {
            "iat": now - 60,
            "exp": now + (10 * 60),  # 10 minutes
            "iss": self.app_id
        }

        try:
            return jwt.encode(payload, key_content, algorithm="RS256")
        except Exception as e:
            logger.error(f"Failed to sign GitHub App JWT: {e}")
            return None

    async def get_installation_token(self, installation_id: int) -> Optional[str]:
        """Exchanges App JWT for an installation access token."""
        app_jwt = self._generate_app_jwt()
        if not app_jwt:
            return self.token or None

        url = f"https://api.github.com/app/installations/{installation_id}/access_tokens"
        headers = {
            "Authorization": f"Bearer {app_jwt}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Stateless-S2S-Token": "true",
        }

        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(url, headers=headers)
            if resp.status_code == 201:
                return resp.json().get("token")
            logger.error(f"Failed to get installation token: {resp.text}")
            return None

    async def get_effective_token(self, installation_id: Optional[int] = None) -> Optional[str]:
        """Gets installation token if app credentials exist, otherwise falls back to static PAT."""
        if installation_id and self.app_id and self.private_key:
            token = await self.get_installation_token(installation_id)
            if token:
                return token
        return self.token or None

    async def fetch_workflow_logs(self, repo_name: str, run_id: int, installation_id: Optional[int] = None) -> str:
        """
        Fetches workflow execution log from GitHub API or returns simulated log.
        """
        token = await self.get_effective_token(installation_id)
        if not token:
            logger.info(f"No GitHub token configured. Returning mock failure log for {repo_name} run #{run_id}.")
            return self._get_mock_failure_log()

        url = f"https://api.github.com/repos/{repo_name}/actions/runs/{run_id}/logs"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json"
        }

        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as client:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    if resp.content.startswith(b"PK"):
                        import io
                        import zipfile
                        try:
                            zf = zipfile.ZipFile(io.BytesIO(resp.content))
                            logs_text = []
                            total_uncompressed = 0
                            max_uncompressed = 20 * 1024 * 1024  # 20 MiB zip-bomb guard
                            for info in sorted(zf.infolist(), key=lambda i: i.filename):
                                if info.filename.endswith(".txt"):
                                    if info.file_size > max_uncompressed or total_uncompressed + info.file_size > max_uncompressed:
                                        logger.warning("Truncated CI log zip extraction after reaching 20 MiB limit.")
                                        break
                                    chunk = zf.read(info.filename)
                                    total_uncompressed += len(chunk)
                                    logs_text.append(chunk.decode("utf-8", errors="replace"))
                            if logs_text:
                                return "\n".join(logs_text)
                        except Exception as e:
                            logger.error(f"Failed to decompress log archive: {e}")
                    return resp.text
                raise RuntimeError(f"GitHub workflow logs request failed (HTTP {resp.status_code}).")
        except Exception as e:
            logger.error(f"Error connecting to GitHub for workflow logs ({type(e).__name__}: {e}).")
            raise RuntimeError(f"Failed to fetch GitHub workflow logs ({type(e).__name__}): {e}") from e

    async def trigger_workflow_rerun(self, repo_name: str, run_id: int, installation_id: Optional[int] = None) -> bool:
        """
        Guardrail 3: Flaky Test Auto-Rerun.
        Calls POST /repos/{owner}/{repo}/actions/runs/{run_id}/rerun
        """
        token = await self.get_effective_token(installation_id)
        logger.info(f"Triggering workflow re-run for {repo_name} run #{run_id} (Flaky Test Guardrail)")
        if not token:
            return True  # Mock success

        url = f"https://api.github.com/repos/{repo_name}/actions/runs/{run_id}/rerun"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json"
        }

        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(url, headers=headers)
            return resp.status_code in (201, 202)

    async def get_file_content(self, repo_name: str, file_path: str, ref: str, installation_id: Optional[int] = None) -> Optional[str]:
        """Fetches raw content of a file at specific git ref/commit."""
        token = await self.get_effective_token(installation_id)
        if not token:
            return None

        url = f"https://api.github.com/repos/{repo_name}/contents/{file_path}?ref={ref}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json"
        }

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    content_b64 = data.get("content", "")
                    return base64.b64decode(content_b64).decode("utf-8")
        except Exception as e:
            logger.warning(f"Error fetching file content '{file_path}' from GitHub: {e}")
        return None

    async def fetch_repo_files(
        self,
        repo_name: str,
        ref: str,
        installation_id: Optional[int] = None,
        max_total_bytes: int = 20 * 1024 * 1024,
        max_file_bytes: int = 512 * 1024,
    ) -> Dict[str, str]:
        """Download repository text files at a given git ref in a single tarball request."""
        token = await self.get_effective_token(installation_id)
        if not token:
            return {}

        url = f"https://api.github.com/repos/{repo_name}/tarball/{ref}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        }
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as client:
                resp = await client.get(url, headers=headers)
                if resp.status_code != 200:
                    logger.warning("Failed to fetch repo tarball for %s (HTTP %d)", repo_name, resp.status_code)
                    return {}
                return self._extract_repo_tarball(
                    resp.content,
                    max_total_bytes=max_total_bytes,
                    max_file_bytes=max_file_bytes,
                )
        except Exception as e:
            logger.warning(f"Error fetching repo tarball for '{repo_name}': {e}")
            return {}

    @staticmethod
    def _extract_repo_tarball(
        raw_tar_gz: bytes,
        max_total_bytes: int = 20 * 1024 * 1024,
        max_file_bytes: int = 512 * 1024,
    ) -> Dict[str, str]:
        """Safely extract text files from a GitHub tarball without symlinks or path traversal."""
        files: Dict[str, str] = {}
        total_bytes = 0
        with tarfile.open(fileobj=io.BytesIO(raw_tar_gz), mode="r:gz") as tf:
            for member in tf.getmembers():
                if not member.isfile() or member.issym() or member.islnk():
                    continue
                if member.size <= 0 or member.size > max_file_bytes:
                    continue
                if total_bytes + member.size > max_total_bytes:
                    logger.warning("Truncated repo tarball extraction at %d bytes limit.", max_total_bytes)
                    break

                # Strip GitHub's top-level '<owner>-<repo>-<sha>/' directory
                parts = member.name.replace("\\", "/").lstrip("./").split("/", 1)
                if len(parts) < 2 or not parts[1]:
                    continue
                rel_path = parts[1]
                if rel_path.startswith("/") or ".." in rel_path.split("/"):
                    continue

                extracted = tf.extractfile(member)
                if not extracted:
                    continue
                raw = extracted.read(max_file_bytes + 1)
                if len(raw) > max_file_bytes or b"\x00" in raw:
                    continue
                total_bytes += len(raw)
                files[rel_path] = raw.decode("utf-8", errors="replace")
        return files

    async def open_remediation_pr(
        self,
        repo_name: str,
        base_branch: str,
        run_id: int,
        failing_file: str,
        patched_code: str,
        root_cause: str,
        diff_patch: str,
        attempts_count: int,
        test_output: str,
        installation_id: Optional[int] = None,
        sandbox_mode: str = "Ephemeral Sandbox",
        full_suite_passed: bool = True,
        modified_files: Optional[Dict[str, str]] = None,
    ) -> Tuple[str, int]:
        """
        Creates branch ai-fix/run-{run_id}, commits patched code, and opens a Pull Request.
        Returns (pr_url, pr_number).
        """
        fix_branch = f"{settings.LOOP_PREVENTION_PREFIX}run-{run_id}"
        pr_title = f"[Patchwork] Fix CI failure in {failing_file} (Run #{run_id})"
        verification_note = (
            f"Passed full pytest suite inside {sandbox_mode}."
            if full_suite_passed
            else f"Passed targeted pytest suite inside {sandbox_mode} (unrelated pre-existing failures in other files unchanged)."
        )
        output_excerpt = test_output[-1500:] if len(test_output) > 1500 else test_output

        pr_body = f"""## 🩹 Patchwork Autonomous CI Healing Report

**Status:** ✅ Verified in {sandbox_mode}
**Failed Workflow Run:** `#{run_id}`
**Target File:** `{failing_file}`
**Self-Correction Attempts:** `{attempts_count}/{settings.MAX_RETRY_ATTEMPTS}`

---

### 🔍 Root Cause Analysis
{root_cause}

---

### 🛡️ Guardrail Compliance
- [x] **Never Touch Tests:** Verified no modifications to test suites or CI workflows.
- [x] **Infinite Loop Prevention:** Targeted against branch `{base_branch}`; branch tagged `{fix_branch}`.
- [x] **Diff Size Limiter:** Verified patch is surgical (< {settings.MAX_DIFF_LINES} lines altered).
- [x] **Sandboxed Verification:** {verification_note}

---

### 📝 Verified Patch
```diff
{diff_patch}
```

---

### 🧪 Sandbox Verification Output Proof
```text
{output_excerpt}
```

*Automated by Patchwork Autonomous CI Self-Healing Engine.*
"""

        token = await self.get_effective_token(installation_id)
        if not token:
            mock_pr_num = run_id % 1000 or 42
            mock_url = f"https://github.com/{repo_name}/pull/{mock_pr_num}"
            logger.info(f"Simulated PR creation: {mock_url} on branch {fix_branch}")
            return mock_url, mock_pr_num

        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json"
        }

        async with httpx.AsyncClient(timeout=30.0) as client:
            # 1. Get base branch commit SHA
            ref_resp = await client.get(
                f"https://api.github.com/repos/{repo_name}/git/refs/heads/{base_branch}",
                headers=headers
            )
            if ref_resp.status_code != 200:
                logger.error("Failed to fetch ref for %s (HTTP %d)", base_branch, ref_resp.status_code)
                raise RuntimeError(f"Could not fetch ref for {base_branch} (HTTP {ref_resp.status_code})")

            base_sha = ref_resp.json()["object"]["sha"]

            # 2. Create new branch ai-fix/run-{run_id} (or update if it already exists)
            create_ref_resp = await client.post(
                f"https://api.github.com/repos/{repo_name}/git/refs",
                headers=headers,
                json={"ref": f"refs/heads/{fix_branch}", "sha": base_sha}
            )
            if create_ref_resp.status_code == 422:
                # Branch already exists (e.g. from a manual re-run); force-reset it to base_sha
                patch_ref_resp = await client.patch(
                    f"https://api.github.com/repos/{repo_name}/git/refs/heads/{fix_branch}",
                    headers=headers,
                    json={"sha": base_sha, "force": True}
                )
                if patch_ref_resp.status_code not in (200, 201):
                    logger.error("Failed updating branch %s (HTTP %d)", fix_branch, patch_ref_resp.status_code)
                    raise RuntimeError(f"Could not update existing branch {fix_branch} (HTTP {patch_ref_resp.status_code})")
            elif create_ref_resp.status_code not in (200, 201):
                logger.error("Failed creating branch %s (HTTP %d)", fix_branch, create_ref_resp.status_code)
                raise RuntimeError(f"Could not create branch {fix_branch} (HTTP {create_ref_resp.status_code})")

            # 3-4. Commit updated file(s)
            files_to_commit = modified_files if modified_files else {failing_file: patched_code}
            for commit_path, commit_content in files_to_commit.items():
                file_resp = await client.get(
                    f"https://api.github.com/repos/{repo_name}/contents/{commit_path}?ref={fix_branch}",
                    headers=headers
                )
                file_sha = file_resp.json().get("sha") if file_resp.status_code == 200 else None

                encoded_content = base64.b64encode(commit_content.encode("utf-8")).decode("utf-8")
                commit_payload = {
                    "message": f"fix({commit_path}): auto-patch bug from CI run #{run_id}",
                    "content": encoded_content,
                    "branch": fix_branch
                }
                if file_sha:
                    commit_payload["sha"] = file_sha

                put_resp = await client.put(
                    f"https://api.github.com/repos/{repo_name}/contents/{commit_path}",
                    headers=headers,
                    json=commit_payload
                )
                if put_resp.status_code not in (200, 201):
                    logger.error("Failed committing patch to %s (HTTP %d)", fix_branch, put_resp.status_code)
                    raise RuntimeError(f"Failed to commit patch to {fix_branch} (HTTP {put_resp.status_code})")

            # 5. Open Pull Request (or return existing open PR for this branch)
            pr_resp = await client.post(
                f"https://api.github.com/repos/{repo_name}/pulls",
                headers=headers,
                json={
                    "title": pr_title,
                    "body": pr_body,
                    "head": fix_branch,
                    "base": base_branch
                }
            )

            if pr_resp.status_code == 201:
                pr_data = pr_resp.json()
                return pr_data["html_url"], pr_data["number"]

            if pr_resp.status_code == 422:
                owner = repo_name.split("/")[0]
                existing_resp = await client.get(
                    f"https://api.github.com/repos/{repo_name}/pulls",
                    headers=headers,
                    params={"head": f"{owner}:{fix_branch}", "state": "open"}
                )
                if existing_resp.status_code == 200:
                    existing_prs = existing_resp.json()
                    if existing_prs:
                        pr_num = existing_prs[0]["number"]
                        pr_url = existing_prs[0]["html_url"]
                        await client.patch(
                            f"https://api.github.com/repos/{repo_name}/pulls/{pr_num}",
                            headers=headers,
                            json={"title": pr_title, "body": pr_body}
                        )
                        return pr_url, pr_num

            logger.error("Failed creating PR on %s (HTTP %d)", repo_name, pr_resp.status_code)
            raise RuntimeError(f"Failed to create PR (HTTP {pr_resp.status_code})")

    async def list_available_repositories(self) -> List[Dict[str, Any]]:
        """
        Discovers repositories accessible via GitHub App installations or Personal Access Token.
        Falls back to demo repositories if no credentials exist or in mock mode.
        """
        repos: List[Dict[str, Any]] = []
        app_jwt = self._generate_app_jwt()

        # 1. GitHub App Installations
        if app_jwt:
            try:
                headers = {
                    "Authorization": f"Bearer {app_jwt}",
                    "Accept": "application/vnd.github+json"
                }
                async with httpx.AsyncClient(timeout=30.0) as client:
                    inst_resp = await client.get("https://api.github.com/app/installations", headers=headers)
                    if inst_resp.status_code == 200:
                        installations = inst_resp.json()
                        for inst in installations:
                            inst_id = inst.get("id")
                            inst_token = await self.get_installation_token(inst_id)
                            if not inst_token:
                                continue
                            inst_headers = {
                                "Authorization": f"Bearer {inst_token}",
                                "Accept": "application/vnd.github+json"
                            }
                            repo_resp = await client.get(
                                "https://api.github.com/installation/repositories?per_page=100",
                                headers=inst_headers
                            )
                            if repo_resp.status_code == 200:
                                for r in repo_resp.json().get("repositories", []):
                                    repos.append({
                                        "full_name": r.get("full_name"),
                                        "default_branch": r.get("default_branch", "main"),
                                        "description": r.get("description") or "",
                                        "private": r.get("private", False),
                                        "installation_id": inst_id
                                    })
            except Exception as e:
                logger.warning(f"Error querying GitHub App installations: {e}")

        # 2. Personal Access Token (if no app or no repos found)
        if not repos and self.token:
            try:
                headers = {
                    "Authorization": f"Bearer {self.token}",
                    "Accept": "application/vnd.github+json"
                }
                async with httpx.AsyncClient(timeout=30.0) as client:
                    user_resp = await client.get(
                        "https://api.github.com/user/repos?per_page=100&sort=updated",
                        headers=headers
                    )
                    if user_resp.status_code == 200:
                        for r in user_resp.json():
                            repos.append({
                                "full_name": r.get("full_name"),
                                "default_branch": r.get("default_branch", "main"),
                                "description": r.get("description") or "",
                                "private": r.get("private", False),
                                "installation_id": None
                            })
            except Exception as e:
                logger.warning(f"Error querying GitHub user repos with PAT: {e}")

        # 3. Fallback mock repositories if no credentials or GitHub returned nothing
        if not repos:
            logger.info("Using simulated repositories for local development/demo mode.")
            return [
                {
                    "full_name": "demo-org/payment-service",
                    "default_branch": "main",
                    "description": "Core payment processing microservice",
                    "private": False,
                    "installation_id": None,
                },
                {
                    "full_name": "demo-org/auth-service",
                    "default_branch": "main",
                    "description": "Authentication and user token service",
                    "private": False,
                    "installation_id": None,
                },
            ]

        # Deduplicate by full_name
        seen = set()
        deduped = []
        for r in repos:
            if r["full_name"] and r["full_name"] not in seen:
                seen.add(r["full_name"])
                deduped.append(r)
        return deduped

    async def fetch_workflow_runs(
        self,
        repo_name: str,
        status: Optional[str] = None,
        per_page: int = 30,
        installation_id: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """
        Fetches workflow runs for a repository.
        Supports status filter ('failed', 'in_progress', 'all').
        """
        token = await self.get_effective_token(installation_id)
        if not token:
            return self._get_mock_workflow_runs(repo_name, status)

        url = f"https://api.github.com/repos/{repo_name}/actions/runs?per_page={per_page}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json"
        }

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    raw_runs = resp.json().get("workflow_runs", [])
                    parsed_runs = []
                    for r in raw_runs:
                        run_item = {
                            "id": r.get("id"),
                            "name": r.get("name") or "CI",
                            "head_branch": r.get("head_branch") or "main",
                            "head_sha": r.get("head_sha") or "HEAD",
                            "conclusion": r.get("conclusion"),
                            "status": r.get("status"),
                            "html_url": r.get("html_url") or f"https://github.com/{repo_name}/actions/runs/{r.get('id')}",
                            "run_number": r.get("run_number") or r.get("id"),
                            "event": r.get("event") or "push",
                            "created_at": r.get("created_at") or "",
                            "updated_at": r.get("updated_at") or "",
                            "actor": (r.get("actor") or {}).get("login", "developer"),
                            "commit_message": (r.get("head_commit") or {}).get("message", "Commit")
                        }
                        # Apply status filter
                        if status == "failed" and run_item["conclusion"] not in ("failure", "timed_out", "action_required"):
                            continue
                        if status == "in_progress" and run_item["status"] not in ("in_progress", "queued", "waiting"):
                            continue
                        parsed_runs.append(run_item)
                    return parsed_runs
                logger.warning(f"Failed to fetch workflow runs from GitHub ({resp.status_code}). Using mock runs.")
                return self._get_mock_workflow_runs(repo_name, status)
        except Exception as e:
            logger.warning(f"Error fetching workflow runs for {repo_name} ({e}). Using mock runs.")
            return self._get_mock_workflow_runs(repo_name, status)

    async def fetch_workflow_run(
        self,
        repo_name: str,
        run_id: int,
        installation_id: Optional[int] = None
    ) -> Optional[Dict[str, Any]]:
        """Fetches a specific workflow run by ID."""
        token = await self.get_effective_token(installation_id)
        if not token:
            for r in self._get_mock_workflow_runs(repo_name):
                if r["id"] == run_id:
                    return r
            return {
                "id": run_id,
                "name": "CI",
                "head_branch": "main",
                "head_sha": "a1b2c3d4e5f6",
                "conclusion": "failure",
                "status": "completed",
                "html_url": f"https://github.com/{repo_name}/actions/runs/{run_id}",
                "run_number": run_id,
                "event": "push",
                "created_at": "2026-11-19T10:00:00Z",
                "updated_at": "2026-11-19T10:05:00Z",
                "actor": "octocat",
                "commit_message": "fix: update math service",
            }

        url = f"https://api.github.com/repos/{repo_name}/actions/runs/{run_id}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json"
        }
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    r = resp.json()
                    return {
                        "id": r.get("id"),
                        "name": r.get("name") or "CI",
                        "head_branch": r.get("head_branch") or "main",
                        "head_sha": r.get("head_sha") or "HEAD",
                        "conclusion": r.get("conclusion"),
                        "status": r.get("status"),
                        "html_url": r.get("html_url") or f"https://github.com/{repo_name}/actions/runs/{run_id}",
                        "run_number": r.get("run_number") or run_id,
                        "event": r.get("event") or "push",
                        "created_at": r.get("created_at") or "",
                        "updated_at": r.get("updated_at") or "",
                        "actor": (r.get("actor") or {}).get("login", "developer"),
                        "commit_message": (r.get("head_commit") or {}).get("message", "Commit")
                    }
        except Exception as e:
            logger.warning(f"Error fetching workflow run #{run_id}: {e}")
        return None

    def _get_mock_workflow_runs(self, repo_name: str, status: Optional[str] = None) -> List[Dict[str, Any]]:
        """Simulated workflow runs for local testing and demo mode."""
        runs = [
            {
                "id": 9812401,
                "name": "Pytest Suite",
                "head_branch": "main",
                "head_sha": "a1b2c3d4e5f67890123456789abcdef012345678",
                "conclusion": "failure",
                "status": "completed",
                "html_url": f"https://github.com/{repo_name}/actions/runs/9812401",
                "run_number": 142,
                "event": "push",
                "created_at": "2026-11-19T09:42:00Z",
                "updated_at": "2026-11-19T09:44:12Z",
                "actor": "alex-dev",
                "commit_message": "refactor: optimize integer division in math service"
            },
            {
                "id": 9811890,
                "name": "Pytest Suite",
                "head_branch": "feature/billing-webhook",
                "head_sha": "f7e8d9c0b1a234567890abcdef0123456789abcd",
                "conclusion": "failure",
                "status": "completed",
                "html_url": f"https://github.com/{repo_name}/actions/runs/9811890",
                "run_number": 141,
                "event": "pull_request",
                "created_at": "2026-11-19T08:15:00Z",
                "updated_at": "2026-11-19T08:18:40Z",
                "actor": "sarah-qa",
                "commit_message": "test: add edge cases for subscription renewals"
            },
            {
                "id": 9809420,
                "name": "Lint & Security Scan",
                "head_branch": "main",
                "head_sha": "a1b2c3d4e5f67890123456789abcdef012345678",
                "conclusion": "success",
                "status": "completed",
                "html_url": f"https://github.com/{repo_name}/actions/runs/9809420",
                "run_number": 140,
                "event": "push",
                "created_at": "2026-11-19T07:30:00Z",
                "updated_at": "2026-11-19T07:32:15Z",
                "actor": "alex-dev",
                "commit_message": "refactor: optimize integer division in math service"
            },
            {
                "id": 9807100,
                "name": "Docker Build & Push",
                "head_branch": "main",
                "head_sha": "b2c3d4e5f6a17890123456789abcdef012345678",
                "conclusion": None,
                "status": "in_progress",
                "html_url": f"https://github.com/{repo_name}/actions/runs/9807100",
                "run_number": 139,
                "event": "push",
                "created_at": "2026-11-19T09:50:00Z",
                "updated_at": "2026-11-19T09:51:00Z",
                "actor": "deploy-bot",
                "commit_message": "chore: bump base container to python 3.11-slim"
            }
        ]

        if status == "failed":
            return [r for r in runs if r["conclusion"] in ("failure", "timed_out", "action_required")]
        elif status == "in_progress":
            return [r for r in runs if r["status"] in ("in_progress", "queued", "waiting")]
        return runs

    def _get_mock_failure_log(self) -> str:
        """Standard mock failure log with realistic pytest traceback."""
        return """
2026-03-20T10:15:20.1234567Z ##[group]Run pytest tests/
2026-03-20T10:15:22.4567890Z ==================================== FAILURES ====================================
2026-03-20T10:15:22.4567891Z __________________________________ test_divide ___________________________________
2026-03-20T10:15:22.4567892Z
2026-03-20T10:15:22.4567893Z     def test_divide():
2026-03-20T10:15:22.4567894Z >       assert divide(10, 0) == 0
2026-03-20T10:15:22.4567895Z
2026-03-20T10:15:22.4567896Z tests/test_math_service.py:12: 
2026-03-20T10:15:22.4567897Z _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ 
2026-03-20T10:15:22.4567898Z math_service.py:18: in divide
2026-03-20T10:15:22.4567899Z     return a / b
2026-03-20T10:15:22.4567900Z _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ 
2026-03-20T10:15:22.4567901Z
2026-03-20T10:15:22.4567902Z     def divide(a: int, b: int) -> int:
2026-03-20T10:15:22.4567903Z >       return a / b
2026-03-20T10:15:22.4567904Z E       ZeroDivisionError: division by zero
2026-03-20T10:15:22.4567905Z
2026-03-20T10:15:22.4567906Z math_service.py:18: ZeroDivisionError
2026-03-20T10:15:22.4567907Z =========================== short test summary info ============================
2026-03-20T10:15:22.4567908Z FAILED tests/test_math_service.py::test_divide - ZeroDivisionError: division by zero
2026-03-20T10:15:22.4567909Z ============================== 1 failed in 0.12s ===============================
2026-03-20T10:15:22.4567910Z ##[error]Process completed with exit code 1.
"""


github_client = GitHubClient()
