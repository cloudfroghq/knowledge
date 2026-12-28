"""A caller with ``vaults:`` sees only those vaults, in every tool and route.

Two vaults are built under ``tmp_path``: ``amber`` (the server default) and
``cobalt``, whose content, titles, tags and paths carry a marker no answer to
an ``amber`` caller may contain.
"""

from __future__ import annotations

import hashlib
import hmac

import ast
import asyncio
import inspect
import json
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel.server import request_ctx
from mcp.shared.context import RequestContext
from mcp.types import CallToolResult
from starlette.requests import Request

from knowledge import cli, confluence_sync, contract, errors, server, settings, vault_lint, vault_source, webhook

MARK = "qqcobaltmark"
HIDDEN = (MARK, "cobalt")
UNSET: Any = object()

CALLERS = {
    "amber": ("[read]", "[amber]"),
    "cobalt": ("[read]", "[cobalt]"),
    "amberadm": ("[read, admin]", "[amber]"),
    "cobaltadm": ("[read, admin]", "[cobalt]"),
    "ops": ("[read, admin]", None),
}

_ALL_FUNCTIONS = {**server._TOOL_FUNCTIONS, **server._GATED_TOOL_FUNCTIONS, **server._LEGACY_TOOL_FUNCTIONS}
#: Tools that take no ``vault``: the list itself and a retired name.
_WITHOUT_VAULT = {"list_vaults", "search_code"}


def _fake(who: str) -> str:
    return f"fake-{who}"


def _auth(who: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + _fake(who)}


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _note(title: str, tag: str, body: str) -> str:
    return f"---\ntitle: {title}\ntype: service\ntags: [{tag}]\n---\n\n## {title}\n\n{body}\n"


def _make_vaults(root: Path) -> tuple[Path, Path]:
    amber, cobalt = root / "amber", root / "cobalt"
    _write(amber / "vault.yaml", "slug: amber\nfeatures: [flows]\n")
    _write(amber / "Services/Gateway.md", _note("Gateway", "amber-tag", "gateway login. See [[Login]]."))
    _write(amber / "Services/Login.md", _note("Login", "amber-tag", "login steps of the gateway."))
    _write(cobalt / "vault.yaml", "slug: cobalt\nfeatures: [flows, governance]\n")
    _write(
        cobalt / f"Hidden/{MARK} Ledger.md",
        _note(f"{MARK} Ledger", f"{MARK}-tag", f"gateway login {MARK} balance. See [[{MARK} Other]]."),
    )
    _write(cobalt / f"Hidden/{MARK} Other.md", _note(f"{MARK} Other", f"{MARK}-tag", f"{MARK} gateway."))
    _write(cobalt / f"Flows/Flow - {MARK}.md", f"# Flow\n\n1. {MARK} first step\n2. {MARK} second step\n")
    # Links that leave the amber vault: a note, a flow document and a whole directory.
    (amber / "Services/Leak.md").symlink_to(cobalt / f"Hidden/{MARK} Ledger.md")
    (amber / "Flow - leaky.md").symlink_to(cobalt / f"Flows/Flow - {MARK}.md")
    (amber / "LeakDir").symlink_to(cobalt / "Hidden", target_is_directory=True)
    # A link that stays inside its own vault is an ordinary note.
    (amber / "Services/Alias.md").symlink_to(amber / "Services/Login.md")
    return amber, cobalt


def _manifest(root: Path) -> Path:
    amber, cobalt = _make_vaults(root)
    lines = [
        "version: 1",
        f"data_dir: {root / 'data'}",
        "vaults:",
        f"  - slug: amber\n    path: {amber}\n    default: true",
        f"  - slug: cobalt\n    path: {cobalt}",
        "bearers:",
    ]
    for who, (scopes, vaults) in CALLERS.items():
        lines.append(f"  - id: {who}\n    token_env: ISO_{who.upper()}\n    scopes: {scopes}")
        if vaults is not None:
            lines.append(f"    vaults: {vaults}")
    return _write(root / "vaults.yaml", "\n".join(lines) + "\n")


