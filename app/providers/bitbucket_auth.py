"""Autenticação, resolução de repositório e sanitização para Bitbucket Cloud."""
from base64 import b64encode
from pathlib import Path
import re
import subprocess
from urllib.parse import quote

from fastapi import HTTPException

from settings import _ENV_FILE, Settings, settings

_LAST_ENV_MTIME: float | None = _ENV_FILE.stat().st_mtime if _ENV_FILE.exists() else None


def _sync_env_if_changed() -> None:
    global _LAST_ENV_MTIME
    if not _ENV_FILE.exists():
        return
    mtime = _ENV_FILE.stat().st_mtime
    if _LAST_ENV_MTIME is not None and mtime != _LAST_ENV_MTIME:
        fresh = Settings()
        for key in (
            "bitbucket_base_url",
            "bitbucket_workspace",
            "bitbucket_repo_slug",
            "bitbucket_token",
            "bitbucket_username",
            "bitbucket_app_password",
        ):
            setattr(settings, key, getattr(fresh, key))
    _LAST_ENV_MTIME = mtime

_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_URL_CRED_RE = re.compile(r"(https?://)([^/@\s]+@)")
_BITBUCKET_REMOTE_PATTERNS = (
    re.compile(r"https?://(?:[^/@]+@)?bitbucket\.org/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$"),
    re.compile(r"(?:ssh://)?git@bitbucket\.org[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$"),
)


def sanitize_secrets(text: str) -> str:
    """Remove credenciais conhecidas ou embutidas em URL de mensagens de erro."""
    cleaned = _URL_CRED_RE.sub(r"\1***@", text or "")
    for secret in (settings.bitbucket_token, settings.bitbucket_app_password):
        if secret:
            cleaned = cleaned.replace(secret, "***")
    return cleaned


def extract_api_error_hint(resp) -> str:
    try:
        err = (resp.json() or {}).get("error") or {}
    except Exception:
        return ""
    if not isinstance(err, dict):
        return ""
    msg = sanitize_secrets(str(err.get("message") or "").strip())
    detail = err.get("detail") if isinstance(err.get("detail"), dict) else {}
    req, granted = detail.get("required"), detail.get("granted")
    return f"{msg} (necessário: {req}, atual: {granted})" if req else msg


def parse_bitbucket_remote(remote_url: str) -> tuple[str, str] | None:
    """Extrai ``(workspace, repo_slug)`` de uma URL HTTPS ou SSH do Bitbucket."""
    candidate = (remote_url or "").strip()
    for pattern in _BITBUCKET_REMOTE_PATTERNS:
        match = pattern.match(candidate)
        if match:
            return match.group(1), match.group(2)
    return None


def detect_repo_from_git(local_workspace: Path) -> tuple[str, str] | None:
    """Lê ``remote.origin.url`` do checkout local para descobrir workspace/repo."""
    try:
        out = subprocess.run(
            ["git", "-C", str(local_workspace.resolve()), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
        )
    except Exception:
        return None
    if out.returncode != 0:
        return None
    return parse_bitbucket_remote(out.stdout.strip())


def resolve_repo_target(
    workspace: str = "",
    repo_slug: str = "",
    local_workspace: Path | None = None,
) -> tuple[str, str]:
    """Resolve ``(workspace, repo_slug)`` por argumento, git local ou settings."""
    detected = detect_repo_from_git(local_workspace) if local_workspace is not None else None
    detected_ws, detected_repo = detected or ("", "")
    _sync_env_if_changed()

    resolved_ws = (workspace or detected_ws or settings.bitbucket_workspace).strip()
    resolved_repo = (repo_slug or detected_repo or settings.bitbucket_repo_slug).strip()
    if not resolved_ws or not resolved_repo:
        raise HTTPException(
            status_code=500,
            detail=(
                "BITBUCKET_WORKSPACE e BITBUCKET_REPO_SLUG precisam estar configurados "
                "ou informados (ou detectáveis pelo remote origin do workspace local)"
            ),
        )
    if not _SLUG_RE.match(resolved_ws) or not _SLUG_RE.match(resolved_repo):
        raise HTTPException(status_code=400, detail="workspace ou repo_slug inválido")
    return resolved_ws, resolved_repo


def build_auth_headers() -> dict[str, str]:
    _sync_env_if_changed()
    if settings.bitbucket_token:
        return {
            "Authorization": f"Bearer {settings.bitbucket_token}",
            "Accept": "application/json",
        }
    if settings.bitbucket_username and settings.bitbucket_app_password:
        raw = f"{settings.bitbucket_username}:{settings.bitbucket_app_password}".encode()
        token = b64encode(raw).decode()
        return {"Authorization": f"Basic {token}", "Accept": "application/json"}
    raise HTTPException(
        status_code=500,
        detail=(
            "Credenciais do Bitbucket não configuradas: defina BITBUCKET_TOKEN "
            "ou BITBUCKET_USERNAME + BITBUCKET_APP_PASSWORD no .env"
        ),
    )


def build_clone_url(workspace: str = "", repo_slug: str = "") -> str:
    ws, repo = resolve_repo_target(workspace=workspace, repo_slug=repo_slug)
    if settings.bitbucket_token:
        token = quote(settings.bitbucket_token, safe="")
        return f"https://x-token-auth:{token}@bitbucket.org/{ws}/{repo}.git"
    if settings.bitbucket_username and settings.bitbucket_app_password:
        user = quote(settings.bitbucket_username, safe="")
        pw = quote(settings.bitbucket_app_password, safe="")
        return f"https://{user}:{pw}@bitbucket.org/{ws}/{repo}.git"
    raise HTTPException(
        status_code=500,
        detail="Credenciais do Bitbucket não configuradas para clonar repositório",
    )
