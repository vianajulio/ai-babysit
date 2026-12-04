"""Orquestração do quality gate para Pull Requests do Bitbucket Cloud."""
from pathlib import Path
import shutil
import uuid

from app.gates import git_diff, ratchet, result
from app.gates.models import CheckResult, GateStatus
from app.gates.orchestrator import _apply_ai_annotation, _run_checks
from app.gates.result import config_notes
from app.mcp.workspace import cleanup_worktree, make_worktree_dir
from app.providers import bitbucket
from app.storage import repositories
from app.workspaces import manager
from settings import settings


def extract_pr_branches(pr: dict) -> tuple[str, str, str, str]:
    """Extrai ``(source_branch, target_branch, source_hash, target_hash)`` do PR."""
    source = pr.get("source") or {}
    dest = pr.get("destination") or {}
    source_branch = ((source.get("branch") or {}).get("name") or "").strip()
    target_branch = ((dest.get("branch") or {}).get("name") or "").strip()
    source_hash = ((source.get("commit") or {}).get("hash") or "").strip()
    target_hash = ((dest.get("commit") or {}).get("hash") or "").strip()
    return source_branch, target_branch, source_hash, target_hash


def _prepare_local_worktree(repo_root: Path, source_branch: str, source_hash: str) -> tuple[Path, Path]:
    """Atualiza refs remotas sem tocar no checkout do usuário e abre worktree detached."""
    if source_branch:
        git_diff.run_git(["fetch", "origin", source_branch], repo_root, allow_failure=True)
    checkout_ref = source_hash or f"origin/{source_branch}"
    resolved = git_diff.resolve_commit(repo_root, checkout_ref)
    temp_root = make_worktree_dir("babysit-bb-pr-")
    worktree = temp_root / "repo"
    git_diff.run_git(["worktree", "add", "--detach", str(worktree), resolved], repo_root)
    return worktree, temp_root


async def run_bitbucket_quality_gate(
    pr_id: int,
    bitbucket_workspace: str = "",
    repo_slug: str = "",
    local_workspace: Path | None = None,
    post_comment: bool = False,
) -> dict:
    """Executa o quality gate completo em um PR do Bitbucket Cloud."""
    run_id = str(uuid.uuid4())
    ws, repo = bitbucket.resolve_repo_target(
        workspace=bitbucket_workspace,
        repo_slug=repo_slug,
        local_workspace=local_workspace,
    )
    pr = await bitbucket.get_pull_request(pr_id, workspace=ws, repo_slug=repo)
    source_branch, target_branch, source_hash, _ = extract_pr_branches(pr)
    changed_files, new_files = await bitbucket.get_pr_file_changes(
        pr_id, workspace=ws, repo_slug=repo
    )
    repository_key = f"{ws}/{repo}"

    checks: list[CheckResult] = []
    config: dict = {}
    notes: list[str] = []

    if local_workspace is not None:
        repo_root = Path(
            git_diff.run_git(["rev-parse", "--show-toplevel"], local_workspace).strip()
        ).resolve()
        worktree: Path | None = None
        temp_root: Path | None = None
        try:
            worktree, temp_root = _prepare_local_worktree(repo_root, source_branch, source_hash)
            if changed_files:
                checks = await _run_checks(worktree, changed_files, new_files=new_files)
            config = settings.load_quality_gate_config(worktree)
            notes = config_notes(worktree)
        finally:
            cleanup_worktree(repo_root, worktree, temp_root)
            if temp_root is not None:
                shutil.rmtree(temp_root, ignore_errors=True)
    else:
        cloned_ws: Path | None = None
        clone_url = bitbucket.get_clone_url(workspace=ws, repo_slug=repo)
        try:
            cloned_ws = await manager.prepare_workspace(run_id, clone_url, source_branch)
            if changed_files:
                checks = await _run_checks(cloned_ws, changed_files, new_files=new_files)
            config = settings.load_quality_gate_config(cloned_ws)
            notes = config_notes(cloned_ws)
        finally:
            if cloned_ws and settings.babysit_cleanup_after_run:
                manager.cleanup_workspace(cloned_ws)

    baseline = repositories.load_baseline(repository_key, target_branch) if target_branch else None
    checks = ratchet.apply(checks, baseline)
    checks = await _apply_ai_annotation(checks, config)

    gate_run = result.consolidate(
        run_id=run_id,
        pr_id=pr_id,
        checks=checks,
        repository=repository_key,
        source_branch=source_branch,
        target_branch=target_branch,
    ).model_copy(update={"notes": notes})

    current_metrics = ratchet.extract_metrics(checks)
    if target_branch and gate_run.status == GateStatus.passed and checks:
        merged = {**baseline, **current_metrics} if baseline else current_metrics
        repositories.save_baseline(repository_key, target_branch, merged)

    repositories.save_gate_run(gate_run)

    if post_comment:
        comment = result.build_pr_comment(gate_run)
        await bitbucket.post_comment(pr_id, comment, workspace=ws, repo_slug=repo)
        gate_run = gate_run.model_copy(update={"comment_posted": True})
        repositories.save_gate_run(gate_run)

    return gate_run.model_dump(mode="json")
