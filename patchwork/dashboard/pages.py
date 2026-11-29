"""
Server-rendered dashboard pages.

The app is split into focused views instead of one overcrowded dashboard:
Overview, Jobs, Job detail, Guardrails, and Settings.
"""

from __future__ import annotations

import math
import uuid
from typing import Dict, List, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from patchwork.auth import (
    SESSION_COOKIE,
    clear_auth_failures,
    is_rate_limited,
    record_auth_failure,
    set_reveal,
    verify_password,
)
from patchwork.config import settings
from patchwork.dashboard.templating import render_page, status_meta
from patchwork.database import (
    add_tracked_repository,
    cancel_job,
    create_job_record,
    get_job,
    get_jobs_by_run_ids,
    get_metrics_summary,
    get_repositories,
    get_status_counts,
    get_tracked_repository,
    list_jobs,
    list_tracked_repositories,
    remove_tracked_repository,
    rerun_job,
)
from patchwork.github.client import github_client
from patchwork.guardrails.flaky import FLAKY_PATTERNS
from patchwork.guardrails.rules import is_loop_branch
from patchwork.models import JobStatus
from patchwork.queue.broker import JobMessage, queue_broker
from patchwork.settings_store import save_form, settings_view
from patchwork.settings_store import webhook_url as public_webhook_url
from patchwork.smee_runner import get_smee_status

router = APIRouter(tags=["Dashboard UI"])

PER_PAGE = 25
ACTIVE_STATUS_VALUES = [
    JobStatus.QUEUED.value,
    JobStatus.EXTRACTING.value,
    JobStatus.DIAGNOSING.value,
    JobStatus.VERIFYING.value,
]

JOB_TABS = [
    {"key": "all", "label": "All", "statuses": None},
    {"key": "active", "label": "In progress", "statuses": ACTIVE_STATUS_VALUES},
    {"key": "opened", "label": "PR opened", "statuses": [JobStatus.PR_OPENED.value]},
    {"key": "guardrails", "label": "Guardrail blocked", "statuses": [JobStatus.GUARDRAIL_REJECTED.value]},
    {"key": "flaky", "label": "Flaky rerun", "statuses": [JobStatus.FLAKY_RERUN.value]},
    {"key": "failed", "label": "Failed", "statuses": [JobStatus.FAILED.value]},
]


def _jobs_url(
    status_key: str = "all",
    repo: Optional[str] = None,
    query: Optional[str] = None,
    page: Optional[int] = None,
) -> str:
    params: Dict[str, str] = {"status": status_key}
    if repo:
        params["repo"] = repo
    if query:
        params["q"] = query
    if page and page > 1:
        params["page"] = str(page)
    return "/jobs?" + urlencode(params)


def _build_tabs(
    counts: Dict[str, int],
    repo: Optional[str],
    query: Optional[str],
) -> List[Dict[str, object]]:
    tabs: List[Dict[str, object]] = []
    for tab in JOB_TABS:
        statuses = tab["statuses"]
        if statuses:
            count = sum(counts.get(status, 0) for status in statuses)
        else:
            count = sum(counts.values())
        tabs.append(
            {
                **tab,
                "count": count,
                "url": _jobs_url(tab["key"], repo, query),
            }
        )
    return tabs


