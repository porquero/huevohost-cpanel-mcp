from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from cpanel_mcp.config import Settings
from cpanel_mcp.cpanel import CPanelClient
from cpanel_mcp.errors import (
    CPanelAPIError,
    CPanelAuthError,
    CPanelPermissionError,
    FileAlreadyExistsError,
    FileOperationError,
    FileTypeNotAllowedError,
    RemoteFileNotFoundError,
    SymlinkError,
    UnsafePathError,
)
from cpanel_mcp.file_ops import FileOperations
from cpanel_mcp.server import build_server

from .conftest import make_http_client, write_actions
from .test_file_ops import FakeFileClient

HOME = "/home/tester"


class FakeDirClient(FakeFileClient):
    def __init__(self, *, mkdir_fails_at: str | None = None, invisible: bool = False, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.mkdir_fails_at = mkdir_fails_at
        self.invisible = invisible
        self.home_calls = 0
        self.made: list[tuple[str, str, str]] = []

    async def get_home_directory(self) -> str:
        self.home_calls += 1
        self.calls.append(("get_home_directory", None))
        return HOME

    async def make_directory(self, parent: str, name: str, *, permissions: str = "0755") -> None:
        self.calls.append(("make_directory", (parent, name)))
        assert parent.startswith(HOME + "/"), "el padre debe ser absoluto"
        self.made.append((parent, name, permissions))
        relative = f"{parent[len(HOME) + 1:]}/{name}"
        if self.mkdir_fails_at == relative:
            raise FileOperationError("cPanel no pudo crear el directorio: sin permiso")
        if not self.invisible:
            self.dirs.add(relative)


def ops(client: FakeDirClient, **kwargs: Any) -> FileOperations:
    settings = Settings(host="cpanel.test", user="tester", token="TOKEN-SECRETO-123", **kwargs)
    return FileOperations(client, settings)  # type: ignore[arg-type]


def make_names(client: FakeDirClient) -> list[str]:
    return [parent[len(HOME) + 1:] + "/" + name for parent, name, _ in client.made]


# ----------------------------------------------------------------- creación
async def test_creates_a_single_directory_with_absolute_parent() -> None:
    client = FakeDirClient(dirs={"public_html/site"})
    result = await ops(client).create_directory("site/img")
    assert client.made == [(f"{HOME}/public_html/site", "img", "0755")]
    assert result["created"] is True and result["existed"] is False
    assert result["verified"] is True
    assert result["created_directories"] == ["/public_html/site/img"]
    assert result["path_display"] == "/public_html/site/img"
    assert "public_html/site/img" in client.dirs


async def test_creates_intermediate_directories_in_order() -> None:
    client = FakeDirClient(dirs={"public_html/web"})
    result = await ops(client).create_directory("public_html/web/public/assets/js/motor")
    assert make_names(client) == [
        "public_html/web/public",
        "public_html/web/public/assets",
        "public_html/web/public/assets/js",
        "public_html/web/public/assets/js/motor",
    ]
    assert len(result["created_directories"]) == 4
    assert client.home_calls == 1  # el directorio personal se pide una sola vez


async def test_only_missing_components_are_created() -> None:
    client = FakeDirClient(dirs={"public_html/site", "public_html/site/a"})
    result = await ops(client).create_directory("site/a/b/c")
    assert make_names(client) == ["public_html/site/a/b", "public_html/site/a/b/c"]
    assert result["created_directories"] == ["/public_html/site/a/b", "/public_html/site/a/b/c"]


@pytest.mark.parametrize("raw", ["site/img", "/public_html/site/img", "public_html/site/img/"])
async def test_accepts_the_usual_path_spellings(raw: str) -> None:
    client = FakeDirClient(dirs={"public_html/site"})
    result = await ops(client).create_directory(raw)
    assert result["path"] == "public_html/site/img"


async def test_is_idempotent_when_the_directory_exists() -> None:
    client = FakeDirClient(dirs={"public_html/site", "public_html/site/img"})
    result = await ops(client).create_directory("site/img")
    assert client.made == [] and client.home_calls == 0
    assert result["created"] is False and result["existed"] is True
    assert "ya existía" in result["message"]


# ------------------------------------------------------------- rechazos
@pytest.mark.parametrize("bad", ["", "public_html", "/public_html", "../fuera", "site/../..", "/etc/x", "a\x00b", "site\\x", "a,b", "a;b"])
async def test_unsafe_paths_are_rejected_before_any_call(bad: str) -> None:
    client = FakeDirClient(dirs={"public_html/site"})
    with pytest.raises(UnsafePathError):
        await ops(client).create_directory(bad)
    assert client.made == [] and client.calls == []


@pytest.mark.parametrize("bad", ["site/.git", "site/.ssh/keys", ".svn", "site/.hg/x"])
async def test_control_directories_are_rejected(bad: str) -> None:
    client = FakeDirClient(dirs={"public_html/site"})
    with pytest.raises(FileTypeNotAllowedError, match="control de versiones"):
        await ops(client).create_directory(bad)
    assert client.made == []


@pytest.mark.parametrize("bad", ["site/img.", "site/a:b", "site/x::$DATA"])
async def test_dot_and_colon_names_are_rejected(bad: str) -> None:
    client = FakeDirClient(dirs={"public_html/site"})
    with pytest.raises(FileTypeNotAllowedError):
        await ops(client).create_directory(bad)
    assert client.made == []


async def test_a_file_in_the_way_blocks_everything() -> None:
    client = FakeDirClient(dirs={"public_html/site"}, files={"public_html/site/img": "soy un archivo"})
    with pytest.raises(FileAlreadyExistsError, match="es un archivo"):
        await ops(client).create_directory("site/img/sub")
    assert client.made == []
    assert client.files["public_html/site/img"] == "soy un archivo"


async def test_symlinks_are_never_followed_or_extended() -> None:
    client = FakeDirClient(dirs={"public_html/site", "public_html/enlace"}, symlinks={"public_html/enlace"})
    with pytest.raises(SymlinkError):
        await ops(client).create_directory("enlace/sub")
    with pytest.raises(SymlinkError):
        await ops(client).create_directory("enlace")
    assert client.made == []


async def test_failure_stops_before_creating_children() -> None:
    client = FakeDirClient(dirs={"public_html/site"}, mkdir_fails_at="public_html/site/a/b")
    with pytest.raises(FileOperationError, match="sin permiso"):
        await ops(client).create_directory("site/a/b/c/d")
    # a se creó, b falló y c/d ni se intentaron
    assert make_names(client) == ["public_html/site/a", "public_html/site/a/b"]
    assert "public_html/site/a/b/c" not in client.dirs


async def test_unverified_creation_returns_a_warning() -> None:
    client = FakeDirClient(dirs={"public_html/site"}, invisible=True)
    result = await ops(client).create_directory("site/img")
    assert result["created"] is True and result["verified"] is False
    assert "warning" in result


# ------------------------------------- las demás herramientas ayudan a encontrarla
async def test_missing_parent_error_points_to_create_directory() -> None:
    client = FakeDirClient(dirs={"public_html/site"})
    for call in (
        lambda: ops(client).create_file("site/img/logo.txt", "x"),
        lambda: ops(client).upload_file("site/img/logo.txt", content="x"),
    ):
        with pytest.raises(RemoteFileNotFoundError, match="create_directory"):
            await call()
    assert not [path for path in client.files if "img" in path]


async def test_files_can_be_written_after_creating_the_directory() -> None:
    client = FakeDirClient(dirs={"public_html/site"})
    operations = ops(client)
    with pytest.raises(RemoteFileNotFoundError):
        await operations.create_file("site/js/app.js", "x")
    await operations.create_directory("site/js")
    result = await operations.create_file("site/js/app.js", "x")
    assert result["created"] is True and "public_html/site/js/app.js" in client.files


# ------------------------------------------------------ cliente API 2 real
async def test_make_directory_request_and_success(settings: Settings) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "cpanelresult": {
                    "apiversion": 2,
                    "func": "mkdir",
                    "event": {"result": 1},
                    "data": [{"permissions": "0755", "name": "img", "path": "/home/tester/public_html/site"}],
                }
            },
        )

    client = CPanelClient(settings, http_client=make_http_client(handler))
    await client.make_directory("/home/tester/public_html/site", "img")
    await client.aclose()

    request = seen[0]
    assert request.method == "POST" and request.url.path == "/json-api/cpanel"
    assert request.headers["authorization"] == "cpanel tester:TOKEN-SECRETO-123"
    body = parse_qs(request.content.decode())
    assert body["cpanel_jsonapi_module"] == ["Fileman"]
    assert body["cpanel_jsonapi_func"] == ["mkdir"]
    assert body["cpanel_jsonapi_apiversion"] == ["2"]
    assert body["path"] == ["/home/tester/public_html/site"]
    assert body["name"] == ["img"]
    assert body["permissions"] == ["0755"]
    assert not request.url.query


