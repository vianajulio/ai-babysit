"""Rotas HTTP FastAPI para Pull Requests do Bitbucket Cloud."""
from pathlib import Path

from fastapi import APIRouter, Query
from pydantic import BaseModel

from app.providers import bitbucket

router = APIRouter(prefix="/providers/bitbucket", tags=["bitbucket"])


class BitbucketPrSummary(BaseModel):
    id: int
    title: str
    author: str
    source_branch: str
    target_branch: str
    status: str
    url: str = ""


class GateRequest(BaseModel):
    workspace: str = ""
    repo_slug: str = ""
    local_workspace: str | None = None
    post_comment: bool = False


class CommentRequest(BaseModel):
    text: str
    workspace: str = ""
    repo_slug: str = ""


def format_pr_summary(pr: dict) -> dict:
    author = pr.get("author") or {}
    source = (pr.get("source") or {}).get("branch") or {}
    dest = (pr.get("destination") or {}).get("branch") or {}
    links = (pr.get("links") or {}).get("html") or {}
    return {
        "id": pr["id"],
        "title": pr.get("title", ""),
        "author": author.get("display_name") or author.get("nickname") or "",
        "source_branch": source.get("name", ""),
        "target_branch": dest.get("name", ""),
        "status": pr.get("state", ""),
        "url": links.get("href", ""),
    }


@router.get("/prs", response_model=list[BitbucketPrSummary])
async def list_prs(
    workspace: str = Query(default=""),
    repo_slug: str = Query(default=""),
    state: str = Query(default="OPEN"),
):
    prs = await bitbucket.list_pull_requests(
        workspace=workspace, repo_slug=repo_slug, state=state
    )
    return [BitbucketPrSummary(**format_pr_summary(pr)) for pr in prs]


@router.get("/prs/{pr_id}")
async def get_pr(
    pr_id: int,
    workspace: str = Query(default=""),
    repo_slug: str = Query(default=""),
):
    pr = await bitbucket.get_pull_request(pr_id, workspace=workspace, repo_slug=repo_slug)
    changed_files, new_files = await bitbucket.get_pr_file_changes(
        pr_id, workspace=workspace, repo_slug=repo_slug
    )
    summary = format_pr_summary(pr)
    summary["description"] = pr.get("description", "")
    summary["changed_files"] = changed_files
    summary["new_files"] = sorted(new_files)
    return summary


@router.post("/prs/{pr_id}/gate")
async def run_gate(pr_id: int, req: GateRequest | None = None):
    from app.gates.bitbucket_gate import run_bitbucket_quality_gate

    body = req or GateRequest()
    local_ws = Path(body.local_workspace).resolve() if body.local_workspace else None
    return await run_bitbucket_quality_gate(
        pr_id=pr_id,
        bitbucket_workspace=body.workspace,
        repo_slug=body.repo_slug,
        local_workspace=local_ws,
        post_comment=body.post_comment,
    )


@router.post("/prs/{pr_id}/comment")
async def post_comment(pr_id: int, req: CommentRequest):
    result = await bitbucket.post_comment(
        pr_id, req.text, workspace=req.workspace, repo_slug=req.repo_slug
    )
    return {"ok": True, "comment_id": result.get("id")}