@pytest.fixture
def tenants(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """An HTTP server's registry over the two vaults, both already indexed."""
    manifest = _manifest(tmp_path)
    monkeypatch.setenv("MCP_TRANSPORT", "http")
    monkeypatch.setenv("KNOWLEDGE_VAULTS", str(manifest))
    monkeypatch.setenv("VAULT_PATH", "")
    for who in CALLERS:
        monkeypatch.setenv(f"ISO_{who.upper()}", _fake(who))
    settings.reset_current()
    original = server._registry
    server.set_registry(None)
    for slug in ("amber", "cobalt"):
        rt = server.registry().get(slug)
        rt.indexer.index(force=False, target="vault")
        rt.index_state["ready"] = True
    try:
        yield tmp_path
    finally:
        server.registry().close()
        server.set_registry(original)


def _app() -> Any:
    """Every tool the package defines, whatever the vaults declare."""
    app = server.KnowledgeMCP("isolation-probe")
    for name, fn in _ALL_FUNCTIONS.items():
        server._add_tool(app, fn, structured=False, extension=contract.TOOL_EXTENSION.get(name))
    return app


@contextmanager
def _request(vaults: Any, *, no_request: bool = False) -> Iterator[None]:
    """An MCP request context as the auth middleware would leave it for a caller of ``vaults``."""
    state: dict[str, Any] = {"knowledge_principal": "probe", "knowledge_scopes": frozenset({"read", "admin"})}
    if vaults is not UNSET:
        state["knowledge_vaults"] = vaults
    request = None if no_request else Request({"type": "http", "headers": [], "state": state})
    context = RequestContext(
        request_id=1, meta=None, session=SimpleNamespace(client_params=None), lifespan_context=None, request=request
    )
    handle = request_ctx.set(context)  # type: ignore[arg-type]
    try:
        yield
    finally:
        request_ctx.reset(handle)


def _text(result: Any) -> str:
    return "".join(getattr(block, "text", "") for block in result.content)


def _invoke(app: Any, name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
    try:
        result = asyncio.run(app.call_tool(name, arguments))
    except Exception as exc:  # noqa: BLE001 - the SDK raises for a failed tool
        return True, str(exc)
    assert isinstance(result, CallToolResult)
    return bool(result.isError), _text(result)


def _as(vaults: Any, name: str, arguments: dict[str, Any], app: Any = None) -> tuple[bool, str]:
    app = app or _app()
    with _request(vaults):
        return _invoke(app, name, arguments)


def _required(app: Any, name: str) -> dict[str, Any]:
    schema = app._tool_manager.get_tool(name).parameters
    values = {"string": "gateway", "integer": 1, "boolean": False}
    return {key: values[schema["properties"][key].get("type", "string")] for key in schema.get("required", [])}


def _assert_clean(text: str) -> None:
    for hidden in HIDDEN:
        assert hidden not in text, text


# ---------------------------------------------------------------------------
# Every tool
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(set(_ALL_FUNCTIONS) - _WITHOUT_VAULT))
def test_a_foreign_vault_answers_like_a_vault_that_does_not_exist(tenants: Path, name: str) -> None:
    assert "vault" in inspect.signature(_ALL_FUNCTIONS[name]).parameters, f"{name} must take vault="
    app = _app()
    args = _required(app, name)

    foreign_failed, foreign = _as(("amber",), name, {**args, "vault": "cobalt"}, app)
    missing_failed, missing = _as(("amber",), name, {**args, "vault": "nowhere"}, app)

    assert foreign_failed and missing_failed
    assert errors.E_VAULT_UNKNOWN in foreign
    assert foreign.replace("cobalt", "nowhere") == missing
    assert MARK not in foreign
    assert foreign.count("cobalt") == 1, "only the slug the caller sent"


@pytest.mark.parametrize("name", sorted(_ALL_FUNCTIONS))
def test_without_vault_no_tool_reaches_another_vault(tenants: Path, name: str) -> None:
    app = _app()

    _failed, text = _as(("amber",), name, _required(app, name), app)

    _assert_clean(text)


@pytest.mark.parametrize("name", sorted(_ALL_FUNCTIONS))
def test_a_request_without_a_resolved_caller_is_refused(tenants: Path, name: str) -> None:
    app = _app()

    failed, text = _as(UNSET, name, _required(app, name), app)

    assert failed
    assert errors.E_SCOPE_REQUIRED in text or errors.E_TOOL_RETIRED in text
    _assert_clean(text)


def test_no_request_is_refused_over_http_and_open_over_stdio(tenants: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _request(None, no_request=True):
        failed, text = _invoke(_app(), "list_vaults", {})
    assert failed and errors.E_SCOPE_REQUIRED in text

    monkeypatch.setenv("MCP_TRANSPORT", "stdio")
    settings.reset_current()
    with _request(None, no_request=True):
        failed, text = _invoke(_app(), "list_vaults", {})
    assert not failed
    assert [v["slug"] for v in json.loads(text)["vaults"]] == ["amber", "cobalt"]


def test_an_unscoped_caller_sees_every_vault(tenants: Path) -> None:
    failed, text = _as(None, "list_vaults", {})
    assert not failed
    assert [v["slug"] for v in json.loads(text)["vaults"]] == ["amber", "cobalt"]

    failed, text = _as(None, "search", {"query": "gateway", "vault": "cobalt"})
    assert not failed
    assert MARK in text


def test_list_vaults_shows_the_callers_own_default(tenants: Path) -> None:
    _failed, text = _as(("cobalt",), "list_vaults", {})

    listed = json.loads(text)
    assert listed["default"] == "cobalt"
    assert [(v["slug"], v["default"]) for v in listed["vaults"]] == [("cobalt", True)]


def test_a_caller_of_the_other_vault_gets_it_by_default(tenants: Path) -> None:
    failed, text = _as(("cobalt",), "search", {"query": "gateway"})

    assert not failed, text
    assert MARK in text


def test_a_chunk_id_or_path_of_another_vault_does_not_resolve(tenants: Path) -> None:
    hits = server.registry().get("cobalt").indexer.store.file_hashes()
    path = next(p for p in hits if "Ledger" in p)
    chunk_id = server.pointers.chunk_id(server.pointers.doc_id(path), 0)

    for arguments in ({"chunk_id": chunk_id}, {"file_path": path}):
        failed, text = _as(("cobalt",), "get_document", arguments)
        assert not failed and f"{MARK}-tag" in text, text

        failed, text = _as(("amber",), "get_document", arguments)
        assert failed, text
        assert f"{MARK}-tag" not in text


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("search", {"query": f"{MARK} balance gateway", "limit": 20}),
        ("search_deep", {"query": f"{MARK} balance gateway"}),
        ("context_pack", {"query": f"{MARK} balance gateway"}),
        ("search_by_metadata", {"type": "service"}),
        ("get_related", {"file_path": "Services/Gateway.md"}),
        ("find_path", {"from_path": "Services/Gateway.md", "to_path": "Services/Login.md"}),
        ("get_impact", {"file_path": "Services/Login.md"}),
        ("suggest_links", {"min_shared": 1}),
        ("get_document", {"file_path": "Services/Leak.md"}),
        ("get_flow", {"provider": "leaky"}),
        ("reindex", {"force": True}),
    ],
)
def test_results_of_a_scoped_caller_hold_nothing_of_another_vault(
    tenants: Path, name: str, arguments: dict[str, Any]
) -> None:
    app = _app()
    accepted = app._tool_manager.get_tool(name).parameters["properties"]
    assert set(arguments) <= set(accepted), sorted(accepted)

    _failed, text = _as(("amber",), name, arguments, app)

    # The query and the provider are echoed back; everything else must be free of the other vault.
    _assert_clean(text.replace(str(arguments.get("query", "\0")), ""))


