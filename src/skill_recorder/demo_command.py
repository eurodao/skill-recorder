"""Import videos with audio."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from importlib import metadata
from pathlib import Path
from typing import Annotated

import typer

from skill_recorder.demo_format.command_conventions import (
    CliContext,
    CliError,
    ExitCode,
    emit_result,
    resolve_workspace,
)
from skill_recorder.demo_format.demo_manifest import DEFAULT_TASK_CLASS
from skill_recorder.demo_format.demo_media import MediaUnavailableError
from skill_recorder.video.import_video_as_demo import DemoImportInterrupted, import_demo

app = typer.Typer(
    help="Import demonstration videos.",
    no_args_is_help=True,
    add_completion=False,
    rich_markup_mode=None,
)
_Json = Annotated[bool, typer.Option("--json", help="Write JSON to stdout and diagnostics to stderr.")]
_Operator = Annotated[str, typer.Option("--operator-id", help="Name or ID of the human operator.")]


def _demo_short_names() -> Mapping[str, str | None]:
    entries = [
        entry
        for entry in metadata.entry_points(group="skill.task_lists")
        if entry.name == "demo_short_names"
    ]
    if not entries:
        raise CliError(
            "Missing demo_short_names. Supply a JSON file with --demo-short-names or install skill-synthesizer.",
            code="task_list_missing",
            exit_code=ExitCode.ENVIRONMENT,
        )
    if len(entries) != 1:
        raise CliError(
            f"Expected exactly one demo_short_names provider, found {len(entries)}",
            code="task_list_missing",
            exit_code=ExitCode.ENVIRONMENT,
        )
    names: Mapping[str, str | None] = entries[0].load()()
    return names


@app.command("import")
def import_video(
    ctx: typer.Context,
    source: Annotated[Path, typer.Argument(help="Path to the source video. The import leaves this file intact.")],
    brand: Annotated[str, typer.Option("--brand")],
    model: Annotated[str, typer.Option("--model")],
    operator_id: _Operator,
    short_names: Annotated[Path | None, typer.Option("--demo-short-names")] = None,
    task_class: Annotated[str, typer.Option("--task-class")] = DEFAULT_TASK_CLASS,
    task_hint: Annotated[str | None, typer.Option("--task-hint")] = None,
    recorded_at: Annotated[str | None, typer.Option("--recorded-at")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    as_json: _Json = False,
) -> None:
    """Import an existing video and write a manifest. Remux non-MP4 inputs without transcoding."""
    context = ctx.find_root().obj or CliContext()
    ws_root = resolve_workspace(context.ws)
    try:
        demo_short_names = (
            json.loads(short_names.read_text(encoding="utf-8"))
            if short_names else _demo_short_names()
        )
        if not isinstance(demo_short_names, Mapping) or not all(
            value is None or isinstance(value, str) for value in demo_short_names.values()
        ):
            raise ValueError("Expected a JSON object mapping task classes to short names")
    except (OSError, ValueError) as exc:
        if short_names is None:
            raise
        raise CliError(
            f"--demo-short-names could not read JSON from {short_names}: {exc}",
            code="invalid_demo_short_names",
            exit_code=ExitCode.USAGE,
        ) from exc
    try:
        result = import_demo(
            source,
            output_root=ws_root / "demos",
            product_model_id=None,
            brand=brand,
            model=model,
            task_class=task_class,
            task_hint=task_hint,
            operator_id=operator_id,
            demo_short_names=demo_short_names,
            recorded_at=recorded_at,
            dry_run=dry_run,
        )
    except DemoImportInterrupted as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(128 + exc.signum) from exc
    except MediaUnavailableError as exc:
        if isinstance(exc.__cause__, subprocess.TimeoutExpired):
            raise CliError(str(exc), code="timeout", exit_code=ExitCode.TIMEOUT) from exc
        raise CliError(str(exc), code="import_environment", exit_code=ExitCode.ENVIRONMENT) from exc
    except ValueError as exc:
        raise CliError(str(exc), code="import_refused", exit_code=ExitCode.REFUSED) from exc
    human = f"{result['demo_id']}: {'OK' if result['ok'] else 'FAIL'} ({result['carrier']})"
    if dry_run:
        human += "\nDry run (no sequence number reserved or files written). Pending: " + ", ".join(result["pending"])
        human += "\n" + json.dumps(result["manifest"], ensure_ascii=False, indent=2)
    if not result["ok"]:
        typer.echo("Video identity verification failed. Staging directory kept at " + result["demo_dir"], err=True)
    emit_result(result, as_json=as_json, human=human)
    raise typer.Exit(ExitCode.SUCCESS if result["ok"] else ExitCode.NEGATIVE)
