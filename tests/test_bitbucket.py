import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx
import pytest

from app.providers import bitbucket
from main import app
import mcp_server_standalone as standalone
from settings import settings

client = TestClient(app)


def _mock_async_client(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def factory(**kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=transport, **kwargs)

    monkeypatch.setattr(bitbucket.httpx, "AsyncClient", factory)


def test_standalone_import_keeps_bitbucket_provider_lazy():
    code = """
import sys
import mcp_server_standalone
assert 'app.providers.bitbucket' not in sys.modules
assert 'app.providers.azure_devops' not in sys.modules
assert 'httpx' not in sys.modules
"""
    subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        cwd=Path(__file__).parents[1],
        stdin=subprocess.DEVNULL,
    )


@pytest.mark.parametrize(
    ("remote", "expected"),
    [
        (
            "https://julioviana1@bitbucket.org/devmastsolucoes/mastcore-api.git",
            ("devmastsolucoes", "mastcore-api"),
        ),
        (
            "https://bitbucket.org/devmastsolucoes/dllsmast",
            ("devmastsolucoes", "dllsmast"),
        ),
        (
            "git@bitbucket.org:devmastsolucoes/mcoiffeur.git",
            ("devmastsolucoes", "mcoiffeur"),
        ),
        ("https://github.com/org/repo.git", None),
    ],
)
def test_parse_bitbucket_remote(remote, expected):
    assert bitbucket.parse_bitbucket_remote(remote) == expected


def test_resolve_repo_target_detects_git_origin(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "bitbucket_workspace", "")
    monkeypatch.setattr(settings, "bitbucket_repo_slug", "")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, stdin=subprocess.DEVNULL)
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "origin",
            "https://julioviana1@bitbucket.org/devmastsolucoes/mastfiscal-api.git",
        ],
        cwd=repo,
        check=True,
        stdin=subprocess.DEVNULL,
    )

    ws, slug = bitbucket.resolve_repo_target(local_workspace=repo)
    assert (ws, slug) == ("devmastsolucoes", "mastfiscal-api")


def test_read_endpoints_paginate_use_only_get_and_map_diffstat(monkeypatch):
    monkeypatch.setattr(settings, "bitbucket_workspace", "devmastsolucoes")
    monkeypatch.setattr(settings, "bitbucket_repo_slug", "mastcore-api")
    monkeypatch.setattr(settings, "bitbucket_token", "SUPER_SECRET_BB_TOKEN")
    methods = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        assert request.headers["Authorization"] == "Bearer SUPER_SECRET_BB_TOKEN"
        path = request.url.path
        page = request.url.params.get("page")
        if path.endswith("/pullrequests") and page != "2":
            return httpx.Response(
                200,
                json={
                    "values": [{"id": 1, "title": "PR 1", "state": "OPEN"}],
                    "next": "https://api.bitbucket.org/2.0/repositories/devmastsolucoes/mastcore-api/pullrequests?page=2",
                },
            )
        if path.endswith("/pullrequests") and page == "2":
            return httpx.Response(
                200,
                json={"values": [{"id": 2, "title": "PR 2", "state": "OPEN"}]},
            )
        if path.endswith("/pullrequests/1/diffstat"):
            return httpx.Response(
                200,
                json={
                    "values": [
                        {"status": "added", "new": {"path": "src/NewService.java"}},
                        {"status": "modified", "new": {"path": "src/Existing.java"}},
                        {
                            "status": "renamed",
                            "old": {"path": "src/Old.java"},
                            "new": {"path": "src/Renamed.java"},
                        },
                        {"status": "removed", "old": {"path": "src/Deleted.java"}, "new": None},
                    ]
                },
            )
        return httpx.Response(404)

    _mock_async_client(monkeypatch, handler)

    prs = asyncio.run(bitbucket.list_pull_requests())
    changed, added = asyncio.run(bitbucket.get_pr_file_changes(1))

    assert [pr["id"] for pr in prs] == [1, 2]
    assert changed == ["src/NewService.java", "src/Existing.java", "src/Renamed.java"]
    assert added == {"src/NewService.java"}
    assert set(methods) == {"GET"}


