"""Tenant folders of a repository vault and the signed tokens that open them."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import shutil
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from mcp.server.lowlevel.server import request_ctx
from mcp.shared.context import RequestContext
from starlette.requests import Request

from knowledge import auth, errors, indexer, registry, server, settings, tokens, webhook

from test_tenant_isolation import (
    _ALL_FUNCTIONS,
    _WITHOUT_VAULT,
    _app,
    _auth,
    _fake,
    _invoke,
    _note,
    _required,
    _serving,
    _write,
)

#: Content only the parent and the other tenant hold.
MARK_TEXT = "qqgloexfigures"

_FIRST, _SECOND = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()


def _public(pair: Ed25519PrivateKey) -> str:
    encoding, form = serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    return pair.public_key().public_bytes(encoding, form).decode("ascii")


def _sign(vault: Any, *, signer: Any = _FIRST, kid: str = "k1", alg: str = "EdDSA", **claims: Any) -> str:
    now = int(time.time())
    body = {"iss": "acme-saas", "aud": "knowledge", "iat": now, "exp": now + 300, "vault": vault, **claims}
    return jwt.encode(body, signer, algorithm=alg, headers={"kid": kid})


def _manifest(tmp_path: Path, clone: Path, *, extra: str = "") -> Path:
    keys = "".join(f"      - kid: k{n}\n        public_key_env: ISO_PUB_{n}\n" for n in (1, 2))
    return _write(
        tmp_path / "vaults.yaml",
        f"version: 1\ndata_dir: {tmp_path / 'data'}\nvaults:\n"
        f"  - slug: whole\n    path: {clone}\n    default: true\n    repo: file:///nowhere/whole\n"
        f"    tenant_root: Tenants\n{extra}"
        "issuers:\n  - id: saas\n    issuer: acme-saas\n    audience: knowledge\n    tenants_of: whole\n"
        f"    keys:\n{keys}",
    )


@pytest.fixture
def clone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    root = tmp_path / "clone"
    _write(root / "vault.yaml", "slug: whole\nfeatures: [flows, governance]\n")
    _write(root / "Handbook.md", _note("Handbook", "owner-tag", f"gateway {MARK_TEXT} handbook."))
    _write(root / "Tenants/acme/Start.md", _note("Start", "one-tag", "gateway login. [[Plan]] [[Handbook]]"))
    _write(root / "Tenants/globex/Plan.md", _note("Plan", "two-tag", f"gateway {MARK_TEXT} figures."))
    _write(root / "Tenants/_template/Seed.md", _note("Seed", "seed", "gateway seed."))
    _write(root / "Tenants/Upper/Seed.md", _note("Seed", "seed", "gateway seed."))
    (root / "Tenants/linked").symlink_to(Path(".."), target_is_directory=True)
    monkeypatch.setenv("MCP_TRANSPORT", "http")
    monkeypatch.setenv("KNOWLEDGE_VAULTS", str(_manifest(tmp_path, root)))
    monkeypatch.setenv("VAULT_PATH", "")
    monkeypatch.setenv("ISO_PUB_1", _public(_FIRST))
    monkeypatch.setenv("ISO_PUB_2", _public(_SECOND))
    settings.reset_current()
    original = server._registry
    server.set_registry(None)
    for slug in ("whole", "acme", "globex"):
        rt = server.registry().get(slug)
        rt.indexer.index(force=False, target="vault")
        rt.index_state["ready"] = True
    try:
        yield root
    finally:
        server.registry().close()
        server.set_registry(original)


@contextmanager
def _tenant(slug: str) -> Iterator[None]:
    """The request context the middleware leaves for a signed caller of ``slug``."""
    state = {
        "knowledge_principal": "saas",
        "knowledge_scopes": frozenset({"read"}),
        "knowledge_vaults": (slug,),
        "knowledge_tenant_of": "whole",
    }
    request = Request({"type": "http", "headers": [], "state": state})
    context = RequestContext(request_id=1, meta=None, session=None, lifespan_context={}, request=request)
    mark = request_ctx.set(context)
    try:
        yield
    finally:
        request_ctx.reset(mark)


def _call(slug: str, name: str, arguments: dict[str, Any], app: Any = None) -> tuple[bool, str]:
    app = app or _app()
    with _tenant(slug):
        return _invoke(app, name, arguments)


def test_only_real_folders_with_valid_slugs_are_tenants(clone: Path) -> None:
    assert server.registry().slugs() == ("whole", "acme", "globex")
    assert set(server.registry().get("acme").indexer.store.file_hashes()) == {"Start.md"}


@pytest.mark.parametrize("slug", ["acme", "nobody", "whole"])
@pytest.mark.parametrize("name", sorted(set(_ALL_FUNCTIONS) - _WITHOUT_VAULT))
def test_no_tool_takes_a_signed_caller_outside_its_folder(clone: Path, slug: str, name: str) -> None:
    app = _app()
    args = _required(app, name)

    for vault in (None, "globex"):
        _failed, text = _call(slug, name, args if vault is None else {**args, "vault": vault}, app)
        assert MARK_TEXT not in text, text
    _failed, foreign = _call(slug, name, {**args, "vault": "globex"}, app)
    _failed, missing = _call(slug, name, {**args, "vault": "nowhere"}, app)
    assert foreign.replace("globex", "nowhere") == missing


@pytest.mark.parametrize("slug", ["nobody", "whole"])
def test_a_slug_without_a_folder_is_an_empty_vault_and_writes_nothing(clone: Path, slug: str) -> None:
    failed, text = _call(slug, "search", {"query": "gateway"})

    assert not failed and MARK_TEXT not in text and "Start.md" not in text
    assert not (clone.parent / "data/tenants/whole" / slug).exists()


def test_a_new_folder_is_served_after_a_refresh_and_a_removed_one_answers_empty(clone: Path) -> None:
    reg = server._base_registry()
    _write(clone / "Tenants/initech/Note.md", _note("Note", "three", "gateway initech."))
    server._refresh_children(reg, "whole")
    _failed, served = _call("initech", "search", {"query": "gateway"})
    assert "Note.md" in served

    (clone / "Tenants/initech/Note.md").unlink()
    (clone / "Tenants/initech").rmdir()
    server._refresh_children(reg, "whole")
    _failed, replayed = _call("initech", "search", {"query": "gateway"})

    assert "Note.md" not in replayed
    assert not (clone.parent / "data/tenants/whole/initech").exists()


def test_a_missing_checkout_removes_nothing(clone: Path) -> None:
    reg = server._base_registry()
    clone.rename(clone.parent / "moved")

    server._refresh_children(reg, "whole")

    assert reg.slugs() == ("whole", "acme", "globex")
    assert (clone.parent / "data/tenants/whole/acme").exists()


def test_idle_tenant_runtimes_are_closed_and_reopened(clone: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = server._base_registry()
    monkeypatch.setattr(registry, "TENANT_IDLE_S", -1.0)

    reg.get("whole")

    assert reg.opened() == ("whole",)
    failed, text = _call("acme", "search", {"query": "gateway"})
    assert not failed and "Start.md" in text


def _unsigned(vault: str) -> str:
    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    now = int(time.time())
    claims = {"iss": "acme-saas", "aud": "knowledge", "iat": now, "exp": now + 60, "vault": vault}
    return f"{part({'alg': 'none', 'kid': 'k1'})}.{part(claims)}."


def _spliced() -> str:
    head, _body, mark = _sign("acme").split(".")
    return ".".join([head, _sign("globex").split(".")[1], mark])


def _symmetric() -> str:
    shared = "x" * 48
    return _sign("acme", signer=shared, alg="HS256")


def _ago(seconds: int) -> int:
    return int(time.time()) - seconds


_BAD = {
    "expired": lambda: _sign("acme", iat=_ago(900), exp=_ago(600)),
    "too-long": lambda: _sign("acme", exp=_ago(-3600)),
    "audience": lambda: _sign("acme", aud="other"),
    "issuer": lambda: _sign("acme", iss="other"),
    "future": lambda: _sign("acme", iat=_ago(-300), exp=_ago(-600)),
    "unknown-kid": lambda: _sign("acme", kid="k9"),
    "wrong-signer": lambda: _sign("acme", signer=_SECOND),
    "altered-slug": _spliced,
    "uppercase": lambda: _sign("Acme"),
    "traversal": lambda: _sign("../globex"),
    "trailing-newline": lambda: _sign("acme\n"),
    "list": lambda: _sign(["acme", "globex"]),
    "none-algorithm": lambda: _unsigned("acme"),
    "symmetric-algorithm": _symmetric,
    "garbage": lambda: "a.b.c",
}


@pytest.mark.parametrize("case", sorted(_BAD))
def test_a_bad_signed_value_resolves_to_nobody(clone: Path, case: str) -> None:
    assert tokens.resolve(_BAD[case](), settings.current().issuers) is None


def test_both_keys_of_a_rotation_are_accepted_read_only(clone: Path) -> None:
    for signed in (_sign("acme"), _sign("acme", signer=_SECOND, kid="k2")):
        resolved = tokens.resolve(signed, settings.current().issuers)
        assert resolved is not None
        principal, parent = resolved
        assert (principal.vaults, parent, principal.scopes) == (("acme",), "whole", frozenset({"read"}))


def test_over_http_signed_callers_and_the_owner_live_side_by_side(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("knowledge.config.MCP_API_KEY", _fake("owner"))
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    accept = {"Accept": "application/json, text/event-stream"}

    with _serving() as base:

        def _post(headers: dict[str, str]) -> int:
            return httpx.post(f"{base}/mcp", json=rpc, headers={**accept, **headers}).status_code

        def _bearer(value: str) -> dict[str, str]:
            return {"Authorization": "Bearer " + value}

        owner, tenant = _post(_auth("owner")), _post(_bearer(_sign("acme")))
        expired = _post(_bearer(_BAD["expired"]()))

    assert owner != 401 and tenant != 401 and expired == 401


def test_a_signed_caller_is_listed_only_the_tools_its_folder_turns_on(clone: Path) -> None:
    app = _app()
    with _tenant("acme"):
        names = {tool.name for tool in asyncio.run(app.list_tools())}

    assert "search" in names and not names & {"get_flow", "compare_flows", "get_stale_docs", "suggest_links"}


def test_an_index_built_under_older_file_rules_is_refreshed_before_serving(clone: Path) -> None:
    rt = server.registry().get("acme")
    stale = clone / "Tenants/acme/Stale.md"
    stale.write_text(_note("Stale", "one", "gateway stale."), encoding="utf-8")
    rt.indexer.index(force=False, target="vault")
    stale.unlink()
    rt.indexer.store.set_meta({"source_rules": "1"})
    rt.index_state["ready"] = False

    server._ensure_indexed(rt)

    assert set(rt.indexer.store.file_hashes()) == {"Start.md"}


def test_a_tenant_folder_cannot_be_the_default_vault(clone: Path, tmp_path: Path) -> None:
    _write(clone / "Tenants/acme/vault.yaml", "slug: acme\n")
    path = _manifest(tmp_path, clone, extra=f"  - slug: acme\n    path: {clone / 'Tenants/acme'}\n")
    text = path.read_text(encoding="utf-8").replace("    default: true\n", "")
    path.write_text(text.replace("Tenants/acme\n", "Tenants/acme\n    default: true\n"), encoding="utf-8")

    with pytest.raises(errors.KnowledgeConfigError) as raised:
        registry.parse_vaults_file(path)

    assert "cannot be the default" in str(raised.value)


def _link_acme_to_globex(clone: Path) -> None:
    shutil.rmtree(clone / "Tenants/acme")
    (clone / "Tenants/acme").symlink_to("globex", target_is_directory=True)


def test_a_folder_turned_into_a_link_is_not_read_before_any_resync(clone: Path) -> None:
    rt = server.registry().get("acme")
    _link_acme_to_globex(clone)

    assert server._read_body(rt, "Plan.md") is None
    assert rt.indexer.source.markdown_files() == []
    for name, args in (("get_document", {"file_path": "Plan.md"}), ("search", {"query": "gateway figures"})):
        _failed, text = _call("acme", name, args)
        assert MARK_TEXT not in text, text


def test_tenants_are_resynced_after_the_pull_even_if_the_parent_index_fails(clone: Path) -> None:
    class _Broken:
        def index(self, **_kwargs: Any) -> dict[str, int]:
            raise RuntimeError("boom")

    ran: list[str] = []
    webhook._run_reindex_job(
        _Broken(),
        vault_sync=lambda: True,
        after_pull=lambda: ran.append("pull"),
        after_refresh=lambda: ran.append("index"),
    )

    assert ran == ["pull", "index"]


@pytest.mark.parametrize("kind", ["dangling", "directory"])
def test_an_unreadable_markdown_entry_does_not_stop_an_index_run(clone: Path, kind: str) -> None:
    entry = clone / "Tenants/acme/odd.md"
    if kind == "dangling":
        entry.symlink_to("nothing.md")
    else:
        _write(entry / "inner.txt", "x")

    server.registry().get("whole").indexer.index(target="vault")
    server.registry().get("acme").indexer.index(target="vault")

    assert set(server.registry().get("acme").indexer.store.file_hashes()) == {"Start.md"}


def test_the_index_of_a_tenant_is_keyed_by_its_parent(clone: Path) -> None:
    assert server.registry().get("acme").spec.index_dir == clone.parent / "data/tenants/whole/acme"


def _restart() -> None:
    server.registry().close()
    server.set_registry(None)


def test_a_slug_reused_while_stopped_is_not_served_the_old_index(clone: Path) -> None:
    shutil.rmtree(clone / "Tenants/acme")
    _write(clone / "Tenants/acme/New.md", _note("New", "one", "gateway fresh."))
    _restart()

    rt = server.registry().get("acme")

    assert "Start.md" not in rt.indexer.store.file_hashes()
    _failed, text = _call("acme", "search", {"query": "gateway"})
    assert "New.md" in text and "Start.md" not in text


def test_an_orphan_index_is_deleted_by_a_later_refresh(clone: Path) -> None:
    shutil.rmtree(clone / "Tenants/acme")
    _restart()

    server._refresh_children(server._base_registry(), "whole")

    assert not (clone.parent / "data/tenants/whole/acme").exists()


def test_removing_the_last_folder_removes_every_tenant(clone: Path) -> None:
    reg = server._base_registry()
    shutil.rmtree(clone / "Tenants")

    server._refresh_children(reg, "whole")

    assert reg.slugs() == ("whole",)
    assert not (clone.parent / "data/tenants/whole/acme").exists()


def test_a_tenant_reindex_with_pull_resyncs_every_tenant(clone: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _pull(_self: Any) -> str:
        _write(clone / "Tenants/globex/Extra.md", _note("Extra", "two", "gateway extra."))
        return "pulled"

    monkeypatch.setattr(registry.VaultRuntime, "sync_vault_outcome", _pull)
    mark = server._current_vault.set("acme")
    try:
        server._reindex_blocking(pull=True)
    finally:
        server._current_vault.reset(mark)

    assert "Extra.md" in server.registry().get("globex").indexer.store.file_hashes()


def test_health_does_not_count_tenant_chunks(clone: Path) -> None:
    with _serving() as base:
        indexed = httpx.get(f"{base}/health").json()["indexed"]

    store = server.registry().get("whole").indexer.store
    assert indexed == len(store.chunks(["Handbook.md"]))


@pytest.mark.parametrize("exp", [float("inf"), float("nan"), 10**400])
def test_an_absurd_expiry_resolves_to_nobody(clone: Path, exp: float) -> None:
    assert tokens.resolve(_sign("acme", exp=exp), settings.current().issuers) is None


def test_an_idle_mcp_session_is_forgotten() -> None:
    sessions = auth._Sessions(idle_seconds=10.0, limit=2)
    sessions.open("a", ("one", None), now=0.0)

    assert sessions.owner("a", now=5.0) == ("one", None)
    assert sessions.owner("a", now=16.0) is None
    for n, name in enumerate(("b", "c", "d")):
        sessions.open(name, ("one", None), now=20.0 + n)
    assert sessions.owner("b", now=23.0) is None and sessions.owner("d", now=23.0) == ("one", None)


def test_the_compose_resolver_nests_only_inside_a_tenant_root(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[1] / "infra/resolve-vaults.py"
    spec = importlib.util.spec_from_file_location("resolve_vaults_probe", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    pair = [("whole", str(tmp_path)), ("acme", str(tmp_path / "Tenants/acme"))]

    module._check_overlap(pair, {"whole": "Tenants"})
    for roots in ({}, {"whole": "Other"}, {"acme": "Tenants"}):
        with pytest.raises(module.ResolveError):
            module._check_overlap(pair, roots)


def test_a_run_that_outlives_its_folder_writes_nothing_of_it(clone: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = server.registry().get("acme").indexer
    embed = old._embed

    def _swap_while_embedding(texts: list[str]) -> list[list[float]]:
        shutil.rmtree(clone / "Tenants/acme")
        _write(clone / "Tenants/acme/Start.md", _note("Start", "one", "gateway fresh."))
        # What the refresh does right after the pull; indexing waits for this run.
        server._sync_children(server._base_registry(), "whole", remove=True)
        return embed(texts)

    monkeypatch.setattr(old, "_embed", _swap_while_embedding)
    old.index(force=True, target="vault")

    store = server.registry().get("acme").indexer.store
    assert [body for _path, body in store.bodies() if "fresh" not in body] == []
    server._refresh_children(server._base_registry(), "whole")
    store = server.registry().get("acme").indexer.store
    assert [(path, "fresh" in body) for path, body in store.bodies()] == [("Start.md", True)]


def test_one_caller_cannot_evict_the_sessions_of_another() -> None:
    sessions = auth._Sessions(idle_seconds=100.0, limit=2)
    sessions.open("quiet", ("one", None), now=0.0)
    for n, name in enumerate(("b", "c", "d")):
        sessions.open(name, ("two", None), now=1.0 + n)

    assert sessions.owner("quiet", now=5.0) == ("one", None)
    assert sessions.owner("b", now=5.0) is None and sessions.owner("d", now=5.0) == ("two", None)


def test_a_huge_expiry_beside_a_fractional_issue_date_resolves_to_nobody(clone: Path) -> None:
    value = _sign("acme", exp=10**400, iat=time.time() - 0.5)

    assert tokens.resolve(value, settings.current().issuers) is None


def test_health_asks_the_store_for_tenant_chunks_in_batches(clone: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for n in range(620):
        _write(clone / f"Tenants/acme/n{n}.md", _note(f"n{n}", "one", "gateway."))
    store = server.registry().get("whole").indexer.store
    server.registry().get("whole").indexer.index(target="vault")
    chunks = store.chunks
    sizes: list[int] = []

    def _counted(paths: list[str]) -> Any:
        sizes.append(len(paths))
        return chunks(paths)

    monkeypatch.setattr(store, "chunks", _counted)
    with _serving() as base:
        indexed = httpx.get(f"{base}/health").json()["indexed"]

    assert max(sizes) <= 500 and indexed == len(chunks(["Handbook.md"]))


def test_a_new_folder_identity_alone_costs_no_embedding(clone: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server.registry().get("acme").indexer.index(target="vault")
    index_dir = server.registry().get("acme").spec.index_dir
    _restart()
    # What a reboot or a fresh clone leaves: the same files under another device and inode.
    (index_dir / "folder_id").write_text("0:0", encoding="ascii")
    (index_dir / "usage_stats.json").write_text("{}", encoding="utf-8")
    written: list[int] = []
    monkeypatch.setattr(indexer.VaultIndexer, "_write", lambda self, pending, existing: written.append(len(pending)))

    rt = server.registry().get("acme")
    server._ensure_indexed(rt)

    assert written == [] and rt.indexer.store.count() > 0
    assert (index_dir / "usage_stats.json").exists()