def test_an_admin_of_one_vault_reindexes_only_that_vault(tenants: Path) -> None:
    failed, text = _as(("cobalt",), "reindex", {})
    assert not failed, text
    assert json.loads(text)["vault"] == "cobalt"

    failed, text = _as(("cobalt",), "reindex", {"vault": "amber"})
    assert failed and errors.E_VAULT_UNKNOWN in text


# ---------------------------------------------------------------------------
# Errors that name vaults
# ---------------------------------------------------------------------------


def test_a_disabled_feature_names_only_the_callers_vaults(tenants: Path) -> None:
    failed, text = _as(("amber",), "get_stale_docs", {})

    assert failed and errors.E_FEATURE_DISABLED in text
    _assert_clean(text)


def test_an_unregistered_tool_names_only_the_callers_vaults(tenants: Path) -> None:
    app = server.KnowledgeMCP("bare-probe")

    failed, scoped = _as(("amber",), "get_stale_docs", {}, app)
    _failed, unscoped = _as(None, "get_stale_docs", {}, app)

    assert failed and errors.E_FEATURE_DISABLED in scoped
    _assert_clean(scoped)
    assert "cobalt" in unscoped


# ---------------------------------------------------------------------------
# Memory, resources, links, the choke point
# ---------------------------------------------------------------------------


