# ---
# title: Human-Approved Video Renders with a Remote MCP Server
# description: Orchestrate a paid, asynchronous MCP video job with interactive approval, cached submissions, and durable polling.
# icon: video
# dependencies: ["prefect", "fastmcp"]
# keywords: ["mcp", "fastmcp", "oauth", "human-in-the-loop", "approval", "caching", "video", "durable-execution"]
# order: 8
# ---
#
# Remote MCP servers increasingly expose operations that are both **asynchronous** and
# **billable**: one call submits a cloud render, deducts credits immediately, and returns a
# generation ID that you poll for several minutes.
#
# That combination is hostile to naive retries. If a worker times out after the server
# accepted a submission, retrying the task can start, and charge for, a second render.
#
# This example combines Prefect's `pause_flow_run(wait_for_input=...)` with a cached
# submission task and free read-only polling to build a credit-safe pipeline against the
# official Kling AI remote MCP server:
#
# 1. Discover the account, balance, available models, and reusable elements with free tools.
# 2. Pause the flow so a human approves the prompt, aspect ratio, duration, and cost.
# 3. Submit the approved render exactly once through a cached task.
# 4. Poll the free `query_tasks` tool and publish links to the finished MP4s as artifacts.
#
# ## Setup
#
# ```bash
# uv add prefect fastmcp
# ```
#
# The Kling AI MCP server uses OAuth 2.1 with dynamic client registration and PKCE.
# `fastmcp` opens a browser on first connection and caches the token locally:
#
# ```python
# from fastmcp import Client
#
# async with Client("https://kling.ai/mcp/plugin", auth="oauth") as client:
#     print(await client.list_tools())
# ```
#
# On a remote worker, seed FastMCP's OAuth token storage before the flow runs; a worker
# cannot complete an interactive login. The example uses the Global endpoint
# (`https://kling.ai/mcp/plugin`, MCP Registry ID `io.github.klingai-dev/kling-ai`).

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Literal

from fastmcp import Client
from pydantic import BaseModel, Field

from prefect import flow, task
from prefect.artifacts import acreate_link_artifact, acreate_markdown_artifact
from prefect.cache_policies import INPUTS, RUN_ID
from prefect.flow_runs import pause_flow_run
from prefect.input import RunInput

KLING_MCP_URL = "https://kling.ai/mcp/plugin"
POLL_INTERVAL_SECONDS = 15
RENDER_TIMEOUT_SECONDS = 10 * 60
SUCCESS_STATUSES = {"succeed", "completed", "partial_completed"}
FAILED_STATUSES = {"failed", "error", "cancelled"}

# ## Model the render request
#
# Keep every parameter that affects the price or the output in one place. The human
# approver edits these values in the Prefect UI before any credits are spent.


class Storyboard(BaseModel):
    """A single video render request."""

    prompt: str = Field(description="Scene description sent to the video model")
    model: str = Field(
        default="kling-video-v4_0",
        description=(
            "A model listed by `who_am_i` under `availableModels.text_to_video`"
        ),
    )
    aspect_ratio: Literal["16:9", "9:16", "1:1"] = "16:9"
    duration_seconds: int = Field(default=10, ge=3, le=30)
    resolution: Literal["720p", "1080p"] = "1080p"


class StoryboardApproval(RunInput):
    """The form an operator fills out to resume the paused flow."""

    approve: bool = Field(
        default=False, description="Approve spending credits on this render?"
    )
    prompt: str = Field(
        description="Prompt to submit; edit it before approving if needed"
    )
    aspect_ratio: Literal["16:9", "9:16", "1:1"] = "16:9"
    duration_seconds: int = Field(default=10, ge=3, le=30)
    notes: str = Field(default="", description="Why was this approved or rejected?")


# ## Call the remote MCP server
#
# Each task opens its own short-lived client. That keeps the connection independent of
# the task runner and works the same way on a laptop and on a remote worker.


