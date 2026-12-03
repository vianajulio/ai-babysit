import json
import os
from typing import Annotated

import httpx
from mcp.server.fastmcp import FastMCP

from app.gates.mcp_table import build_quality_gate_table

BABYSIT_URL = os.getenv("BABYSIT_URL", "http://localhost:8000")
TIMEOUT = 300.0

mcp = FastMCP("babysit")


def _err(msg: str, hint: str | None = None) -> str:
    payload: dict = {"error": msg}
    if hint:
        payload["hint"] = hint
    return json.dumps(payload)


async def _get(path: str) -> str:
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.get(f"{BABYSIT_URL}{path}")
            return r.text
    except httpx.ConnectError:
        return _err(
            "Não foi possível conectar ao servidor babysit.",
            f"Certifique-se de que o servidor está rodando em {BABYSIT_URL} (uvicorn main:app)",
        )
    except httpx.TimeoutException:
        return _err("Timeout ao chamar o servidor babysit.")


async def _post(path: str, payload: dict) -> str:
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.post(f"{BABYSIT_URL}{path}", json=payload)
            return r.text
    except httpx.ConnectError:
        return _err(
            "Não foi possível conectar ao servidor babysit.",
            f"Certifique-se de que o servidor está rodando em {BABYSIT_URL} (uvicorn main:app)",
        )
    except httpx.TimeoutException:
        return _err("Timeout ao chamar o servidor babysit.")


async def _load_baseline(repository: str, branch: str) -> dict | None:
    response = await _get(f"/baselines/{repository}?branch={branch}")
    try:
        data = json.loads(response)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or "detail" in data or "error" in data:
        return None
    return data


def _table_from_response(response: str, before_metrics: dict | None = None) -> str:
    try:
        data = json.loads(response)
    except json.JSONDecodeError:
        data = {"error": response}
    return build_quality_gate_table(data, before_metrics)


@mcp.tool()
async def run_local_gate(
    workspace: Annotated[str, "Caminho absoluto do diretório raiz do projeto"],
    files: Annotated[list[str], "Lista de arquivos a analisar (relativos ao workspace ou absolutos)"],
    repository: Annotated[str, "Identificador do repositório para rastreamento de baseline"] = "local",
    branch: Annotated[str, "Nome da branch atual"] = "local",
    use_ratchet: Annotated[bool, "Se true, falha se métricas regredirem em relação ao baseline anterior"] = False,
) -> str:
    """Executa o quality gate em arquivos locais: verifica tamanho, complexidade ciclomática,
    duplicação de código e secrets expostos. Use sempre que gerar ou modificar arquivos de código."""
    before_metrics = await _load_baseline(repository, branch) if use_ratchet else None
    response = await _post(
        "/local/gate",
        {
            "workspace": workspace,
            "files": files,
            "repository": repository,
            "branch": branch,
            "use_ratchet": use_ratchet,
        },
    )
    return _table_from_response(response, before_metrics)


@mcp.tool()
async def review_file(
    language: Annotated[str, "Linguagem do arquivo (ex: csharp, python, typescript)"],
    file_path: Annotated[str, "Caminho do arquivo (usado como contexto no prompt)"],
    code: Annotated[str, "Conteúdo completo do arquivo"],
    diff: Annotated[str | None, "Diff git do arquivo para focar a revisão nas mudanças"] = None,
    review_mode: Annotated[str, "Modo de revisão: strict, suggest_only ou lenient"] = "strict",
) -> str:
    """Analisa um arquivo via IA (Ollama) e retorna issues com severidade, linha, problema e
    sugestão de correção. Use após run_local_gate para investigar violações específicas."""
    return await _post(
        "/review",
        {
            "language": language,
            "filePath": file_path,
            "code": code,
            "diff": diff,
            "reviewMode": review_mode,
        },
    )


@mcp.tool()
async def get_gate_run(
    run_id: Annotated[str, "UUID da execução retornado por run_local_gate ou run_azure_pr_gate"],
) -> str:
    """Recupera o resultado completo de uma execução do quality gate."""
    return await _get(f"/gate-runs/{run_id}")


@mcp.tool()
async def get_gate_run_summary(
    run_id: Annotated[str, "UUID da execução"],
) -> str:
    """Recupera um resumo compacto de uma execução: status geral e quais checks falharam."""
    return await _get(f"/gate-runs/{run_id}/summary")


@mcp.tool()
async def list_azure_prs() -> str:
    """Lista os pull requests ativos no repositório Azure DevOps configurado."""
    return await _get("/providers/azure/prs")


@mcp.tool()
async def run_azure_pr_gate(
    pr_id: Annotated[int, "ID numérico do pull request no Azure DevOps"],
) -> str:
    """Executa o quality gate completo em um PR do Azure DevOps: clona o repositório, roda todos
    os checks, aplica ratchet e posta o resultado como comentário no PR."""
    response = await _post(f"/providers/azure/prs/{pr_id}/gate", {})
    return _table_from_response(response)


@mcp.tool()
async def list_bitbucket_prs(
    workspace: Annotated[str, "Workspace do Bitbucket (opcional)"] = "",
    repo_slug: Annotated[str, "Slug do repositório no Bitbucket (opcional)"] = "",
    state: Annotated[str, "Estado dos PRs: OPEN, MERGED, DECLINED"] = "OPEN",
) -> str:
    """Lista os pull requests no repositório Bitbucket Cloud."""
    params = f"?workspace={workspace}&repo_slug={repo_slug}&state={state}"
    return await _get(f"/providers/bitbucket/prs{params}")


@mcp.tool()
async def run_bitbucket_pr_gate(
    pr_id: Annotated[int, "ID numérico do pull request no Bitbucket Cloud"],
    workspace: Annotated[str, "Workspace do Bitbucket (opcional)"] = "",
    repo_slug: Annotated[str, "Slug do repositório no Bitbucket (opcional)"] = "",
    local_workspace: Annotated[str | None, "Clone Git local opcional"] = None,
    post_comment: Annotated[bool, "Se true, publica o comentário no PR"] = False,
) -> str:
    """Executa o quality gate em um PR do Bitbucket Cloud via servidor HTTP."""
    response = await _post(
        f"/providers/bitbucket/prs/{pr_id}/gate",
        {
            "workspace": workspace,
            "repo_slug": repo_slug,
            "local_workspace": local_workspace,
            "post_comment": post_comment,
        },
    )
    return _table_from_response(response)


@mcp.tool()
async def post_bitbucket_pr_comment(
    pr_id: Annotated[int, "ID numérico do pull request no Bitbucket Cloud"],
    text: Annotated[str, "Texto Markdown do comentário"],
    workspace: Annotated[str, "Workspace do Bitbucket (opcional)"] = "",
    repo_slug: Annotated[str, "Slug do repositório no Bitbucket (opcional)"] = "",
) -> str:
    """Publica ou atualiza comentário em um PR do Bitbucket Cloud via servidor HTTP."""
    return await _post(
        f"/providers/bitbucket/prs/{pr_id}/comment",
        {"text": text, "workspace": workspace, "repo_slug": repo_slug},
    )


if __name__ == "__main__":
    mcp.run()