@pytest.mark.parametrize("status_code", [401, 403, 404, 429])
def test_http_errors_are_explicit_and_never_leak_secrets(monkeypatch, status_code):
    secret = "SECRET_TOKEN_XYZ_999"
    monkeypatch.setattr(settings, "bitbucket_workspace", "devmastsolucoes")
    monkeypatch.setattr(settings, "bitbucket_repo_slug", "mastcore-api")
    monkeypatch.setattr(settings, "bitbucket_token", secret)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"type": "error"})

    _mock_async_client(monkeypatch, handler)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(bitbucket.get_pull_request(42))

    assert exc_info.value.status_code == status_code
    assert secret not in str(exc_info.value.detail)

    mcp_out = asyncio.run(standalone.get_bitbucket_pr(42))
    assert secret not in mcp_out
    assert "error" in json.loads(mcp_out)


def test_incomplete_pagination_page_raises_502(monkeypatch):
    monkeypatch.setattr(settings, "bitbucket_workspace", "devmastsolucoes")
    monkeypatch.setattr(settings, "bitbucket_repo_slug", "mastcore-api")
    monkeypatch.setattr(settings, "bitbucket_token", "tok")

    _mock_async_client(monkeypatch, lambda _req: httpx.Response(200, json={"next": None}))

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(bitbucket.list_pull_requests())
    assert exc_info.value.status_code == 502


def test_post_comment_is_idempotent_creates_then_updates(monkeypatch):
    monkeypatch.setattr(settings, "bitbucket_workspace", "devmastsolucoes")
    monkeypatch.setattr(settings, "bitbucket_repo_slug", "mastcore-api")
    monkeypatch.setattr(settings, "bitbucket_username", "julioviana1")
    monkeypatch.setattr(settings, "bitbucket_app_password", "APP_PASS_SECRET")
    monkeypatch.setattr(settings, "bitbucket_token", "")

    existing_comments: list[dict] = []
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        assert request.headers["Authorization"].startswith("Basic ")
        if request.method == "GET":
            return httpx.Response(200, json={"values": existing_comments})
        body = json.loads(request.content.decode())
        assert bitbucket.COMMENT_MARKER in body["content"]["raw"]
        if request.method == "POST":
            created = {"id": 77, "content": body["content"], "deleted": False}
            existing_comments.append(created)
            return httpx.Response(201, json=created)
        if request.method == "PUT":
            return httpx.Response(200, json={"id": 77, "content": body["content"]})
        return httpx.Response(405)

    _mock_async_client(monkeypatch, handler)

    first = asyncio.run(bitbucket.post_comment(10, "## Gate passed"))
    second = asyncio.run(bitbucket.post_comment(10, "## Gate updated"))

    assert first["id"] == 77
    assert second["id"] == 77
    assert [m for m, _ in calls] == ["GET", "POST", "GET", "PUT"]
    assert calls[-1][1].endswith("/comments/77")


def test_bitbucket_api_routes_list_and_comment(monkeypatch):
    async def fake_list(workspace="", repo_slug="", state="OPEN"):
        return [
            {
                "id": 9,
                "title": "Fix NFe",
                "state": "OPEN",
                "author": {"display_name": "Julio"},
                "source": {"branch": {"name": "fix/nfe"}},
                "destination": {"branch": {"name": "master"}},
                "links": {"html": {"href": "https://bitbucket.org/devmastsolucoes/mastfiscal-api/pull-requests/9"}},
            }
        ]

    async def fake_comment(pr_id, text, workspace="", repo_slug=""):
        return {"id": 555}

    monkeypatch.setattr("app.api.bitbucket.bitbucket.list_pull_requests", fake_list)
    monkeypatch.setattr("app.api.bitbucket.bitbucket.post_comment", fake_comment)

    res_list = client.get("/providers/bitbucket/prs?repo_slug=mastfiscal-api")
    assert res_list.status_code == 200
    assert res_list.json()[0]["source_branch"] == "fix/nfe"

    res_comment = client.post("/providers/bitbucket/prs/9/comment", json={"text": "LGTM"})
    assert res_comment.status_code == 200
    assert res_comment.json() == {"ok": True, "comment_id": 555}


