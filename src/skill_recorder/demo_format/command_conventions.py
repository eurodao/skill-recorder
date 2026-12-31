"""Write one JSON result to stdout and diagnostics to stderr, with credentials redacted."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

import typer
from pydantic import BaseModel, ConfigDict, Field, with_config

from .workspace import find_workspace_root


class ExitCode(IntEnum):
    SUCCESS = 0  # Including an honest empty result.
    NEGATIVE = 1  # Completed check, negative answer / not ready / mismatch.
    USAGE = 2  # Invalid invocation or value; preserves Typer's native code.
    REFUSED = 3  # Valid invocation refused by state or policy.
    ENVIRONMENT = 4  # Missing dependency, command, service, or broken registry.
    TIMEOUT = 124


class CliError(Exception):
    def __init__(self, message: str, *, code: str, exit_code: ExitCode):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


def redact(message: str) -> str:
    """Keep common credential forms out of diagnostics and error envelopes."""
    message = re.sub(r"(https?://)[^\s/@]+:[^\s/@]+@", r"\1[redacted]@", message)
    message = re.sub(r"(?i)(bearer\s+)\S+", r"\1[redacted]", message)
    return re.sub(
        r"(?i)((?:api[_-]?key|token|secret|password)[\"']?\s*[:=]\s*[\"']?)"
        r"[^\s\"'&,}]+",
        r"\1[redacted]",
        message,
    )


class ErrorFinding(TypedDict):
    pointer: str
    message: str


@with_config(ConfigDict(extra="forbid"))
class ErrorDetail(TypedDict):
    code: str
    message: str
    findings: NotRequired[list[ErrorFinding]]


class CliErrorDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["skill_error/0.1"] = Field(
        serialization_alias="schema"
    )
    ok: Literal[False]
    error: ErrorDetail
    exit: int


def error_payload(
    message: str, *, code: str, exit_code: int,
) -> dict[str, object]:
    error: ErrorDetail = {"code": code, "message": redact(message)}
    document = CliErrorDocument(
        schema_version="skill_error/0.1", ok=False, error=error, exit=int(exit_code)
    )
    return document.model_dump(mode="json", by_alias=True)


def emit_result(payload: Mapping[str, object], *, as_json: bool, human: str) -> None:
    """Emit a schema-tagged result or its human rendering, exactly once."""
    schema = payload.get("schema")
    if not isinstance(schema, str) or "/" not in schema:
        raise ValueError("CLI results require schema '<result>/<version>'")
    typer.echo(json.dumps(payload, ensure_ascii=False, allow_nan=False) if as_json else human)


def resolve_workspace(ws: Path | None = None) -> Path:
    """Explicit roots follow demos; automatic discovery starts at cwd."""
    try:
        root = ws.resolve() if ws is not None else find_workspace_root(Path.cwd())
        if not root.is_dir():
            raise FileNotFoundError(f"workspace directory not found: {root}")
        return root
    except OSError as exc:
        raise CliError(
            str(exc), code="workspace_unavailable", exit_code=ExitCode.ENVIRONMENT
        ) from exc


@dataclass
class CliContext:
    ws: Path | None = None
    as_json: bool = False
