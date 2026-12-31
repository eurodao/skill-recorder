from __future__ import annotations

import json
import signal
from contextlib import ExitStack
from pathlib import Path
from threading import Event
from typing import Annotated

import typer
from yaml import YAMLError

from skill_recorder.api import DemoError, record_live_demo
from skill_recorder.demo_format.command_conventions import redact
from skill_recorder.demo_format.human_operator import validate_human_operator
from skill_recorder.demo_format.recording_settings import RecorderSettings, SettingsError
from skill_recorder.demo_format.write_demo_manifest import utc_now_iso

from .record_live_demo import dry_run_plan

app = typer.Typer(
    name="skill-record",
    help="Record a demonstration as an MP4 with audio and keep the original rosbag2 recording.",
    no_args_is_help=True,
    add_completion=False,
)


@app.command()
def record(
    settings: Annotated[
        Path,
        typer.Option("--settings", "-c", help="Path to the recorder settings YAML file."),
    ],
    task_class: Annotated[str, typer.Option("--task-class", help="Task class.")],
    operator_id: Annotated[str, typer.Option("--operator-id", help="Name or ID of the human operator.")],
    product_model_id: Annotated[str | None, typer.Option("--product-model-id")] = None,
    out_dir: Annotated[
        Path | None,
        typer.Option(
            "--out-dir",
            help="Output directory. Defaults to output_root in the settings or demos.",
        ),
    ] = None,
    demo_id: Annotated[
        str | None,
        typer.Option("--demo-id", help="Demonstration ID. Defaults to the task class and timestamp."),
    ] = None,
    task_hint: Annotated[
        str | None,
        typer.Option("--task-hint", help="Human-readable task hint."),
    ] = None,
    board_brand: Annotated[
        str | None,
        typer.Option(
            "--board-brand",
            help="Board brand as declared by the operator. Supply together with --board-model.",
        ),
    ] = None,
    board_model: Annotated[
        str | None,
        typer.Option(
            "--board-model",
            help="Board model as declared by the operator. Supply together with --board-brand.",
        ),
    ] = None,
    duration_s: Annotated[
        float | None,
        typer.Option("--duration-s", help="Recording duration in seconds. Omit to record until Ctrl-C."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Check settings and print the recording command without starting it."),
    ] = False,
) -> None:
    """Record a demonstration and write demo_manifest.json."""
    try:
        validate_human_operator(operator_id, option="--operator-id")
        board_brand, board_model = _validate_board_identity(board_brand, board_model)
        did = demo_id or _default_demo_id(task_class)
        recorder_settings = RecorderSettings.from_yaml(settings)
        output_root = Path(out_dir or recorder_settings.output_root or "demos")
        if not board_brand or not board_model:
            raise ValueError("Supply both --board-brand and --board-model")
        if dry_run:
            plan, ok = dry_run_plan(
                settings=recorder_settings, demo_id=did, output_root=output_root, duration_s=duration_s
            )
            typer.echo(json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True))
            raise typer.Exit(code=0 if ok else 2)
        stop_event = Event()

        def stop_recording(signum: int, frame: object) -> None:
            stop_event.set()

        def progress(state: str) -> None:
            typer.echo(json.dumps({"progress": state}), err=True)

        with ExitStack() as handlers:
            for sig in (signal.SIGTERM, signal.SIGINT):
                previous = signal.signal(sig, stop_recording)
                handlers.callback(signal.signal, sig, previous)
            result = record_live_demo(
                settings=recorder_settings,
                stop_event=stop_event,
                demo_id=did,
                output_root=output_root,
                duration_s=duration_s,
                task_class=task_class,
                task_hint=task_hint,
                brand=board_brand,
                model=board_model,
                operator_id=operator_id,
                product_model_id=product_model_id,
                on_progress=progress,
            )
    except (ValueError, OSError, SettingsError, YAMLError) as exc:
        code = exc.code if isinstance(exc, DemoError) else "recording_failed"
        typer.echo(json.dumps({"code": code, "message": redact(str(exc))}, ensure_ascii=False), err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))


def _validate_board_identity(
    board_brand: str | None, board_model: str | None
) -> tuple[str | None, str | None]:
    if (board_brand is None) != (board_model is None):
        raise ValueError("skill-record: --board-brand and --board-model must be supplied together")
    if board_brand is None:
        return None, None
    brand = board_brand.strip()
    model = board_model.strip() if board_model is not None else ""
    if not brand or not model:
        raise ValueError("skill-record: --board-brand and --board-model must be non-blank")
    return board_brand, board_model


def _default_demo_id(task_class: str) -> str:
    stamp = utc_now_iso().replace(":", "").replace("-", "").replace("Z", "")
    safe = "".join(ch if ch.isalnum() or ch in {"_", "-"} else "_" for ch in task_class)
    return f"{safe}_{stamp}"


if __name__ == "__main__":  # pragma: no cover
    app()