@pytest.mark.parametrize(
    "payload",
    [
        {"cpanelresult": {"error": "ya existe", "data": [{"reason": "ya existe", "result": 0}]}},
        {"cpanelresult": {"data": [{"reason": "Permiso denegado", "result": 0}]}},
        {"cpanelresult": {"data": [{"result": 0}]}},
        {"cpanelresult": {"data": []}},
        {"cpanelresult": {"data": ["raro"]}},
    ],
)
async def test_make_directory_failures_are_reported(settings: Settings, payload: dict[str, Any]) -> None:
    client = CPanelClient(
        settings, http_client=make_http_client(lambda _r: httpx.Response(200, json=payload))
    )
    with pytest.raises(FileOperationError, match="no pudo crear el directorio 'img'"):
        await client.make_directory("/home/tester/public_html", "img")
    await client.aclose()


async def test_make_directory_http_errors(settings: Settings) -> None:
    for status, error in [(401, CPanelAuthError), (403, CPanelPermissionError)]:
        client = CPanelClient(
            settings,
            http_client=make_http_client(lambda _r, s=status: httpx.Response(s, text="no")),
        )
        with pytest.raises(error):
            await client.make_directory("/home/tester/public_html", "img")
        await client.aclose()
    client = CPanelClient(
        settings, http_client=make_http_client(lambda _r: httpx.Response(200, text="no es json"))
    )
    with pytest.raises(Exception, match="respuesta inesperada"):
        await client.make_directory("/home/tester/public_html", "img")
    await client.aclose()


