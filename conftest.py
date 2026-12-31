"""Shared pytest configuration for the workspace."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator

import pytest


@pytest.fixture(scope="session", autouse=True)
def _per_process_tempdir(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Give each pytest process, including each xdist worker, its own temporary directory.

    Set TMPDIR for subprocesses and update Python's cached tempfile.tempdir.
    Restore both values during teardown.
    """
    own = str(tmp_path_factory.mktemp("tmp"))
    old_env = os.environ.get("TMPDIR")
    old_tempdir = tempfile.tempdir
    os.environ["TMPDIR"] = own
    tempfile.tempdir = own
    try:
        yield
    finally:
        tempfile.tempdir = old_tempdir
        if old_env is None:
            os.environ.pop("TMPDIR", None)
        else:
            os.environ["TMPDIR"] = old_env
