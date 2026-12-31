# Copyright 2026 euroDAO
# SPDX-License-Identifier: GPL-3.0-only
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, version 3 of the License.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.


"""Load the virtual environment before importing ``skill_recorder.live``.

Use the same Python version as ROS. Process the virtual environment's ``.pth``
files for editable installs and prefer its newer ``typing_extensions``.
"""

from __future__ import annotations

import os
import site
import sys
from pathlib import Path

ENV_VAR = "SKILL_PIPELINE_VENV"


class PipelineImportError(RuntimeError):
    """The recorder package could not be loaded."""


def site_packages_for_venv(venv: str | Path) -> Path:
    """Find ``lib/pythonX.Y/site-packages`` in a virtual environment."""
    root = Path(venv).expanduser().resolve()
    if root.name == "site-packages" and root.is_dir():
        return root
    preferred = root / f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    if preferred.is_dir():
        return preferred
    found = sorted(path for path in root.glob("lib/python*/site-packages") if path.is_dir())
    if len(found) == 1:
        return found[0]
    if not found:
        raise PipelineImportError(
            f"{root} has no lib/python*/site-packages. Set ROS parameter pipeline_venv "
            f"or environment variable {ENV_VAR} to the virtual environment where skill-recorder is installed."
        )
    raise PipelineImportError(
        f"{root} has multiple site-packages and none matches this interpreter "
        f"{sys.version_info.major}.{sys.version_info.minor}: {found}"
    )


def activate_pipeline_venv(venv: str | None) -> None:
    """Insert the venv site-packages at ``sys.path[0]`` and process its ``.pth`` files.

    An empty value uses ``SKILL_PIPELINE_VENV`` when that variable is set, and
    otherwise leaves ``sys.path`` alone.
    """
    raw = (venv or "").strip() or os.environ.get(ENV_VAR, "").strip()
    if not raw:
        return
    root = Path(raw).expanduser()
    if not root.exists():
        raise PipelineImportError(
            f"pipeline_venv / {ENV_VAR}={raw!r} does not exist. "
            "Set it to the virtual environment where skill-recorder is installed."
        )
    if not root.is_dir():
        raise PipelineImportError(
            f"pipeline_venv / {ENV_VAR}={raw!r} is not a directory. "
            "Set it to the virtual environment where skill-recorder is installed."
        )
    site_packages = site_packages_for_venv(root)
    sp = str(site_packages)
    before = list(sys.path)
    while sp in sys.path:
        sys.path.remove(sp)
    sys.path.insert(0, sp)
    site.addsitedir(sp)
    # addsitedir appends .pth entries. A PYTHONPATH entry ahead of those would
    # hide the editable src. Keep site-packages, then the new .pth paths, then
    # everything that was already there.
    added: list[str] = []
    for entry in sys.path:
        if entry == sp or entry in before or entry in added:
            continue
        added.append(entry)
    rest = [entry for entry in sys.path if entry != sp and entry not in added]
    sys.path[:] = [sp, *added, *rest]
    # pytest or rclpy may already have loaded typing_extensions from the system.
    # Changing sys.path does not replace that copy, which may lack Pydantic's Sentinel.
    _drop_shadowed_typing_extensions(site_packages)


def _drop_shadowed_typing_extensions(site_packages: Path) -> None:
    """Forget a module imported from outside the venv when the venv ships its own."""
    name = "typing_extensions"
    loaded = sys.modules.get(name)
    if loaded is None:
        return
    origin = getattr(loaded, "__file__", None)
    if not origin:
        return
    try:
        Path(origin).resolve().relative_to(site_packages)
    except ValueError:
        pass
    else:
        return
    if not (site_packages / f"{name}.py").is_file() and not (site_packages / name).is_dir():
        return
    del sys.modules[name]


def import_recorder_package(venv: str | None) -> object:
    """Import ``skill_recorder.live`` after activating ``venv``; failure names the setting."""
    activate_pipeline_venv(venv)
    try:
        from skill_recorder import live
    except ImportError as exc:
        raise PipelineImportError(
            "import skill_recorder.live failed. Set ROS parameter pipeline_venv or environment "
            f"variable {ENV_VAR} to the virtual environment where skill-recorder is installed. "
            f"Original error: {exc}"
        ) from exc
    return live