# ----------------------------------------------- registro, auditoría, enabled
async def test_tool_registered_audited_and_follows_enabled(settings: Settings, tmp_path: Path) -> None:
    client = FakeDirClient(dirs={"public_html/site"})
    server = build_server(settings, client=client)  # type: ignore[arg-type]
    tools = {tool.name: tool for tool in await server.list_tools()}
    schema = tools["create_directory"].inputSchema
    assert schema["required"] == ["path"]
    assert "no crean carpetas" in tools["create_directory"].description or "NO crean carpetas" in tools["create_directory"].description

    _, result = await server.call_tool("create_directory", {"path": "site/img/iconos"})
    assert result["result"]["created"] is True
    audit = settings.audit_path.read_text(encoding="utf-8")
    assert '"action":"create_directory"' in audit and "site/img/iconos" in audit
    assert settings.token not in audit

    with pytest.raises(ToolError):
        await server.call_tool("create_directory", {"path": "../fuera"})

    disabled = write_actions(
        tmp_path / "actions.json",
        [
            {"name": "list_domains", "level": "lectura", "enabled": True},
            {"name": "create_directory", "level": "escritura_reversible", "enabled": False},
        ],
    )
    server = build_server(settings, client=client, actions_path=disabled)  # type: ignore[arg-type]
    assert {t.name for t in await server.list_tools()} == {"list_domains"}
    with pytest.raises(ToolError):
        await server.call_tool("create_directory", {"path": "site/otra"})


def test_instructions_mention_create_directory() -> None:
    from cpanel_mcp.server import INSTRUCTIONS

    assert "create_directory" in INSTRUCTIONS and "no crean carpetas" in INSTRUCTIONS
