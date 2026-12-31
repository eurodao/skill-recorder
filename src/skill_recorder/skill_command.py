"""The single root: load every registered group before parsing any invocation."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from collections.abc import Mapping, MutableMapping, Sequence
from contextlib import nullcontext, redirect_stdout
from importlib import metadata
from pathlib import Path
from typing import Annotated

import typer
from typer._click.core import Command
from typer.core import TyperGroup
from typer.main import get_group

from skill_recorder.demo_format.command_conventions import (
    CliContext,
    CliError,
    ExitCode,
    error_payload,
    redact,
)


def registered_groups() -> MutableMapping[str, Command]:
    try:
        entries = sorted(metadata.entry_points(group="skill.commands"), key=lambda ep: ep.name)
    except Exception as exc:
        raise CliError(
            f"skill.commands discovery failed: {type(exc).__name__}: {exc}",
            code="entry_point_discovery",
            exit_code=ExitCode.ENVIRONMENT,
        ) from exc
    seen: dict[str, metadata.EntryPoint] = {}
    for entry in entries:
        if entry.name in seen:
            raise CliError(
                f"duplicate skill.commands entry {entry.name!r}: "
                f"{seen[entry.name].value} and {entry.value}",
                code="duplicate_entry_point",
                exit_code=ExitCode.ENVIRONMENT,
            )
        seen[entry.name] = entry

    registry = typer.Typer(add_completion=False, rich_markup_mode=None)
    for entry in entries:
        try:
            # Import-time diagnostics never become command results.
            with redirect_stdout(sys.stderr):
                group = entry.load()
                if not isinstance(group, typer.Typer):
                    raise TypeError("entry must point to a Typer app")
                get_group(group)  # Validate each app while its entry is identifiable.
            registry.add_typer(group, name=entry.name)
        except (Exception, SystemExit) as exc:
            raise CliError(
                f"skill.commands entry {entry.name!r} ({entry.value}) failed: "
                f"{type(exc).__name__}: {exc}",
                code="entry_point_load",
                exit_code=ExitCode.ENVIRONMENT,
            ) from exc
    return get_group(registry).commands if entries else {}


class SkillGroup(TyperGroup):
    def main(
        self, args: Sequence[str] | None = None, prog_name: str | None = None,
        complete_var: str | None = None, standalone_mode: bool = True,
        windows_expand_args: bool = True, **kwargs: object,
    ) -> int:
        args = list(sys.argv[1:] if args is None else args)
        options = args[: args.index("--")] if "--" in args else args
        as_json = "--json" in options
        output = io.StringIO()
        code: int = ExitCode.SUCCESS
        error = None
        # Only stdout participates in the JSON transaction. Leave stderr attached
        # to the caller so progress, diagnostics and prompts arrive immediately.
        with redirect_stdout(output) if as_json else nullcontext():
            try:
                self.commands = registered_groups()
                super().main(
                    args=args, prog_name=prog_name, standalone_mode=True, complete_var=complete_var,
                    windows_expand_args=windows_expand_args, **kwargs,
                )
            except CliError as exc:
                code = exc.exit_code
                error = error_payload(str(exc), code=exc.code, exit_code=code)
                typer.echo(redact(str(exc)), err=True)
            except SystemExit as exc:
                if exc.code is None:
                    code = ExitCode.SUCCESS
                elif isinstance(exc.code, int):
                    code = exc.code
                else:
                    code = ExitCode.NEGATIVE
                    message = str(exc.code)
                    typer.echo(message, err=True)
                    error = error_payload(message, code="command_failed", exit_code=code)
            except (TimeoutError, subprocess.TimeoutExpired) as exc:
                code = ExitCode.TIMEOUT
                error = error_payload(str(exc), code="timeout", exit_code=code)
                typer.echo(redact(str(exc)), err=True)
            except Exception as exc:
                code = ExitCode.ENVIRONMENT
                message = f"{type(exc).__name__}: {exc}"
                error = error_payload(message, code="environment", exit_code=code)
                typer.echo(redact(message), err=True)

        if as_json:
            raw = output.getvalue()
            if error is None:
                valid_result = False
                try:
                    payload = json.loads(raw)
                    if not isinstance(payload, dict):
                        raise ValueError("result must be a JSON object")
                    if code not in (ExitCode.SUCCESS, ExitCode.NEGATIVE):
                        if not (
                            payload.get("schema") == "skill_error/0.1"
                            and payload.get("ok") is False
                            and payload.get("exit") == code
                        ):
                            raise ValueError("failed commands require an error envelope")
                    valid_result = True
                except ValueError:
                    if code == ExitCode.SUCCESS and "--help" in options:
                        payload = {"schema": "skill_help/0.1", "help": raw}
                    else:
                        message = (
                            f"command exited with code {code}; see stderr for diagnostics"
                            if code
                            else "command did not emit a JSON result"
                        )
                        code = code or ExitCode.ENVIRONMENT
                        payload = error_payload(
                            message,
                            code=ExitCode(code).name.lower()
                            if code in ExitCode
                            else "command_failed",
                            exit_code=code,
                        )
                if valid_result:
                    typer.echo(raw, nl=False)
                else:
                    typer.echo(json.dumps(payload, ensure_ascii=False))
            else:
                typer.echo(json.dumps(error, ensure_ascii=False))
        if standalone_mode:
            raise SystemExit(code)
        return int(code)


app = typer.Typer(
    name="skill",
    cls=SkillGroup,
    help="Work with skill demonstrations.",
    add_completion=False,
    no_args_is_help=True,
    rich_markup_mode=None,
)


def _json_defaults(command: Command, existing: object = None) -> dict[str, object]:
    """Propagate the root flag using each group's existing JSON option."""
    defaults: dict[str, object] = dict(existing) if isinstance(existing, Mapping) else {}
    for param in command.params:
        if param.name and "--json" in getattr(param, "opts", ()):
            defaults[param.name] = True
    for name, child in getattr(command, "commands", {}).items():
        defaults[name] = _json_defaults(child, defaults.get(name))
    return defaults


@app.callback()
def root(
    ctx: typer.Context,
    ws: Annotated[
        Path | None, typer.Option("--ws", help="Workspace root. Defaults to searching upward from cwd.")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output a single JSON object.")] = False,
) -> None:
    ctx.obj = CliContext(ws=ws, as_json=as_json)
    if as_json:
        ctx.default_map = _json_defaults(ctx.command, ctx.default_map)