def test_plan_bitbucket_pr_review_preserves_local_checkout(tmp_path, monkeypatch):
    from app.mcp import runtime
    from app.storage import database
    from sqlalchemy import create_engine

    engine = create_engine(
        f"sqlite:///{tmp_path / 'bb_plan.db'}", connect_args={"check_same_thread": False}
    )
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(runtime, "_db_ready", False)
    database.init_db()

    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True, stdin=subprocess.DEVNULL)

    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, stdin=subprocess.DEVNULL)
    subprocess.run(["git", "config", "user.email", "t@e.invalid"], cwd=work, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=work, check=True)
    (work / "Base.vb").write_text("' comentario\nPublic Module Base\nEnd Module\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=work, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=work, check=True)
    subprocess.run(["git", "branch", "-M", "master"], cwd=work, check=True)
    subprocess.run(["git", "push", "-q", "-u", "origin", "master"], cwd=work, check=True)
    master_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, check=True, capture_output=True, text=True
    ).stdout.strip()

    subprocess.run(["git", "checkout", "-qb", "feature/pr-test"], cwd=work, check=True)
    (work / "Novo.vb").write_text("Public Class Novo\nEnd Class\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=work, check=True)
    subprocess.run(["git", "commit", "-qm", "add novo"], cwd=work, check=True)
    pr_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, check=True, capture_output=True, text=True
    ).stdout.strip()
    subprocess.run(["git", "push", "-q", "-u", "origin", "feature/pr-test"], cwd=work, check=True)

    # Usuário continua trabalhando na master com arquivo modificado não-commitado
    subprocess.run(["git", "checkout", "-q", "master"], cwd=work, check=True)
    (work / "Base.vb").write_text("' editando localmente\nPublic Module Base\nEnd Module\n", encoding="utf-8")

    async def fake_get_pr(pr_id, workspace="", repo_slug=""):
        return {
            "id": pr_id,
            "title": "Feature VB",
            "description": "Adiciona classe Novo",
            "state": "OPEN",
            "author": {"display_name": "Julio"},
            "source": {"branch": {"name": "feature/pr-test"}, "commit": {"hash": pr_sha}},
            "destination": {"branch": {"name": "master"}, "commit": {"hash": master_sha}},
            "links": {"html": {"href": "https://bitbucket.org/devmastsolucoes/dllsmast/pull-requests/5"}},
        }

    monkeypatch.setattr(bitbucket, "get_pull_request", fake_get_pr)

    raw = asyncio.run(
        standalone.plan_bitbucket_pr_review(
            workspace=str(work),
            pr_id=5,
            bitbucket_workspace="devmastsolucoes",
            repo_slug="dllsmast",
            mode="sharded",
            enable_agent_review=True,
        )
    )
    plan = json.loads(raw)

    try:
        assert plan["pull_request"]["id"] == 5
        assert plan["pull_request"]["repository"] == "devmastsolucoes/dllsmast"
        assert any(t.get("kind") == "agent" for t in plan["tasks"])
        # Checkout e arquivo sujo do usuário permanecem intactos
        current_branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=work,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert current_branch == "master"
        assert "editando localmente" in (work / "Base.vb").read_text(encoding="utf-8")
    finally:
        if "plan_id" in plan:
            asyncio.run(standalone.close_review_plan(plan["plan_id"]))