def _guardrail_checks(job) -> List[Dict[str, object]]:
    violation = (job.guardrail_violation or "").upper()
    active = job.status in ACTIVE_STATUS_VALUES

    if job.status == JobStatus.PR_OPENED.value:
        sandbox_state = "ok"
        sandbox_detail = "Tests passed inside the sandbox."
    elif active:
        sandbox_state = "pending"
        sandbox_detail = "Running now."
    elif job.status == JobStatus.FLAKY_RERUN.value:
        sandbox_state = "skipped"
        sandbox_detail = "Transient failure was rerun, not patched."
    else:
        sandbox_state = "blocked"
        sandbox_detail = "No verified patch was produced."

    return [
        {
            "name": "Never touch tests",
            "state": "blocked" if violation == "NEVER_TOUCH_TESTS" else "ok",
            "detail": (
                "Attempted to edit a protected test or CI file."
                if violation == "NEVER_TOUCH_TESTS"
                else "Only source files are eligible for patching."
            ),
        },
        {
            "name": "Diff size limit",
            "state": "blocked" if violation == "DIFF_SIZE_EXCEEDED" else "ok",
            "detail": (
                f"Patch exceeded the {settings.MAX_DIFF_LINES}-line limit."
                if violation == "DIFF_SIZE_EXCEEDED"
                else f"Patches are capped at {settings.MAX_DIFF_LINES} altered lines."
            ),
        },
        {
            "name": "Infinite loop guard",
            "state": "blocked" if violation == "INFINITE_LOOP_PREVENTION" else "ok",
            "detail": (
                f"Branch was ignored because it starts with {settings.LOOP_PREVENTION_PREFIX}."
                if violation == "INFINITE_LOOP_PREVENTION"
                else "AI-created branches never re-trigger the pipeline."
            ),
        },
        {
            "name": "Sandbox verification",
            "state": sandbox_state,
            "detail": sandbox_detail,
        },
    ]


@router.get("/overview", response_class=HTMLResponse)
async def overview_page(request: Request):
    """Small overview: live stats, recent activity, and system health."""
    metrics = await get_metrics_summary()
    counts = await get_status_counts()

    return render_page(
        "overview.html",
        request,
        active="overview",
        metrics=metrics,
        recent_jobs=metrics.recent_jobs[:6],
        status_counts=counts,
        active_jobs=sum(counts.get(status, 0) for status in ACTIVE_STATUS_VALUES),
    )


@router.get("/actions", response_class=HTMLResponse)
async def actions_page(
    request: Request,
    repo: Optional[str] = None,
    status: str = "failed",
    q: Optional[str] = None,
    notice: Optional[str] = None,
    notice_type: str = "info",
):
    """Inspect GitHub Actions runs across tracked repositories and trigger on-demand fixes."""
    tracked_repos = await list_tracked_repositories()
    if not tracked_repos:
        # Seed from existing jobs if available
        existing_repos = await get_repositories()
        for r_name, _ in existing_repos:
            await add_tracked_repository(r_name)
        tracked_repos = await list_tracked_repositories()

    # Determine active repo
    active_repo = None
    if repo:
        matching = next((r for r in tracked_repos if r.repo_name == repo), None)
        if matching:
            active_repo = matching.repo_name
    if not active_repo and tracked_repos:
        active_repo = tracked_repos[0].repo_name

    # Normalize status filter (failed by default)
    active_status = status if status in ("failed", "all", "in_progress") else "failed"

    runs = []
    tabs = []
    jobs_by_run_id = {}

    if active_repo:
        tracked_rec = next((r for r in tracked_repos if r.repo_name == active_repo), None)
        installation_id = tracked_rec.installation_id if tracked_rec else None

        # Fetch all runs to compute counts
        all_runs = await github_client.fetch_workflow_runs(
            active_repo, status="all", per_page=40, installation_id=installation_id
        )

        failed_runs = [
            r for r in all_runs if r.get("conclusion") in ("failure", "timed_out", "action_required")
        ]
        in_progress_runs = [
            r for r in all_runs if r.get("status") in ("in_progress", "queued", "waiting")
        ]

        if active_status == "failed":
            runs = failed_runs
        elif active_status == "in_progress":
            runs = in_progress_runs
        else:
            runs = all_runs

        # Apply search query if present
        if q and q.strip():
            query_term = q.strip().lower()
            runs = [
                r for r in runs
                if query_term in (r.get("name") or "").lower()
                or query_term in (r.get("head_branch") or "").lower()
                or query_term in (r.get("head_sha") or "").lower()
                or query_term in (r.get("commit_message") or "").lower()
                or query_term in (r.get("actor") or "").lower()
            ]

        # Map any existing healing jobs
        run_ids = [r["id"] for r in runs if r.get("id")]
        jobs_by_run_id = await get_jobs_by_run_ids(run_ids)

        # Build tabs
        def _tab_url(tab_key: str) -> str:
            params = {"repo": active_repo, "status": tab_key}
            if q and q.strip():
                params["q"] = q.strip()
            return "/actions?" + urlencode(params)

        tabs = [
            {
                "key": "failed",
                "label": "Failed runs",
                "count": len(failed_runs),
                "url": _tab_url("failed"),
            },
            {
                "key": "all",
                "label": "All runs",
                "count": len(all_runs),
                "url": _tab_url("all"),
            },
            {
                "key": "in_progress",
                "label": "In progress",
                "count": len(in_progress_runs),
                "url": _tab_url("in_progress"),
            },
        ]

    status_labels = {
        "failed": "Failed workflow runs",
        "all": "All workflow runs",
        "in_progress": "In-progress workflow runs",
    }

    clear_url = "/actions?" + urlencode({"repo": active_repo, "status": active_status}) if active_repo else "/actions"

    return render_page(
        "actions.html",
        request,
        active="actions",
        tracked_repositories=tracked_repos,
        active_repo=active_repo,
        active_status=active_status,
        active_status_label=status_labels.get(active_status, "Workflow runs"),
        runs=runs,
        tabs=tabs,
        jobs_by_run_id=jobs_by_run_id,
        search_query=q or "",
        clear_url=clear_url,
        notice=notice,
        notice_type=notice_type,
    )