async def call_kling_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Call one tool on the Kling AI MCP server and return its structured result."""
    async with Client(KLING_MCP_URL, auth="oauth", timeout=120) as client:
        result = await client.call_tool(name, arguments)
    return result.data


# ## Read-only discovery
#
# `who_am_i`, `query_membership_and_credits`, and `element_list` are free. They are safe
# to retry, so this task can use Prefect's normal retry policy without spending credits.


@task(retries=3, retry_delay_seconds=5)
async def inspect_account() -> dict[str, Any]:
    """Collect the model catalog, credit balance, and saved elements."""
    return {
        "identity": await call_kling_tool("who_am_i", {}),
        "credits": await call_kling_tool("query_membership_and_credits", {}),
        "elements": await call_kling_tool("element_list", {}),
    }


# ## Submit exactly once
#
# The submission task is the only task that spends credits. Three details make it safe
# to re-run:
#
# - `cache_policy=INPUTS + RUN_ID` keys the cache on the approved storyboard and the
#   current flow run, so flow-run retries reuse the original `generationId`.
# - `persist_result=True` is required; a task cannot read a cached result that was never
#   written to result storage.
# - `retries=0` is deliberate. If a request times out after the server accepted it, a
#   blind retry could pay for a second generation. Let the flow fail and reconcile with
#   the free `query_tasks` tool first.
#
# For distributed workers, point result storage at a shared location (for example an S3
# or GCS block) so the cache is visible on every worker that might retry the flow.


@task(
    cache_policy=INPUTS + RUN_ID,
    persist_result=True,
    retries=0,
    log_prints=True,
)
async def submit_render(storyboard: Storyboard) -> dict[str, Any]:
    """Submit a paid render once per flow run."""
    arguments = [
        {"name": "prompt", "value": storyboard.prompt},
        {"name": "aspect_ratio", "value": storyboard.aspect_ratio},
        {"name": "duration", "value": str(storyboard.duration_seconds)},
        {"name": "resolution", "value": storyboard.resolution},
    ]
    print(f"submitting render with {storyboard.model}")
    return await call_kling_tool(
        "text_to_video",
        {"model": storyboard.model, "arguments": arguments},
    )


# To render from a source image or motion reference instead, call `image_to_video` or
# `motion_control` with the same envelope plus an `inputs` list, for example
# `{"name": "image", "inputType": "URL", "url": "https://..."}`.
#
# ## Poll until the render finishes
#
# `query_tasks` is free, so this task can retry transient network errors. It reads the
# generation ID produced by the cached submission task rather than submitting again.


@task(retries=3, retry_delay_seconds=10)
async def wait_for_render(generation_id: str) -> dict[str, Any]:
    """Poll the free `query_tasks` tool until the generation reaches a terminal state."""
    deadline = time.monotonic() + RENDER_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        result = await call_kling_tool("query_tasks", {"generationId": generation_id})
        status = str(result.get("status", "")).lower()
        if status in SUCCESS_STATUSES:
            return result
        if status in FAILED_STATUSES:
            raise RuntimeError(f"render {generation_id} ended with status {status}")
        print(f"render {generation_id} is {status or 'pending'}")
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
    raise TimeoutError(
        f"render {generation_id} did not finish within {RENDER_TIMEOUT_SECONDS}s"
    )


# ## The flow
#
# The flow pauses before the first paid call and only resumes when an operator submits
# the approval form. After the render completes, it publishes a Markdown summary and one
# link artifact per output video, all visible on the flow run page.


@flow(name="kling-mcp-video-render", log_prints=True)
async def kling_video_flow(storyboard: Storyboard) -> dict[str, Any]:
    """Approve, submit, poll, and publish a paid MCP video render."""
    account = await inspect_account()

    approval = await pause_flow_run(
        wait_for_input=StoryboardApproval.with_initial_data(
            description=(
                "Review the storyboard and remaining credits before spending them.\n\n"
                f"```json\n{json.dumps(account, indent=2, default=str)}\n```"
            ),
            prompt=storyboard.prompt,
            aspect_ratio=storyboard.aspect_ratio,
            duration_seconds=storyboard.duration_seconds,
        ),
        timeout=3600,
    )

    if not approval.approve:
        print(f"render rejected: {approval.notes}")
        return {"status": "rejected", "notes": approval.notes}

    approved = storyboard.model_copy(
        update={
            "prompt": approval.prompt,
            "aspect_ratio": approval.aspect_ratio,
            "duration_seconds": approval.duration_seconds,
        }
    )

    submission = await submit_render(approved)
    generation_id = submission["generationId"]
    print(f"submitted {generation_id}")

    result = await wait_for_render(generation_id)
    urls = [work["url"] for work in result.get("works", []) if work.get("url")]

    artifact_key = "kling-render-" + re.sub(r"[^a-z0-9-]", "-", generation_id.lower())
    await acreate_markdown_artifact(
        key=artifact_key,
        description=f"Kling render {generation_id}",
        markdown=(
            f"## Kling render `{generation_id}`\n\n"
            f"**Prompt:** {approved.prompt}\n\n"
            f"**Credits consumed:** {submission.get('creditsConsumed', 'unknown')}\n\n"
            + "\n".join(f"- [{url}]({url})" for url in urls)
        ),
    )
    for index, url in enumerate(urls, start=1):
        await acreate_link_artifact(
            link=url,
            link_text=f"Render {generation_id} ({index})",
            key=f"{artifact_key}-{index}",
        )

    return {
        "status": "completed",
        "generation_id": generation_id,
        "urls": urls,
        "credits_consumed": submission.get("creditsConsumed"),
    }


# ## Run it
#
# Start a Prefect server and run the flow, then open the UI and resume the paused run
# with the approval form:
#
# ```bash
# prefect server start
# python examples/kling_mcp_video_approval.py
# ```
#
# The first MCP call opens a browser window for OAuth. Approve the storyboard in the
# Prefect UI, and the flow submits the render, polls every 15 seconds, and publishes the
# resulting links. Retrying the flow run after a successful submission reuses the cached
# `generationId` instead of spending credits again; starting a new flow run submits a new
# render.

if __name__ == "__main__":
    kling_video_flow(
        Storyboard(
            prompt=(
                "A slow aerial shot over a misty pine forest at sunrise, "
                "cinematic lighting, volumetric fog"
            ),
            model="kling-video-v4_0",
            duration_seconds=10,
            resolution="1080p",
        )
    )
