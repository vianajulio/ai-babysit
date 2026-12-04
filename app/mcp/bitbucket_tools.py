"""Tools MCP para listar, planejar revisão e rodar gate em PRs do Bitbucket Cloud."""
import json
from pathlib import Path
from typing import Annotated

from app.gates.mcp_table import build_quality_gate_table
from app.mcp.review_tools import plan_pr_review
from app.mcp.runtime import ensure_db, mcp
from app.mcp.workspace import git
from app.storage import repositories


def _tool_err(exc: Exception) -> str:
    from app.providers.bitbucket import sanitize_secrets

    detail = getattr(exc, "detail", None) or str(exc)
    return json.dumps({"error": sanitize_secrets(str(detail))})


def _optional_local_ws(workspace: str) -> Path | None:
    if not workspace or not workspace.strip():
        return None
    candidate = Path(workspace).resolve()
    if not candidate.is_dir():
        raise ValueError(f"workspace não é um diretório: {workspace}")
    return candidate


def _summarize_pr(pr: dict) -> dict:
    author = pr.get("author") or {}
    source = pr.get("source") or {}
    dest = pr.get("destination") or {}
    links = (pr.get("links") or {}).get("html") or {}
    return {
        "id": pr.get("id"),
        "title": pr.get("title", ""),
        "description": pr.get("description", ""),
        "state": pr.get("state", ""),
        "author": author.get("display_name") or author.get("nickname") or "",
        "source_branch": ((source.get("branch") or {}).get("name") or ""),
        "source_commit": ((source.get("commit") or {}).get("hash") or ""),
        "target_branch": ((dest.get("branch") or {}).get("name") or ""),
        "target_commit": ((dest.get("commit") or {}).get("hash") or ""),
        "url": links.get("href", ""),
    }


def _resolve_fetched_ref(repo_root: Path, commit_hash: str, branch_name: str) -> str:
    if commit_hash:
        try:
            return git(["rev-parse", "--verify", f"{commit_hash}^{{commit}}"], repo_root).strip()
        except RuntimeError:
            pass
    if branch_name:
        return f"origin/{branch_name}"
    raise ValueError("PR sem commit/branch resolvível no repositório local")


@mcp.tool()
async def list_bitbucket_prs(
    workspace: Annotated[str, "Caminho opcional do repositório Git local"] = "",
    repo_slug: Annotated[str, "Slug do repositório no Bitbucket (ex.: mastcore-api)"] = "",
    bitbucket_workspace: Annotated[str, "Workspace do Bitbucket (ex.: devmastsolucoes)"] = "",
    state: Annotated[str, "Filtro de estado: OPEN (padrão), MERGED, DECLINED, SUPERSEDED"] = "OPEN",
) -> str:
    """Lista Pull Requests de um repositório no Bitbucket Cloud."""
    try:
        from app.providers import bitbucket

        ws, repo = bitbucket.resolve_repo_target(
            workspace=bitbucket_workspace, repo_slug=repo_slug, local_workspace=_optional_local_ws(workspace)
        )
        prs = await bitbucket.list_pull_requests(workspace=ws, repo_slug=repo, state=state)
        items = [{k: v for k, v in _summarize_pr(pr).items() if k != "description"} for pr in prs]
        return json.dumps({"repository": f"{ws}/{repo}", "pull_requests": items})
    except Exception as exc:
        return _tool_err(exc)


@mcp.tool()
async def get_bitbucket_pr(
    pr_id: Annotated[int, "ID numérico do Pull Request no Bitbucket"],
    workspace: Annotated[str, "Caminho opcional do repositório Git local"] = "",
    repo_slug: Annotated[str, "Slug do repositório no Bitbucket"] = "",
    bitbucket_workspace: Annotated[str, "Workspace do Bitbucket"] = "",
) -> str:
    """Obtém metadados completos e lista de arquivos alterados de um PR no Bitbucket Cloud."""
    try:
        from app.providers import bitbucket

        ws, repo = bitbucket.resolve_repo_target(
            workspace=bitbucket_workspace, repo_slug=repo_slug, local_workspace=_optional_local_ws(workspace)
        )
        pr = await bitbucket.get_pull_request(pr_id, workspace=ws, repo_slug=repo)
        changed_files, new_files = await bitbucket.get_pr_file_changes(pr_id, workspace=ws, repo_slug=repo)
        payload = {
            **_summarize_pr(pr),
            "repository": f"{ws}/{repo}",
            "changed_files": changed_files,
            "new_files": sorted(new_files),
        }
        return json.dumps(payload)
    except Exception as exc:
        return _tool_err(exc)