@router.post("/actions/repositories/add", response_class=RedirectResponse)
async def add_repository_action(request: Request):
    """Track a new repository for GitHub Actions inspection."""
    form = await request.form()
    repo_name = str(form.get("repo_name") or "").strip()

    # Normalize full GitHub URLs, .git extensions, and whitespace
    clean_repo = repo_name
    for prefix in ("https://github.com/", "http://github.com/", "github.com/", "git@github.com:"):
        if clean_repo.startswith(prefix):
            clean_repo = clean_repo[len(prefix):]
    clean_repo = clean_repo.strip().rstrip("/").removesuffix(".git")

    if not clean_repo or "/" not in clean_repo or clean_repo.count("/") != 1:
        return RedirectResponse(
            "/actions?notice=Invalid+repository+name.+Please+use+owner/repo+format.&notice_type=danger",
            status_code=303,
        )

    parts = clean_repo.split("/")
    if not parts[0].strip() or not parts[1].strip():
        return RedirectResponse(
            "/actions?notice=Invalid+repository+name.+Please+use+owner/repo+format.&notice_type=danger",
            status_code=303,
        )

    clean_repo = f"{parts[0].strip()}/{parts[1].strip()}"
    await add_tracked_repository(clean_repo)
    query = urlencode({"repo": clean_repo, "notice": f"Repository {clean_repo} tracked successfully.", "notice_type": "info"})
    return RedirectResponse(f"/actions?{query}", status_code=303)


@router.post("/actions/repositories/sync", response_class=RedirectResponse)
async def sync_repositories_action(request: Request):
    """Auto-sync all repositories accessible via the GitHub App or Token."""
    available = await github_client.list_available_repositories()
    for r in available:
        await add_tracked_repository(
            repo_name=r["full_name"],
            installation_id=r.get("installation_id"),
            default_branch=r.get("default_branch", "main"),
        )

    first_repo = available[0]["full_name"] if available else None
    if first_repo:
        query = urlencode({"repo": first_repo, "notice": f"Synced {len(available)} accessible repositories.", "notice_type": "info"})
        redirect_url = f"/actions?{query}"
    else:
        redirect_url = "/actions?notice=No+accessible+repositories+found.&notice_type=danger"
    return RedirectResponse(redirect_url, status_code=303)


@router.post("/actions/repositories/remove", response_class=RedirectResponse)
async def remove_repository_action(request: Request):
    """Untrack a repository from the Actions explorer."""
    form = await request.form()
    repo_name = str(form.get("repo_name") or "").strip()
    if repo_name:
        await remove_tracked_repository(repo_name)
    return RedirectResponse("/actions?notice=Repository+untracked.&notice_type=info", status_code=303)


