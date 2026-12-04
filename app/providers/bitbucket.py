"""Provider Bitbucket Cloud REST API v2."""
import re
from urllib.parse import quote

import httpx
from fastapi import HTTPException

from app.providers.bitbucket_auth import (
    build_auth_headers,
    build_clone_url,
    detect_repo_from_git,
    extract_api_error_hint,
    parse_bitbucket_remote,
    resolve_repo_target,
    sanitize_secrets,
)
from settings import settings

__all__ = [
    "COMMENT_MARKER",
    "detect_repo_from_git",
    "get_changed_files",
    "get_clone_url",
    "get_commit",
    "get_diff",
    "get_diffstat",
    "get_file_content",
    "get_pr_diff",
    "get_pr_diffstat",
    "get_pr_file_changes",
    "get_pull_request",
    "get_repository",
    "list_pull_requests",
    "parse_bitbucket_remote",
    "post_comment",
    "resolve_repo_target",
    "sanitize_secrets",
]

COMMENT_MARKER = "<!-- babysit-quality-gate -->"
_MAX_PAGES = 50
_SPEC_RE = re.compile(r"^[A-Za-z0-9._/\-~^:]+$")


def _repo_base(workspace: str = "", repo_slug: str = "") -> str:
    ws, repo = resolve_repo_target(workspace=workspace, repo_slug=repo_slug)
    return f"{settings.bitbucket_base_url.rstrip('/')}/repositories/{ws}/{repo}"


def _validate_spec(spec: str) -> str:
    cleaned = (spec or "").strip()
    has_traversal = (
        cleaned in {".", ".."}
        or cleaned.startswith("/")
        or "../" in cleaned
        or "/.." in cleaned
    )
    if not cleaned or has_traversal or not _SPEC_RE.match(cleaned):
        raise HTTPException(status_code=400, detail=f"Referência/spec inválida: {spec!r}")
    return cleaned


def _raise_for_status(resp: httpx.Response, url: str) -> None:
    safe_url = sanitize_secrets(url)
    hint = extract_api_error_hint(resp)
    suffix = f" — {hint}" if hint else ""
    messages = {
        401: f"Credencial do Bitbucket inválida ou expirada{suffix}",
        403: f"Sem permissão no Bitbucket para acessar: {safe_url}{suffix}",
        404: f"Recurso não encontrado no Bitbucket: {safe_url}{suffix}",
        429: "Rate limit atingido na API do Bitbucket Cloud",
    }
    if resp.status_code in messages:
        raise HTTPException(status_code=resp.status_code, detail=messages[resp.status_code])
    if resp.status_code >= 400:
        raise HTTPException(
            status_code=resp.status_code,
            detail=f"Erro {resp.status_code} na API do Bitbucket ({safe_url}){suffix}",
        )


async def _request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    params: dict | None = None,
    json_body: dict | None = None,
    accept: str | None = None,
) -> httpx.Response:
    headers = build_auth_headers()
    if accept:
        headers = {**headers, "Accept": accept}
    if json_body is not None:
        headers = {**headers, "Content-Type": "application/json"}
    try:
        resp = await client.request(method, url, headers=headers, params=params, json=json_body)
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Falha de rede ao consultar Bitbucket: {sanitize_secrets(str(exc))}",
        ) from exc
    _raise_for_status(resp, url)
    return resp


async def _get_json(client: httpx.AsyncClient, url: str, params: dict | None = None) -> dict:
    data = (await _request(client, "GET", url, params=params)).json()
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="Resposta JSON inesperada do Bitbucket")
    return data


async def _paginate(url: str, params: dict | None = None) -> list[dict]:
    items: list[dict] = []
    next_url: str | None = url
    next_params = params
    pages = 0
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        while next_url:
            pages += 1
            if pages > _MAX_PAGES:
                raise HTTPException(status_code=502, detail="Paginação do Bitbucket excedeu limite")
            page = await _get_json(client, next_url, params=next_params)
            values = page.get("values")
            if not isinstance(values, list):
                raise HTTPException(
                    status_code=502,
                    detail="Página incompleta retornada pela API do Bitbucket (sem 'values')",
                )
            items.extend(values)
            next_url = page.get("next")
            next_params = None
    return items


async def get_repository(workspace: str = "", repo_slug: str = "") -> dict:
    async with httpx.AsyncClient(timeout=30.0) as client:
        return await _get_json(client, _repo_base(workspace, repo_slug))


async def list_pull_requests(workspace: str = "", repo_slug: str = "", state: str = "OPEN") -> list[dict]:
    url = f"{_repo_base(workspace, repo_slug)}/pullrequests"
    return await _paginate(url, params={"state": state.upper()} if state else None)