@mcp.tool()
async def plan_bitbucket_pr_review(
    workspace: Annotated[str, "Raiz do repositório Git local correspondente ao PR"],
    pr_id: Annotated[int, "ID numérico do Pull Request no Bitbucket"],
    bitbucket_workspace: Annotated[str, "Workspace do Bitbucket (opcional)"] = "",
    repo_slug: Annotated[str, "Slug do repositório no Bitbucket (opcional)"] = "",
    mode: Annotated[str, "auto (padrão) | inline | sharded"] = "auto",
    enable_agent_review: Annotated[bool, "Habilita revisão semântica com subagentes no plano"] = True,
) -> str:
    """Faz `git fetch origin` das branches do PR sem alterar o checkout atual e gera o plano
    completo de revisão (`plan_pr_review` com suporte a shards e `agent_review`)."""
    try:
        from app.providers import bitbucket

        local_ws = _optional_local_ws(workspace)
        if local_ws is None:
            raise ValueError("workspace local é obrigatório para planejar revisão de PR")
        repo_root = Path(git(["rev-parse", "--show-toplevel"], local_ws).strip()).resolve()
        ws, repo = bitbucket.resolve_repo_target(
            workspace=bitbucket_workspace, repo_slug=repo_slug, local_workspace=repo_root
        )
        summary = _summarize_pr(await bitbucket.get_pull_request(pr_id, workspace=ws, repo_slug=repo))
        branches = [b for b in (summary["target_branch"], summary["source_branch"]) if b]
        if branches:
            git(["fetch", "origin", *branches], repo_root)

        raw_plan = await plan_pr_review(
            workspace=str(repo_root),
            base_ref=_resolve_fetched_ref(repo_root, summary["target_commit"], summary["target_branch"]),
            head_ref=_resolve_fetched_ref(repo_root, summary["source_commit"], summary["source_branch"]),
            repository=f"{ws}/{repo}",
            branch=summary["target_branch"] or "master",
            mode=mode,
            agent_review=enable_agent_review,
        )
        plan_data = json.loads(raw_plan)
        if "error" not in plan_data:
            plan_data["pull_request"] = {**summary, "repository": f"{ws}/{repo}"}
        return json.dumps(plan_data)
    except Exception as exc:
        return _tool_err(exc)


@mcp.tool()
async def run_bitbucket_pr_gate(
    pr_id: Annotated[int, "ID numérico do Pull Request no Bitbucket"],
    workspace: Annotated[str, "Caminho opcional do clone Git local (worktree rápido)"] = "",
    repo_slug: Annotated[str, "Slug do repositório no Bitbucket"] = "",
    bitbucket_workspace: Annotated[str, "Workspace do Bitbucket"] = "",
    post_comment: Annotated[bool, "Se true, publica/atualiza o relatório como comentário no PR"] = False,
) -> str:
    """Executa o quality gate determinístico em um PR do Bitbucket Cloud."""
    try:
        from app.gates.bitbucket_gate import run_bitbucket_quality_gate
        from app.providers import bitbucket

        ensure_db()
        local_ws = _optional_local_ws(workspace)
        ws, repo = bitbucket.resolve_repo_target(
            workspace=bitbucket_workspace, repo_slug=repo_slug, local_workspace=local_ws
        )
        pr = await bitbucket.get_pull_request(pr_id, workspace=ws, repo_slug=repo)
        target_branch = (((pr.get("destination") or {}).get("branch") or {}).get("name") or "")
        before = repositories.load_baseline(f"{ws}/{repo}", target_branch) if target_branch else None
        gate_result = await run_bitbucket_quality_gate(
            pr_id=pr_id,
            bitbucket_workspace=ws,
            repo_slug=repo,
            local_workspace=local_ws,
            post_comment=post_comment,
        )
        return build_quality_gate_table(gate_result, before)
    except Exception as exc:
        return _tool_err(exc)


@mcp.tool()
async def post_bitbucket_pr_comment(
    pr_id: Annotated[int, "ID numérico do Pull Request no Bitbucket"],
    text: Annotated[str, "Conteúdo Markdown da revisão/comentário a publicar no PR"],
    workspace: Annotated[str, "Caminho opcional do repositório Git local"] = "",
    repo_slug: Annotated[str, "Slug do repositório no Bitbucket"] = "",
    bitbucket_workspace: Annotated[str, "Workspace do Bitbucket"] = "",
) -> str:
    """Publica ou atualiza de forma idempotente o comentário de revisão do Babysit no PR."""
    try:
        from app.providers import bitbucket

        ws, repo = bitbucket.resolve_repo_target(
            workspace=bitbucket_workspace, repo_slug=repo_slug, local_workspace=_optional_local_ws(workspace)
        )
        comment = await bitbucket.post_comment(pr_id, text, workspace=ws, repo_slug=repo)
        return json.dumps({"ok": True, "repository": f"{ws}/{repo}", "pr_id": pr_id, "comment_id": comment.get("id")})
    except Exception as exc:
        return _tool_err(exc)