@router.post("/actions/runs/{run_id}/heal", response_class=RedirectResponse)
async def trigger_run_healing_action(request: Request, run_id: int):
    """Trigger autonomous remediation on a failed GitHub Actions run."""
    form = await request.form()
    repo_name = str(form.get("repo_name") or "").strip()
    branch_name = str(form.get("branch_name") or "main").strip()
    commit_sha = str(form.get("commit_sha") or "HEAD").strip()
    workflow_name = str(form.get("workflow_name") or "CI").strip()

    if not repo_name:
        return RedirectResponse("/actions?notice=Missing+repository+name.&notice_type=danger", status_code=303)

    # Enforce infinite loop guardrail
    if is_loop_branch(branch_name):
        query = urlencode({
            "repo": repo_name,
            "notice": f"Cannot remediate AI-fix branch {branch_name} to prevent loops.",
            "notice_type": "danger",
        })
        return RedirectResponse(f"/actions?{query}", status_code=303)

    tracked = await get_tracked_repository(repo_name)
    installation_id = tracked.installation_id if tracked else None

    job_id = f"job-{uuid.uuid4().hex[:12]}"
    await create_job_record(
        job_id=job_id,
        repo_name=repo_name,
        branch_name=branch_name,
        commit_sha=commit_sha,
        workflow_name=workflow_name,
        run_id=run_id,
        installation_id=installation_id,
    )

    extra_data = {"installation_id": installation_id} if installation_id else {}
    job_message = JobMessage(
        job_id=job_id,
        repo_name=repo_name,
        branch_name=branch_name,
        commit_sha=commit_sha,
        workflow_name=workflow_name,
        run_id=run_id,
        extra=extra_data,
    )
    await queue_broker.enqueue(job_message)

    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.get("/jobs", response_class=HTMLResponse)
async def jobs_page(
    request: Request,
    status: str = "all",
    repo: Optional[str] = None,
    q: Optional[str] = None,
    page: int = 1,
):
    """Filterable, paginated remediation job list."""
    selected = next((tab for tab in JOB_TABS if tab["key"] == status), JOB_TABS[0])
    repo = (repo or "").strip() or None
    q = (q or "").strip() or None
    page = max(1, page)

    jobs, total = await list_jobs(
        statuses=selected["statuses"],
        repo=repo,
        search=q,
        limit=PER_PAGE,
        offset=(page - 1) * PER_PAGE,
    )
    counts = await get_status_counts()
    repositories = [
        {"name": name, "count": count} for name, count in await get_repositories()
    ]

    total_pages = max(1, math.ceil(total / PER_PAGE))
    if page > total_pages:
        page = total_pages
        jobs, total = await list_jobs(
            statuses=selected["statuses"],
            repo=repo,
            search=q,
            limit=PER_PAGE,
            offset=(page - 1) * PER_PAGE,
        )

    return render_page(
        "jobs.html",
        request,
        active="jobs",
        jobs=jobs,
        total=total,
        page=page,
        total_pages=total_pages,
        tabs=_build_tabs(counts, repo, q),
        selected_status=selected,
        repositories=repositories,
        selected_repo=repo,
        search_query=q,
        start_index=((page - 1) * PER_PAGE + 1) if total else 0,
        end_index=min(page * PER_PAGE, total),
        prev_url=_jobs_url(selected["key"], repo, q, page - 1) if page > 1 else None,
        next_url=_jobs_url(selected["key"], repo, q, page + 1) if page < total_pages else None,
        clear_url=_jobs_url(selected["key"]),
    )