def test_a_scoped_caller_never_reads_memory(tenants: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    read: list[str] = []

    def _memory(rt: Any, query: str) -> list[dict[str, Any]]:
        read.append(rt.spec.slug)
        return []

    monkeypatch.setattr(server, "_pack_memory_items", _memory)

    failed, text = _as(("amber",), "context_pack", {"query": "gateway", "include_memories": True})

    assert not failed, text
    assert read == []
    assert json.loads(text)["degraded"] == [{"source": "memory", "code": errors.E_SCOPE_REQUIRED}]

    _as(None, "context_pack", {"query": "gateway", "include_memories": True})
    assert read == ["amber"]


def test_no_resource_or_prompt_is_registered() -> None:
    assert asyncio.run(server.mcp.list_resources()) == []
    assert asyncio.run(server.mcp.list_resource_templates()) == []
    assert asyncio.run(server.mcp.list_prompts()) == []


def test_links_leaving_the_vault_are_not_read(tenants: Path) -> None:
    amber = tenants / "amber"
    listed = {p.relative_to(amber).as_posix() for p in vault_source.DirectoryVaultSource(amber).markdown_files()}

    expected = {"Services/Gateway.md", "Services/Login.md", "Services/Alias.md"}
    assert listed == expected
    assert vault_lint.lint(amber, contained=True).files == len(expected)
    assert set(server.registry().get("amber").indexer.store.file_hashes()) == expected


def test_only_the_registry_functions_reach_the_unfiltered_registry() -> None:
    tree = ast.parse(Path(server.__file__).read_text(encoding="utf-8"))
    users = {
        function.name
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.Name) and node.id in {"_registry", "_base_registry"}
    }

    assert users == {"registry", "_base_registry", "set_registry", "_record_count", "_after_refresh", "_after_pull", "_reindex_blocking"}


# ---------------------------------------------------------------------------
# Over HTTP
# ---------------------------------------------------------------------------


