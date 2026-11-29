"""
GitHub Webhook Handler: HMAC verification, event filtering,
and queuing of failed build jobs.
"""

import uuid
import time
import logging
from collections import OrderedDict
from typing import Dict, Any
from fastapi import APIRouter, Request, Header, HTTPException, status
from fastapi.responses import JSONResponse

from patchwork.config import settings
from patchwork.gateway.security import verify_github_signature
from patchwork.guardrails.rules import is_loop_branch
from patchwork.queue.broker import queue_broker, JobMessage
from patchwork.database import create_job_record

logger = logging.getLogger("patchwork.gateway.webhook")
router = APIRouter(prefix="/api/v1/webhook", tags=["Webhook"])

MAX_WEBHOOK_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB
_SEEN_DELIVERIES: OrderedDict[str, float] = OrderedDict()
_DELIVERY_TTL_SECONDS = 3600
_MAX_DELIVERY_CACHE = 5000


def _is_duplicate_delivery(delivery_id: str | None) -> bool:
    if not delivery_id:
        return False
    now = time.monotonic()
    while _SEEN_DELIVERIES:
        oldest_key, oldest_ts = next(iter(_SEEN_DELIVERIES.items()))
        if now - oldest_ts > _DELIVERY_TTL_SECONDS or len(_SEEN_DELIVERIES) >= _MAX_DELIVERY_CACHE:
            _SEEN_DELIVERIES.popitem(last=False)
        else:
            break
    if delivery_id in _SEEN_DELIVERIES:
        return True
    _SEEN_DELIVERIES[delivery_id] = now
    return False


@router.post("")
async def handle_github_webhook(
    request: Request,
    x_github_event: str = Header(..., alias="X-GitHub-Event"),
    x_hub_signature_256: str = Header(None, alias="X-Hub-Signature-256"),
    x_github_delivery: str = Header(None, alias="X-GitHub-Delivery"),
):
    """
    Receives GitHub webhook events.
    Verifies HMAC signature, filters for failed workflow_run.completed,
    enforces infinite loop guardrails, and drops the job into the queue.
    """
    raw_body = await request.body()
    if len(raw_body) > MAX_WEBHOOK_BODY_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Webhook payload exceeds maximum allowed size."
        )

    # 1. Always verify HMAC Signature (fails closed if secret is empty)
    if not verify_github_signature(raw_body, x_hub_signature_256, settings.GITHUB_WEBHOOK_SECRET):
        logger.warning("Rejected webhook delivery with missing or invalid HMAC signature.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid X-Hub-Signature-256 header."
        )

    # 1b. Replay protection via X-GitHub-Delivery
    if _is_duplicate_delivery(x_github_delivery):
        logger.info(f"Ignored duplicate webhook delivery '{x_github_delivery}'.")
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"status": "ignored", "reason": "Duplicate delivery."}
        )

    # 2. Handle ping event
    if x_github_event == "ping":
        logger.info("Received GitHub ping event. Connection verified.")
        return JSONResponse(status_code=status.HTTP_200_OK, content={"status": "pong"})

    # 3. Only handle workflow_run events
    if x_github_event != "workflow_run":
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"status": "ignored", "reason": f"Event '{x_github_event}' is not workflow_run."}
        )

    try:
        payload: Dict[str, Any] = await request.json()
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON body.")

    action = payload.get("action")
    workflow_run = payload.get("workflow_run") or {}
    conclusion = workflow_run.get("conclusion")

    # 4. Filter for action == "completed" and conclusion == "failure"
    if action != "completed":
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"status": "ignored", "reason": f"Action '{action}' is not completed."}
        )

    if conclusion not in ("failure", "timed_out"):
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"status": "ignored", "reason": f"Workflow run conclusion '{conclusion}' is not a failure."}
        )

    # Extract workflow parameters
    repo_info = payload.get("repository") or {}
    repo_name = repo_info.get("full_name") or "unknown/repo"
    head_branch = workflow_run.get("head_branch") or "main"
    head_sha = workflow_run.get("head_sha") or "HEAD"
    workflow_name = workflow_run.get("name") or "CI"
    run_id = workflow_run.get("id") or 0
    sender_login = (payload.get("sender") or {}).get("login")

    # -----------------------------------------------------------------
    # GUARDRAIL 2: Infinite Loop Prevention Check at Gateway Ingestion
    # -----------------------------------------------------------------
    if is_loop_branch(head_branch, sender_login):
        logger.warning(
            f"Ignored failed build on branch '{head_branch}' to prevent infinite self-triggering loop."
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "status": "ignored",
                "guardrail": "INFINITE_LOOP_PREVENTION",
                "reason": f"Branch '{head_branch}' starts with AI fix prefix."
            }
        )

    # 5. Create Job Record in Database
    job_id = f"job-{uuid.uuid4().hex[:12]}"
    installation_id = (payload.get("installation") or {}).get("id")
    await create_job_record(
        job_id=job_id,
        repo_name=repo_name,
        branch_name=head_branch,
        commit_sha=head_sha,
        workflow_name=workflow_name,
        run_id=run_id,
        installation_id=installation_id
    )

    # 6. Push job message into the asynchronous queue
    extra_data = {"installation_id": installation_id} if installation_id else {}

    job_message = JobMessage(
        job_id=job_id,
        repo_name=repo_name,
        branch_name=head_branch,
        commit_sha=head_sha,
        workflow_name=workflow_name,
        run_id=run_id,
        extra=extra_data
    )
    await queue_broker.enqueue(job_message)

    logger.info(f"Enqueued healing job {job_id} for {repo_name}@{head_branch} (Run #{run_id})")

    # 7. Respond immediately (HTTP 202 Accepted)
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={
            "status": "accepted",
            "job_id": job_id,
            "repo": repo_name,
            "branch": head_branch,
            "run_id": run_id
        }
    )