def _pipeline_stages(job) -> List[Dict[str, object]]:
    order = ["queued", "extracting", "diagnosing", "verifying", "pr_opened"]
    status = job.status
    statuses = {s: "pending" for s in order}

    if status == JobStatus.QUEUED.value:
        statuses["queued"] = "active"
    elif status == JobStatus.EXTRACTING.value:
        statuses["queued"] = "completed"
        statuses["extracting"] = "active"
    elif status == JobStatus.DIAGNOSING.value:
        statuses["queued"] = "completed"
        statuses["extracting"] = "completed"
        statuses["diagnosing"] = "active"
    elif status == JobStatus.VERIFYING.value:
        statuses["queued"] = "completed"
        statuses["extracting"] = "completed"
        statuses["diagnosing"] = "completed"
        statuses["verifying"] = "active"
    elif status == JobStatus.PR_OPENED.value:
        for s in order:
            statuses[s] = "completed"
    elif status == JobStatus.FLAKY_RERUN.value:
        statuses["queued"] = "completed"
        statuses["extracting"] = "completed"
        statuses["diagnosing"] = "skipped"
        statuses["verifying"] = "skipped"
        statuses["pr_opened"] = "completed"
    elif status == JobStatus.GUARDRAIL_REJECTED.value:
        if (job.guardrail_violation or "") == "INFINITE_LOOP_PREVENTION":
            statuses["queued"] = "failed"
        else:
            statuses["queued"] = "completed"
            statuses["extracting"] = "completed"
            statuses["diagnosing"] = "completed"
            statuses["verifying"] = "failed"
    elif status == JobStatus.FAILED.value:
        if not job.failing_file:
            statuses["queued"] = "completed"
            statuses["extracting"] = "failed"
        elif not job.root_cause:
            statuses["queued"] = "completed"
            statuses["extracting"] = "completed"
            statuses["diagnosing"] = "failed"
        else:
            statuses["queued"] = "completed"
            statuses["extracting"] = "completed"
            statuses["diagnosing"] = "completed"
            statuses["verifying"] = "failed"
    elif status == JobStatus.CANCELLED.value:
        if not job.failing_file:
            statuses["queued"] = "failed"
        elif not job.root_cause:
            statuses["queued"] = "completed"
            statuses["extracting"] = "failed"
        elif job.attempts_count == 0:
            statuses["queued"] = "completed"
            statuses["extracting"] = "completed"
            statuses["diagnosing"] = "failed"
        else:
            statuses["queued"] = "completed"
            statuses["extracting"] = "completed"
            statuses["diagnosing"] = "completed"
            statuses["verifying"] = "failed"

    labels = {
        "queued": ("Ingestion", "Webhook & loop guard"),
        "extracting": ("Log Analysis", "CI logs & AST parsed"),
        "diagnosing": ("AI Diagnosis", "Root cause & diff"),
        "verifying": ("Sandbox Verify", "Test execution loop"),
        "pr_opened": ("PR Resolution", "Remediation opened"),
    }

    return [
        {
            "id": s,
            "title": labels[s][0],
            "description": labels[s][1],
            "state": statuses[s],
        }
        for s in order
    ]


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
async def job_detail_page(request: Request, job_id: str):
    """Inspect one remediation job: diagnosis, diff, and sandbox attempts."""
    job = await get_job(job_id)
    if not job:
        return render_page("not_found.html", request, active="jobs", status_code=404)

    meta = status_meta(job.status)
    return render_page(
        "job_detail.html",
        request,
        active="jobs",
        job=job,
        meta=meta,
        guardrail_checks=_guardrail_checks(job),
        pipeline_stages=_pipeline_stages(job),
    )