@contextmanager
def _serving() -> Iterator[str]:
    app = server.KnowledgeMCP("isolation-http", host="0.0.0.0")
    server.register_tools(app, structured=False, profile="legacy")
    asgi = server.http_app(app)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    uv = uvicorn.Server(uvicorn.Config(asgi, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=uv.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not uv.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        uv.should_exit = True
        thread.join(timeout=15)
        sock.close()


async def _session_calls(base: str, who: str, calls: list[tuple[str, dict[str, Any]]]) -> list[str]:
    async with httpx.AsyncClient(headers=_auth(who), timeout=httpx.Timeout(120)) as http:
        async with streamable_http_client(f"{base}/mcp", http_client=http) as (read, write, _session_id):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return [_text(await session.call_tool(name, args)) for name, args in calls]


def test_over_http_every_listed_tool_stays_inside_the_callers_vault(tenants: Path) -> None:
    app = _app()

    async def _run(base: str) -> list[str]:
        async with httpx.AsyncClient(headers=_auth("amberadm"), timeout=httpx.Timeout(120)) as http:
            async with streamable_http_client(f"{base}/mcp", http_client=http) as (read, write, _session_id):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    out = []
                    for tool in (await session.list_tools()).tools:
                        args = _required(app, tool.name)
                        if tool.name not in _WITHOUT_VAULT:
                            args["vault"] = "cobalt"
                        out.append(_text(await session.call_tool(tool.name, args)))
                    return out

    with _serving() as base:
        answers = asyncio.run(_run(base))

    assert answers
    for answer in answers:
        assert MARK not in answer
        assert answer.count("cobalt") <= 1, answer


def test_concurrent_callers_never_mix(tenants: Path) -> None:
    calls = [("search", {"query": "gateway login"})] * 8

    async def _both(base: str) -> tuple[list[str], list[str]]:
        amber, cobalt = await asyncio.gather(
            _session_calls(base, "amber", calls), _session_calls(base, "cobalt", calls)
        )
        return amber, cobalt

    with _serving() as base:
        amber, cobalt = asyncio.run(_both(base))

    for answer in amber:
        _assert_clean(answer)
    for answer in cobalt:
        assert MARK in answer


def _rpc(method: str, params: dict[str, Any] | None = None, request_id: int | None = 1) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if request_id is not None:
        message["id"] = request_id
    return message


def _headers(who: str, session_id: str | None = None) -> dict[str, str]:
    headers = {**_auth(who), "Accept": "application/json, text/event-stream"}
    if session_id is not None:
        headers["mcp-session-id"] = session_id
    return headers


def _open_session(base: str, who: str) -> str:
    opened = httpx.post(
        f"{base}/mcp",
        headers=_headers(who),
        json=_rpc(
            "initialize",
            {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "probe", "version": "0"}},
        ),
    )
    assert opened.status_code == 200
    session_id = opened.headers["mcp-session-id"]
    httpx.post(
        f"{base}/mcp", headers=_headers(who, session_id), json=_rpc("notifications/initialized", request_id=None)
    )
    return session_id


_SEARCH = _rpc("tools/call", {"name": "search", "arguments": {"query": "gateway"}}, 7)


@pytest.mark.parametrize("intruder", ["cobalt", "ops", "amberadm"])
def test_a_session_serves_only_the_caller_that_opened_it(tenants: Path, intruder: str) -> None:
    with _serving() as base:
        session_id = _open_session(base, "amber")
        url = f"{base}/mcp"
        posted = httpx.post(url, headers=_headers(intruder, session_id), json=_SEARCH)
        streamed = httpx.get(url, headers=_headers(intruder, session_id))
        deleted = httpx.delete(url, headers=_headers(intruder, session_id))
        unknown = httpx.post(url, headers=_headers("amber", "f" * 32), json=_SEARCH)
        owner = httpx.post(url, headers=_headers("amber", session_id), json=_SEARCH)

    assert [posted.status_code, streamed.status_code, deleted.status_code, unknown.status_code] == [404] * 4
    assert owner.status_code == 200
    assert "Gateway" in owner.text
    _assert_clean(owner.text)


def test_a_reused_request_id_cannot_take_an_answer_in_flight(tenants: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started, release = threading.Event(), threading.Event()
    original = server._search_impl

    def _slow(*args: Any, **kwargs: Any) -> Any:
        started.set()
        release.wait(15)
        return original(*args, **kwargs)

    monkeypatch.setattr(server, "_search_impl", _slow)
    answers: list[httpx.Response] = []

    with _serving() as base:
        session_id = _open_session(base, "amber")
        url = f"{base}/mcp"
        owner = threading.Thread(
            target=lambda: answers.append(
                httpx.post(url, headers=_headers("amber", session_id), json=_SEARCH, timeout=60)
            )
        )
        owner.start()
        assert started.wait(15)
        intruder = httpx.post(url, headers=_headers("cobalt", session_id), json=_SEARCH, timeout=60)
        release.set()
        owner.join(60)

    assert intruder.status_code == 404
    assert answers[0].status_code == 200
    assert "Gateway" in answers[0].text


def test_the_webhook_refuses_a_caller_that_cannot_see_the_default_vault(
    tenants: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs: list[bool] = []

    async def _record(indexer: Any, force: bool = False, **_kwargs: Any) -> None:
        runs.append(force)

    monkeypatch.setattr(webhook, "_run_reindex_async", _record)

    with _serving() as base:
        url = f"{base}/webhook/reindex?target=vault&force=true"
        answers = {who: httpx.post(url, headers=_auth(who)) for who in ("cobaltadm", "amberadm", "ops", "amber")}
        health = httpx.get(f"{base}/health")

    assert {who: r.status_code for who, r in answers.items()} == {
        "cobaltadm": 403,
        "amberadm": 202,
        "ops": 202,
        "amber": 403,
    }
    assert "amber" not in answers["cobaltadm"].text
    assert runs == [True, True]
    _assert_clean(health.text)


def _signed(who: str, body: bytes) -> dict[str, str]:
    digest = hmac.new(_fake(who).encode(), body, hashlib.sha256).hexdigest()
    return {"X-Hub-Signature-256": f"sha256={digest}"}


def test_each_git_vault_has_its_own_webhook(tenants: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runs: list[Path] = []

    async def _record(indexer: Any, force: bool = False, **_kwargs: Any) -> None:
        runs.append(indexer.vault_path)

    monkeypatch.setattr(webhook, "_run_reindex_async", _record)
    manifest = tenants / "vaults.yaml"
    for slug in ("amber", "cobalt"):
        git = f"    repo: file:///nowhere/{slug}\n    webhook: {{secret_env: ISO_HOOK_{slug.upper()}}}\n"
        manifest.write_text(manifest.read_text().replace(f"  - slug: {slug}\n", f"  - slug: {slug}\n{git}"))
        monkeypatch.setenv(f"ISO_HOOK_{slug.upper()}", _fake(f"hook-{slug}"))
    settings.reset_current()
    server.registry().close()
    server.set_registry(None)
    body = b'{"ref":"refs/heads/main"}'

    with _serving() as base:

        def _post(slug: str, headers: dict[str, str]) -> httpx.Response:
            return httpx.post(f"{base}/webhook/reindex/{slug}", content=body, headers=headers)

        own = _post("cobalt", _signed("hook-cobalt", body))
        refused = [_post(slug, _signed("hook-amber", body)) for slug in ("cobalt", "nowhere")]
        foreign = [_post(slug, _auth("cobaltadm")) for slug in ("amber", "nowhere")]
        manual = _post("cobalt", _auth("cobaltadm"))
        reader = _post("cobalt", _auth("cobalt"))

    assert [own.status_code, manual.status_code, reader.status_code] == [202, 202, 403]
    assert [r.status_code for r in refused] == [401, 401]
    assert refused[0].text == refused[1].text
    assert [r.status_code for r in foreign] == [403, 403]
    assert foreign[0].text == foreign[1].text
    assert runs == [tenants / "cobalt"] * 2


# ---------------------------------------------------------------------------
# Without vaults: every key mode keeps full access
# ---------------------------------------------------------------------------

_READ_VARIABLE, _ADMIN_VARIABLE = "MCP_API_KEY", "MCP_ADMIN_KEY"

#: id -> (variables set, whether vaults.yaml declares a bearer without vaults for each)
_MODES: dict[str, tuple[tuple[str, ...], bool]] = {
    "read-only-variable": ((_READ_VARIABLE,), False),
    "both-variables": ((_READ_VARIABLE, _ADMIN_VARIABLE), False),
    "admin-variable-only": ((_ADMIN_VARIABLE,), False),
    "bearers-without-vaults": ((_READ_VARIABLE, _ADMIN_VARIABLE), True),
}


def _declare(entry_id: str, variable: str, scopes: str, vaults: str = "") -> str:
    entry = f"  - id: {entry_id}\n    token_env: {variable}\n    scopes: {scopes}\n"
    return entry + (f"    vaults: {vaults}\n" if vaults else "")


@contextmanager
def _server_over(manifest: Path, monkeypatch: pytest.MonkeyPatch, variables: tuple[str, ...]) -> Iterator[str]:
    """``_serving`` over the registry of ``manifest``; each variable holds the fake value of its own name."""
    monkeypatch.setenv("MCP_TRANSPORT", "http")
    monkeypatch.setenv("KNOWLEDGE_VAULTS", str(manifest))
    monkeypatch.setenv("VAULT_PATH", "")
    for variable in variables:
        monkeypatch.setenv(variable, _fake(variable))
    settings.reset_current()
    original = server._registry
    server.set_registry(None)
    for slug in ("amber", "cobalt"):
        rt = server.registry().get(slug)
        rt.indexer.index(force=False, target="vault")
        rt.index_state["ready"] = True
    try:
        with _serving() as base:
            yield base
    finally:
        server.registry().close()
        server.set_registry(original)


def _assert_full_access(base: str, who: str) -> None:
    listed, searched = asyncio.run(
        _session_calls(base, who, [("list_vaults", {}), ("search", {"query": "gateway", "vault": "cobalt"})])
    )
    assert [v["slug"] for v in json.loads(listed)["vaults"]] == ["amber", "cobalt"]
    assert MARK in searched


def _status(base: str, who: str | None) -> int:
    headers = _headers(who) if who else {"Accept": "application/json, text/event-stream"}
    return httpx.post(f"{base}/mcp", json=_rpc("ping"), headers=headers).status_code


@pytest.mark.parametrize("mode", sorted(_MODES))
def test_without_vaults_every_key_mode_keeps_full_access(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    variables, declared = _MODES[mode]
    manifest = _manifest(tmp_path)
    head = manifest.read_text().split("bearers:\n")[0]
    if declared:
        head += "bearers:\n" + "".join(
            _declare(f"entry-{index}", variable, "[read, admin]") for index, variable in enumerate(variables)
        )
    manifest.write_text(head)

    with _server_over(manifest, monkeypatch, variables) as base:
        for variable in variables:
            _assert_full_access(base, variable)
        assert _status(base, None) == 401
        assert _status(base, "stranger") == 401


def test_the_owners_variables_keep_full_access_beside_tenants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recipe of the runbook: one unlimited entry per existing variable, one limited entry per tenant."""
    manifest = _manifest(tmp_path)
    head = manifest.read_text().split("bearers:\n")[0]
    tenant = "ISO_COBALT"
    manifest.write_text(
        head
        + "bearers:\n"
        + _declare("owner-read", _READ_VARIABLE, "[read]")
        + _declare("owner-admin", _ADMIN_VARIABLE, "[read, admin]")
        + _declare("cobalt", tenant, "[read]", "[cobalt]")
    )

    with _server_over(manifest, monkeypatch, (_READ_VARIABLE, _ADMIN_VARIABLE, tenant)) as base:
        _assert_full_access(base, _READ_VARIABLE)
        _assert_full_access(base, _ADMIN_VARIABLE)
        (listed,) = asyncio.run(_session_calls(base, tenant, [("list_vaults", {})]))
        (reindexed,) = asyncio.run(_session_calls(base, _ADMIN_VARIABLE, [("reindex", {"vault": "amber"})]))

    assert [v["slug"] for v in json.loads(listed)["vaults"]] == ["cobalt"]
    assert json.loads(reindexed)["vault"] == "amber"


def test_a_tenant_vault_cannot_choose_its_memory_project_or_variable(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path)
    for slug in ("amber", "cobalt"):
        with (tmp_path / slug / "vault.yaml").open("a") as handle:
            handle.write("memory: {project: borrowed}\nembedding: {key_env: BORROWED_VARIABLE}\n")

    def _load() -> tuple[dict[str, Any], list[str]]:
        specs, warnings = settings.parse_vaults_file(manifest, {})
        return {spec.slug: spec for spec in specs}, warnings

    def _chosen(spec: Any) -> tuple[str | None, str]:
        return spec.memory_project, spec.embeddings.key_env

    specs, warnings = _load()
    assert [_chosen(spec) for spec in specs.values()] == [(None, "OPENAI_API_KEY")] * 2
    assert sum(w.startswith(errors.W_VAULT_MANIFEST_IGNORED) for w in warnings) == 2

    pins = "    memory: {project: pinned}\n    embeddings: {key_env: PINNED_VARIABLE}\n"
    manifest.write_text(manifest.read_text().replace("  - slug: cobalt\n", "  - slug: cobalt\n" + pins))
    pinned, _warnings = _load()
    assert _chosen(pinned["cobalt"]) == ("pinned", "PINNED_VARIABLE")

    manifest.write_text(manifest.read_text().replace("    vaults: [amber]\n", "").replace("    vaults: [cobalt]\n", ""))
    unlimited, warnings = _load()
    assert _chosen(unlimited["amber"]) == ("borrowed", "BORROWED_VARIABLE")
    assert not any(w.startswith(errors.W_VAULT_MANIFEST_IGNORED) for w in warnings)


# ---------------------------------------------------------------------------
# One clone: a whole-repository vault with tenant folders served inside it
# ---------------------------------------------------------------------------

#: Only the content of the sibling tenant carries it, never a link to it.
SIBLING = "qqsiblingbalance"


@pytest.fixture
def nested(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """``whole`` is the clone; ``tone`` and ``ttwo`` are folders inside it."""
    clone = tmp_path / "clone"
    one, two = clone / "Tenants/tone", clone / "Tenants/ttwo"
    links = "[[../ttwo/Plan]] [[Tenants/ttwo/Plan]] [[Plan]] [[Handbook]]"
    _write(clone / "vault.yaml", "slug: whole\n")
    _write(clone / "Handbook.md", _note("Handbook", "owner-tag", f"gateway {SIBLING} handbook."))
    _write(one / "vault.yaml", "slug: tone\nfeatures: [flows]\n")
    _write(one / "Start.md", _note("Start", "one-tag", f"gateway login. See {links}."))
    _write(two / "vault.yaml", "slug: ttwo\n")
    _write(two / "Plan.md", _note("Plan", "two-tag", f"gateway {SIBLING} figures."))
    _write(two / "Flow - sibling.md", f"# Flow\n\n1. {SIBLING} step\n")
    (one / "Linked.md").symlink_to(Path("../ttwo/Plan.md"))
    (one / "LinkedDir").symlink_to(Path("../ttwo"), target_is_directory=True)
    (one / "Up.md").symlink_to(Path("../../Handbook.md"))
    manifest = _write(
        tmp_path / "vaults.yaml",
        f"version: 1\ndata_dir: {tmp_path / 'data'}\nvaults:\n"
        f"  - slug: whole\n    path: {clone}\n    default: true\n"
        f"  - slug: tone\n    path: {one}\n"
        f"  - slug: ttwo\n    path: {two}\n",
    )
    monkeypatch.setenv("MCP_TRANSPORT", "http")
    monkeypatch.setenv("KNOWLEDGE_VAULTS", str(manifest))
    monkeypatch.setenv("VAULT_PATH", "")
    settings.reset_current()
    original = server._registry
    server.set_registry(None)
    for slug in ("whole", "tone", "ttwo"):
        rt = server.registry().get(slug)
        rt.indexer.index(force=False, target="vault")
        rt.index_state["ready"] = True
    try:
        yield clone
    finally:
        server.registry().close()
        server.set_registry(original)


_OUTWARD = ["../ttwo/Plan.md", "../../Handbook.md", "Linked.md", "LinkedDir/Plan.md", "Up.md", "Tenants/ttwo/Plan.md"]


@pytest.mark.parametrize("path", [*_OUTWARD, "absolute"])
def test_a_path_into_a_sibling_folder_is_outside_the_vault(nested: Path, path: str) -> None:
    if path == "absolute":
        path = str(nested / "Tenants/ttwo/Plan.md")
    app = _app()

    for name, arguments in (
        ("get_document", {"file_path": path}),
        ("get_related", {"file_path": path}),
        ("get_impact", {"file_path": path}),
        ("find_path", {"from_path": "Start.md", "to_path": path}),
    ):
        _failed, text = _as(("tone",), name, arguments, app)
        assert SIBLING not in text, (name, text)
    failed, _text_of = _as(("tone",), "get_document", {"file_path": path}, app)
    assert failed


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("search", {"query": "gateway figures handbook", "limit": 20}),
        ("search_deep", {"query": "gateway figures handbook"}),
        ("context_pack", {"query": "gateway figures handbook"}),
        ("search_by_metadata", {"type": "service"}),
        ("get_related", {"file_path": "Start.md"}),
        ("get_impact", {"file_path": "Start.md"}),
        ("get_flow", {"provider": "sibling"}),
        ("reindex", {"force": True}),
    ],
)
def test_wiki_links_and_search_stay_inside_the_folder(nested: Path, name: str, arguments: dict[str, Any]) -> None:
    _failed, text = _as(("tone",), name, arguments)

    assert SIBLING not in text, text


def test_the_whole_repository_vault_still_sees_every_folder(nested: Path) -> None:
    failed, text = _as(("whole",), "get_document", {"file_path": "Tenants/ttwo/Plan.md"})

    assert not failed and SIBLING in text
    assert set(server.registry().get("tone").indexer.store.file_hashes()) == {"Start.md"}


def test_a_scan_prefix_cannot_climb_into_a_sibling_folder(nested: Path) -> None:
    (nested / "Tenants/ttwo/Plan.md").write_text("---\nconfluence_id: 42\n---\nbody\n", encoding="utf-8")

    found = confluence_sync._scan_vault_confluence_ids("../ttwo/", vault_path=nested / "Tenants/tone")

    assert found == {}


def test_the_filtered_view_follows_the_registry(nested: Path) -> None:
    base = server.registry()
    view = base.view(("tone", "later"))
    assert view.slugs() == ("tone",)

    base._specs["later"] = replace(base.spec("tone"), slug="later")

    assert view.slugs() == ("tone", "later")
    del base._specs["later"]


# ---------------------------------------------------------------------------
# Settings and doctor
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["[]", "amber", "[amber, amber]", "[nowhere]", "[1]", "null", "{amber: true}"],
)
def test_an_invalid_vaults_value_stops_startup(tmp_path: Path, value: str) -> None:
    manifest = _manifest(tmp_path)
    manifest.write_text(manifest.read_text().replace("vaults: [amber]", f"vaults: {value}", 1))

    with pytest.raises(errors.KnowledgeConfigError) as exc_info:
        settings.parse_vaults_file(manifest, {})

    assert exc_info.value.code == errors.E_MANIFEST_INVALID
    assert "bearers[0].vaults" in exc_info.value.message


def test_doctor_lists_vaults_and_warns_about_unscoped_callers(
    tenants: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "load_dotenv", lambda *_a, **_k: False)
    monkeypatch.setattr(cli, "PROJECT_ROOT", tenants)
    monkeypatch.setenv("HOME", str(tenants / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tenants / "xdg"))

    cli.main(["doctor", "--vaults", str(tenants / "vaults.yaml")])
    out = capsys.readouterr().out
    report = json.loads(out)

    rows = {row["id"]: row.get("vaults") for row in report["auth"]["principals"]}
    assert rows == {
        "amber": ["amber"],
        "cobalt": ["cobalt"],
        "amberadm": ["amber"],
        "cobaltadm": ["cobalt"],
        "ops": None,
    }
    assert errors.W_BEARER_UNSCOPED in out
    for who in CALLERS:
        assert _fake(who) not in out
