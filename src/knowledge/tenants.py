"""The vaults found in the ``tenant_root`` folder of a repository vault.

Each direct subfolder is a vault with its own index. The server writes its
spec: nothing in the folder chooses a feature, a memory project, an
integration, a judge or a key variable, and only the parent runs git.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

from knowledge import settings

log = logging.getLogger(__name__)

#: Directory, beside the parent's index directory, that holds the tenant indexes.
INDEX_DIR_NAME = settings.TENANTS_INDEX_DIR


#: File in a tenant's index directory that names the folder the index was built from.
FOLDER_ID_FILE = "folder_id"


def index_root(parent: settings.VaultSpec) -> Path:
    """Where the tenant indexes of ``parent`` live: two parents never share one."""
    return parent.index_dir.parent / INDEX_DIR_NAME / parent.slug


def folder_id(folder: Path) -> str:
    """What tells one folder at a path from the next one created there."""
    found = folder.lstat()
    return f"{found.st_dev}:{found.st_ino}"


def child_spec(parent: settings.VaultSpec, slug: str, folder: Path) -> settings.VaultSpec:
    """The vault over ``folder``: the parent's embeddings and excludes, nothing else of it."""
    return replace(
        parent,
        slug=slug,
        path=folder,
        is_default=False,
        index_dir=index_root(parent) / slug,
        chroma_dir=None,
        repo=None,
        git_auto_pull=False,
        deploy_key_env=None,
        webhook_secret_env=None,
        features=frozenset(),
        memory_project=None,
        name=None,
        integrations=MappingProxyType({}),
        memory_hub=None,
        rerank=settings.RerankSettings(),
        tenant_root=None,
        parent=parent.slug,
    )


def discover(parent: settings.VaultSpec) -> list[settings.VaultSpec] | None:
    """The tenant vaults on disk; ``None`` when ``tenant_root`` cannot be read.

    ``None`` and an empty list differ on purpose: only a folder that is there
    can say a tenant is gone, so a clone that failed removes nothing.
    """
    if parent.tenant_root is None or parent.path is None:
        return None
    base = parent.path.resolve()
    root = base / parent.tenant_root
    try:
        # git drops an empty directory: a checkout with files and no folder has no
        # tenants, while a missing or empty one says nothing about them.
        if not root.exists() and not root.is_symlink():
            return [] if any(base.iterdir()) else None
        if root.resolve() != root or not root.is_dir():
            return None
        entries = sorted(root.iterdir())
    except OSError:
        return None
    found: list[settings.VaultSpec] = []
    for folder in entries:
        slug = folder.name
        if slug.startswith(("_", ".")):
            continue
        # A linked folder would serve whatever it points at, the parent included.
        if folder.is_symlink() or not folder.is_dir() or not settings.SLUG_PATTERN.fullmatch(slug):
            log.warning("%s: %r under %s is not a tenant folder; skipped", parent.slug, slug, parent.tenant_root)
            continue
        found.append(child_spec(parent, slug, folder))
    return found
