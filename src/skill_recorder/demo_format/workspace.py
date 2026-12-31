from __future__ import annotations

from pathlib import Path

_GIT = ".git"
_PYPROJECT = "pyproject.toml"


class WorkspaceRootNotFoundError(FileNotFoundError):
    """Walked to filesystem root without finding workspace markers."""


def find_workspace_root(start: str | Path | None = None) -> Path:
    """Return the workspace root that contains ``.git`` and ``pyproject.toml``.

    ``start`` may be a file or directory (default: this module). The search
    includes ``start`` itself when it is a directory. Raises
    ``WorkspaceRootNotFoundError`` listing every directory tried.
    """
    origin = Path(start) if start is not None else Path(__file__)
    here = origin.resolve()
    if here.is_file():
        here = here.parent
    tried: list[str] = []
    for parent in (here, *here.parents):
        tried.append(str(parent))
        if (parent / _GIT).exists() and (parent / _PYPROJECT).is_file():
            return parent
    raise WorkspaceRootNotFoundError(
        "workspace root not found from "
        f"{origin}; looked for {_GIT} + {_PYPROJECT} in: {tried}"
    )