async def get_pull_request(pr_id: int, workspace: str = "", repo_slug: str = "") -> dict:
    url = f"{_repo_base(workspace, repo_slug)}/pullrequests/{int(pr_id)}"
    async with httpx.AsyncClient(timeout=30.0) as client:
        return await _get_json(client, url)


async def get_pr_diffstat(pr_id: int, workspace: str = "", repo_slug: str = "") -> list[dict]:
    return await _paginate(f"{_repo_base(workspace, repo_slug)}/pullrequests/{int(pr_id)}/diffstat")


def _extract_files_from_diffstat(entries: list[dict]) -> tuple[list[str], set[str]]:
    changed: list[str] = []
    added: set[str] = set()
    for entry in entries:
        status = (entry.get("status") or "").lower()
        if status == "removed":
            continue
        target = entry.get("new") or entry.get("old") or {}
        path = target.get("path") if isinstance(target, dict) else None
        if path:
            normalized = path.lstrip("/")
            changed.append(normalized)
            if status == "added":
                added.add(normalized)
    return changed, added


async def get_pr_file_changes(pr_id: int, workspace: str = "", repo_slug: str = "") -> tuple[list[str], set[str]]:
    return _extract_files_from_diffstat(await get_pr_diffstat(pr_id, workspace=workspace, repo_slug=repo_slug))


async def get_changed_files(pr_id: int, workspace: str = "", repo_slug: str = "") -> list[str]:
    changed, _ = await get_pr_file_changes(pr_id, workspace=workspace, repo_slug=repo_slug)
    return changed


async def get_pr_diff(pr_id: int, workspace: str = "", repo_slug: str = "") -> str:
    url = f"{_repo_base(workspace, repo_slug)}/pullrequests/{int(pr_id)}/diff"
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        return (await _request(client, "GET", url, accept="text/plain")).text


async def get_commit(commit: str, workspace: str = "", repo_slug: str = "") -> dict:
    url = f"{_repo_base(workspace, repo_slug)}/commits/{_validate_spec(commit)}"
    async with httpx.AsyncClient(timeout=30.0) as client:
        return await _get_json(client, url)


async def get_diffstat(spec: str, workspace: str = "", repo_slug: str = "") -> list[dict]:
    return await _paginate(f"{_repo_base(workspace, repo_slug)}/diffstat/{_validate_spec(spec)}")


async def get_diff(spec: str, workspace: str = "", repo_slug: str = "") -> str:
    url = f"{_repo_base(workspace, repo_slug)}/diff/{_validate_spec(spec)}"
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        return (await _request(client, "GET", url, accept="text/plain")).text


async def get_file_content(path: str, commit: str, workspace: str = "", repo_slug: str = "") -> str:
    clean_path = quote(path.lstrip("/"), safe="/")
    url = f"{_repo_base(workspace, repo_slug)}/src/{_validate_spec(commit)}/{clean_path}"
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        try:
            resp = await client.get(url, headers={**build_auth_headers(), "Accept": "text/plain"})
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Falha de rede ao consultar Bitbucket: {sanitize_secrets(str(exc))}",
            ) from exc
        if resp.status_code == 404:
            return ""
        _raise_for_status(resp, url)
        return resp.text


get_clone_url = build_clone_url


async def _find_existing_gate_comment(client: httpx.AsyncClient, comments_url: str) -> int | None:
    next_url: str | None = comments_url
    pages = 0
    while next_url and pages < _MAX_PAGES:
        pages += 1
        page = await _get_json(client, next_url)
        for item in page.get("values", []):
            raw = (item.get("content") or {}).get("raw") or ""
            if not item.get("deleted") and COMMENT_MARKER in raw and item.get("id") is not None:
                return int(item["id"])
        next_url = page.get("next")
    return None


async def post_comment(pr_id: int, text: str, workspace: str = "", repo_slug: str = "") -> dict:
    """Publica ou atualiza de forma idempotente o comentário do Babysit no PR."""
    comments_url = f"{_repo_base(workspace, repo_slug)}/pullrequests/{int(pr_id)}/comments"
    marked = text if COMMENT_MARKER in text else f"{COMMENT_MARKER}\n{text}"
    payload = {"content": {"raw": marked}}
    async with httpx.AsyncClient(timeout=30.0) as client:
        existing_id = await _find_existing_gate_comment(client, comments_url)
        if existing_id is not None:
            return (await _request(client, "PUT", f"{comments_url}/{existing_id}", json_body=payload)).json()
        return (await _request(client, "POST", comments_url, json_body=payload)).json()
