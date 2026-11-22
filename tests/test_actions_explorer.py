"""
Tests for Repository Tracking, GitHub Actions Explorer, and On-Demand Healing.
"""

import uuid
import pytest
from httpx import ASGITransport, AsyncClient

from patchwork.database import (
    init_db,
    add_tracked_repository,
    list_tracked_repositories,
    remove_tracked_repository,
    get_job,
    get_jobs_by_run_ids,
)
from patchwork.gateway.app import app
from patchwork.models import JobStatus


async def _client():
    await init_db()
    transport = ASGITransport(app=app)
    return AsyncClient(transport=transport, base_url="http://test")


@pytest.fixture
async def client():
    """A signed-in browser session using a throwaway account."""
    async with await _client() as browser:
        username = f"tester-{uuid.uuid4().hex[:8]}"
        response = await browser.post(
            "/register",
            data={
                "username": username,
                "email": f"{username}@example.com",
                "password": "Testpass123!",
                "confirm": "Testpass123!",
            },
        )
        assert response.status_code == 303
        yield browser


@pytest.mark.asyncio
async def test_tracked_repositories_crud():
    await init_db()
    repo_name = f"test-org/repo-{uuid.uuid4().hex[:6]}"

    # Add
    repo = await add_tracked_repository(repo_name, default_branch="main")
    assert repo.repo_name == repo_name
    assert repo.is_active is True

    # List
    repos = await list_tracked_repositories()
    assert any(r.repo_name == repo_name for r in repos)

    # Remove
    removed = await remove_tracked_repository(repo_name)
    assert removed is True
    repos_after = await list_tracked_repositories()
    assert not any(r.repo_name == repo_name for r in repos_after)


@pytest.mark.asyncio
async def test_actions_page_renders_with_primer_layout(client):
    # 1. Page renders successfully with Primer heading and actions
    response = await client.get("/actions")
    assert response.status_code == 200
    assert "GitHub Actions" in response.text
    assert "Track repository" in response.text

    # 2. When repository is tracked, UnderlineNav tabs and runs table render
    await add_tracked_repository("demo-org/payment-service")
    response_with_repo = await client.get("/actions?repo=demo-org/payment-service")
    assert response_with_repo.status_code == 200
    assert "Failed runs" in response_with_repo.text
    assert "Sync repositories" in response_with_repo.text
    assert "Run Job" in response_with_repo.text


@pytest.mark.asyncio
async def test_sync_repositories_discovers_repos(client):
    response = await client.post("/actions/repositories/sync", follow_redirects=True)
    assert response.status_code == 200
    assert "Synced" in response.text or "GitHub Actions" in response.text
    repos = await list_tracked_repositories()
    assert len(repos) > 0


@pytest.mark.asyncio
async def test_manual_add_and_remove_repository(client):
    test_repo = f"my-org/service-{uuid.uuid4().hex[:6]}"

    # Add repo
    add_resp = await client.post(
        "/actions/repositories/add",
        data={"repo_name": test_repo},
        follow_redirects=True
    )
    assert add_resp.status_code == 200
    assert test_repo in add_resp.text

    # Add repo with full GitHub URL and .git extension to test normalization
    normalized_repo = f"url-org/api-{uuid.uuid4().hex[:6]}"
    url_resp = await client.post(
        "/actions/repositories/add",
        data={"repo_name": f"https://github.com/{normalized_repo}.git"},
        follow_redirects=True
    )
    assert url_resp.status_code == 200
    assert normalized_repo in url_resp.text
    repos = await list_tracked_repositories()
    assert any(r.repo_name == normalized_repo for r in repos)

    # Remove repo
    remove_resp = await client.post(
        "/actions/repositories/remove",
        data={"repo_name": test_repo},
        follow_redirects=True
    )
    assert remove_resp.status_code == 200


@pytest.mark.asyncio
async def test_trigger_remediation_from_failed_run(client):
    test_repo = "demo-org/payment-service"
    await add_tracked_repository(test_repo)

    run_id = 9812401
    heal_resp = await client.post(
        f"/actions/runs/{run_id}/heal",
        data={
            "repo_name": test_repo,
            "branch_name": "main",
            "commit_sha": "a1b2c3d4e5f6",
            "workflow_name": "Pytest Suite"
        },
        follow_redirects=False
    )

    # Must redirect to the newly created job
    assert heal_resp.status_code == 303
    job_location = heal_resp.headers["location"]
    assert job_location.startswith("/jobs/job-")

    job_id = job_location.split("/")[-1]
    created_job = await get_job(job_id)
    assert created_job is not None
    assert created_job.repo_name == test_repo
    assert created_job.run_id == run_id
    assert created_job.status == JobStatus.QUEUED.value

    # Verify get_jobs_by_run_ids maps this run
    jobs_map = await get_jobs_by_run_ids([run_id])
    assert run_id in jobs_map
    assert jobs_map[run_id].id == job_id


@pytest.mark.asyncio
async def test_infinite_loop_guardrail_blocks_manual_trigger(client):
    test_repo = "demo-org/payment-service"
    heal_resp = await client.post(
        "/actions/runs/999999/heal",
        data={
            "repo_name": test_repo,
            "branch_name": "ai-fix/run-12345",
            "commit_sha": "abcdef123456",
            "workflow_name": "CI"
        },
        follow_redirects=False
    )

    # Must be redirected back to actions with warning, not to a new job
    assert heal_resp.status_code == 303
    assert heal_resp.headers["location"].startswith("/actions?")
    assert "prevent+loops" in heal_resp.headers["location"]
