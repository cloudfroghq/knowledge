"""Every tool that takes a path serves only what the index accepts as a note."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_tenant_folders import _call, clone  # noqa: F401 - the fixture of a parent with tenant folders
from test_tenant_isolation import _app, _invoke, _note, _write

from knowledge import server

#: Written in every file that must never come back.
HIDDEN = "qqneverserved"

REFUSED = [
    ".git/config",
    ".git/HEAD",
    ".GIT/config",
    "%2Egit/config",
    "%2e%67it/config",
    ".tenant",
    "Tenants/acme/.tenant",
    ".obsidian/Private.md",
    "vault.yaml",
    "VAULT.YAML",
    "notes.txt",
    "Handbook.MD",
    "handbook.md.",
    "./Handbook.md",
    "Tenants//acme/Start.md",
    "Tenants/acme/../../Handbook.md",
    "LinkToConfig.md",
    "LinkToHidden.md",
    "LinkToText.md",
    "linkeddir/Private.md",
    "hiddendir/Private.md",
    "Handbook.md\x00",
]


@pytest.fixture
def vault(clone: Path) -> Path:  # noqa: F811
    _write(clone / ".git/config", f"[remote]\nurl = https://user:{HIDDEN}@example.com/x.git\n")
    _write(clone / ".git/HEAD", HIDDEN)
    for folder in (clone, clone / "Tenants/acme"):
        _write(folder / ".tenant", HIDDEN)
    _write(clone / ".obsidian/Private.md", _note("Private", "t", f"gateway {HIDDEN}"))
    _write(clone / ".obsidian/Flow - Comet.md", f"1. gateway {HIDDEN}\n")
    _write(clone / "notes.txt", HIDDEN)
    (clone / "vault.yaml").write_text(f"slug: whole\nfeatures: [flows, governance]\n# {HIDDEN}\n", encoding="utf-8")
    (clone / "LinkToConfig.md").symlink_to(".git/config")
    (clone / "LinkToHidden.md").symlink_to(".obsidian/Private.md")
    (clone / "LinkToText.md").symlink_to("notes.txt")
    (clone / "linkeddir").symlink_to(".obsidian", target_is_directory=True)
    (clone / "hiddendir").symlink_to(".obsidian", target_is_directory=True)
    server.registry().get("whole").indexer.index(target="vault")
    return clone


def _read(path: str, slug: str | None = None, **more: Any) -> tuple[bool, str]:
    args = {"file_path": path, **more}
    return _invoke(_app(), "get_document", args) if slug is None else _call(slug, "get_document", args)


@pytest.mark.parametrize("path", [*REFUSED, "ABSOLUTE"])
def test_only_notes_are_read(vault: Path, path: str) -> None:
    if path == "ABSOLUTE":
        path = str(vault / "Handbook.md")
    failed, text = _read(path)
    _failed, missing = _read("Nothing.md")

    assert failed and HIDDEN not in text
    assert text.replace(repr(path), repr("Nothing.md")) == missing


@pytest.mark.parametrize("path", [".tenant", "../acme/.tenant", "../../.git/config"])
def test_a_signed_caller_reads_only_notes(vault: Path, path: str) -> None:
    failed, text = _read(path, "acme")

    assert failed and HIDDEN not in text


def test_notes_are_still_read(vault: Path) -> None:
    assert not _read("Handbook.md")[0]
    assert not _read("Tenants/acme/Start.md")[0]
    assert not _read("Start.md", "acme")[0]


def test_nothing_that_is_not_a_note_is_indexed(vault: Path) -> None:
    store = server.registry().get("whole").indexer.store

    assert not [path for path in store.file_hashes() if path.startswith(("Link", "linkeddir", "hiddendir", "."))]
    assert not [body for _path, body in store.bodies() if HIDDEN in body]


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("get_related", {"file_path": ".git/config"}),
        ("get_impact", {"file_path": "LinkToHidden.md"}),
        ("find_path", {"from_path": "LinkToConfig.md", "to_path": ".obsidian/Private.md"}),
        ("get_flow", {"provider": "Comet"}),
        ("search", {"query": HIDDEN, "mode": "keyword"}),
        ("context_pack", {"query": f"gateway {HIDDEN}"}),
    ],
)
def test_no_other_tool_shows_a_file_that_is_no_note(vault: Path, name: str, args: dict[str, Any]) -> None:
    _failed, text = _invoke(_app(), name, args)

    for echoed in (HIDDEN, f"gateway {HIDDEN}"):
        text = text.replace(f'"query":"{echoed}"', "")
    assert f"gateway {HIDDEN}" not in text
    assert f"user:{HIDDEN}" not in text


def test_the_generic_compose_passes_the_issuer_key_and_the_manifest() -> None:
    compose = (Path(__file__).parent.parent / "infra/compose.yml").read_text(encoding="utf-8")

    for name in ("KNOWLEDGE_VAULTS_YAML", "KNOWLEDGE_ISSUER_PUBLIC_KEY", "KNOWLEDGE_ISSUER_PUBLIC_KEY_NEXT"):
        assert f"      {name}: ${{{name}:-}}\n" in compose
