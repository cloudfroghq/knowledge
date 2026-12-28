"""A vault read from a directory, behind :class:`~knowledge.ports.VaultSource`.

How the directory is kept fresh is injected: :class:`DirectoryVaultSource`
never runs git itself. Without a ``sync`` it reports that nothing was pulled.
"""

from __future__ import annotations

from pathlib import Path

from knowledge.ports import SYNC_PULLED, SYNC_SKIPPED_NO_REPO, SYNC_UP_TO_DATE, VaultSync


def is_hidden(relative: Path) -> bool:
    """Whether a vault-relative path crosses a segment that starts with ``.``.

    Dot-prefixed directories hold tooling, not curated content: ``.obsidian``,
    ``.git`` and the ``.claude`` tree of a context package under
    ``Contexts/<app>/``. The rule is the one ``vault-lint`` walks the vault
    with, so the indexer and the linter read the same set of notes.
    """
    return any(part.startswith(".") for part in relative.parts)


def stays_inside(path: Path, root: Path) -> bool:
    """Whether ``path``, symlinks resolved, is still under the already resolved ``root``.

    A link that leaves the vault would index, and serve, another vault's file.
    """
    try:
        return path.resolve().is_relative_to(root)
    except (OSError, RuntimeError):
        return False


def is_note(path: Path, base: Path, root: Path) -> bool:
    """Whether ``path``, a file under ``base``, is a note: what is indexed, and all that is ever served.

    A note is a regular ``.md`` file with no dot-prefixed segment whose real
    location, links resolved, is such a file too and stays under ``root``
    (``base`` resolved). A link to ``.git/config`` named ``x.md`` is not one.
    """
    try:
        relative = path.relative_to(base)
        target = path.resolve()
        if not path.is_file() or not target.is_relative_to(root):
            return False
    except (OSError, RuntimeError, ValueError):
        return False
    return all(p.suffix == ".md" and not is_hidden(p) for p in (relative, target.relative_to(root)))


def real_directory(root: Path) -> bool:
    """Whether ``root`` is still a directory at exactly that path, no link anywhere on the way."""
    try:
        return root.is_dir() and root.resolve() == root
    except (OSError, RuntimeError):
        return False


class DirectoryVaultSource:
    """Every ``*.md`` file under ``root`` outside dot-prefixed segments, in a stable sorted order.

    A file that resolves outside ``root`` is left out.

    ``Contexts/<app>/CLAUDE.md`` is a note like any other; nothing under
    ``Contexts/<app>/.claude/`` is.
    """

    def __init__(self, root: Path, *, sync: VaultSync | None = None, pinned: bool = False) -> None:
        self.root = root
        self._sync = sync
        #: A tenant folder: it is read only while ``root`` itself is a real directory there.
        self.pinned = pinned

    def __repr__(self) -> str:
        return f"DirectoryVaultSource(root={str(self.root)!r}, sync={self._sync is not None})"

    def markdown_files(self) -> list[Path]:
        if self.pinned and not real_directory(self.root):
            return []
        root = self.root.resolve()
        return [path for path in sorted(self.root.rglob("*.md")) if is_note(path, self.root, root)]

    def sync(self) -> bool:
        """Refresh the directory; ``False`` when there is no refresh or nothing was pulled."""
        if self._sync is None:
            return False
        return self._sync(self.root)

    def sync_outcome(self) -> str:
        """Refresh the directory and say how it ended (``ports.SYNC_OUTCOMES``).

        Without a refresh there is nothing to pull from: ``skipped_no_repo``.
        A refresh that cannot report its outcome is read through its boolean,
        which means "something was pulled".
        """
        if self._sync is None:
            return SYNC_SKIPPED_NO_REPO
        report = getattr(self._sync, "outcome", None)
        if callable(report):
            return str(report(self.root))
        return SYNC_PULLED if self._sync(self.root) else SYNC_UP_TO_DATE