@router.post("/jobs/{job_id}/rerun", response_class=RedirectResponse)
async def rerun_job_page(request: Request, job_id: str):
    """Trigger a re-run of a remediation job from the HTML form."""
    await rerun_job(job_id)
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.post("/jobs/{job_id}/stop", response_class=RedirectResponse)
async def stop_job_page(request: Request, job_id: str):
    """Trigger cancellation of a running remediation job from the HTML form."""
    await cancel_job(job_id)
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.get("/guardrails", response_class=HTMLResponse)
async def guardrails_page(request: Request):
    """Explain and expose the real guardrail configuration and outcomes."""
    metrics = await get_metrics_summary()
    blocked_jobs, blocked_total = await list_jobs(
        statuses=[JobStatus.GUARDRAIL_REJECTED.value],
        limit=10,
    )

    return render_page(
        "guardrails.html",
        request,
        active="guardrails",
        metrics=metrics,
        protected_paths=settings.PROTECTED_PATHS,
        max_diff_lines=settings.MAX_DIFF_LINES,
        max_retry_attempts=settings.MAX_RETRY_ATTEMPTS,
        loop_prefix=settings.LOOP_PREVENTION_PREFIX,
        flaky_patterns=FLAKY_PATTERNS,
        blocked_jobs=blocked_jobs,
        blocked_total=blocked_total,
    )


def _settings_context(
    request: Request,
    form_values: Optional[Dict[str, str]] = None,
    errors: Optional[Dict[str, str]] = None,
    saved: bool = False,
    reveal_error: Optional[str] = None,
) -> Dict[str, object]:
    revealed = bool(getattr(request.state, "revealed", False))
    return {
        "groups": settings_view(form_values, errors, revealed=revealed),
        "webhook_url": public_webhook_url(request),
        "webhook_configured": bool(settings.PUBLIC_WEBHOOK_URL),
        "smee_status": get_smee_status(),
        "saved": saved,
        "revealed": revealed,
        "reveal_error": reveal_error,
        "reveal_notice": request.query_params.get("revealed") == "1",
        "hidden_notice": request.query_params.get("hidden") == "1",
        "errors": errors or {},
    }


@router.get("/guide", response_class=HTMLResponse)
async def guide_page(request: Request):
    """Complete, step-by-step documentation and setup walkthrough."""
    return render_page(
        "guide.html",
        request,
        active="guide",
        webhook_url=public_webhook_url(request),
        smee_status=get_smee_status(),
    )


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, saved: int = 0):
    """Edit integrations, provider credentials, sandbox limits, and guardrails."""
    return render_page(
        "settings.html",
        request,
        active="settings",
        **_settings_context(request, saved=bool(saved)),
    )


@router.post("/settings/reveal", response_class=HTMLResponse)
async def reveal_secrets(request: Request):
    """Reveal stored keys and tokens after confirming the account password."""
    form = await request.form()
    password = str(form.get("password") or "")
    user = getattr(request.state, "user", None)
    rate_key = f"reveal:{user.id if user else 'anon'}"

    if is_rate_limited(rate_key):
        return render_page(
            "settings.html",
            request,
            active="settings",
            status_code=429,
            **_settings_context(request, reveal_error="Too many incorrect password attempts. Try again later."),
        )

    if not user or not verify_password(password, user.password_hash):
        record_auth_failure(rate_key)
        return render_page(
            "settings.html",
            request,
            active="settings",
            status_code=401,
            **_settings_context(request, reveal_error="That password is not correct."),
        )

    clear_auth_failures(rate_key)
    await set_reveal(request.cookies.get(SESSION_COOKIE), True)
    return RedirectResponse("/settings?revealed=1", status_code=303)


@router.post("/settings/hide")
async def hide_secrets(request: Request):
    """End the temporary secret reveal window."""
    await set_reveal(request.cookies.get(SESSION_COOKIE), False)
    return RedirectResponse("/settings?hidden=1", status_code=303)


@router.get("/configuration")
async def legacy_configuration_page():
    """Redirect the old settings URL used by earlier builds."""
    return RedirectResponse("/settings", status_code=307)


@router.post("/settings", response_class=HTMLResponse)
async def save_settings(request: Request):
    """Persist one settings group and apply it to the running process."""
    form = await request.form()
    errors = await save_form(form)

    if errors:
        form_values = {
            key: str(value)
            for key, value in form.items()
            if key != "group" and not key.startswith("clear_")
        }
        return render_page(
            "settings.html",
            request,
            active="settings",
            status_code=400,
            **_settings_context(request, form_values=form_values, errors=errors),
        )

    return RedirectResponse("/settings?saved=1", status_code=303)
