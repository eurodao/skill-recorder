from __future__ import annotations

import math
import os
import re
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from threading import Event

from skill_recorder.demo_format.demo_manifest import DEFAULT_TASK_CLASS
from skill_recorder.demo_format.demo_media import is_mp4, probe_video
from skill_recorder.demo_format.recording_settings import RecorderSettings
from skill_recorder.demo_format.result import DemoError, DemoResult, demo_result, require_identity
from skill_recorder.demo_format.validate_demo import canonical_carrier_name, sha256_stream
from skill_recorder.demo_format.write_demo_manifest import (
    build_demo_manifest,
    check_recording,
    utc_now_iso,
    write_json,
)

from .audio_source import DEFAULT_CHANNELS, DEFAULT_SAMPLE_RATE
from .encode_mp4 import encode_mp4
from .engines import Ros2BagEngine
from .preflight import wait_for_inputs
from .qos_overrides import write_best_effort_overrides


def safe_demo_id(demo_id: str) -> str:
    if not demo_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", demo_id.strip()):
        raise DemoError("empty_field", "invalid demo_id")
    return demo_id.strip()


def dry_run_plan(
    *, settings: RecorderSettings, demo_id: str, output_root: Path, duration_s: float | None
) -> tuple[dict[str, object], bool]:
    folder = output_root / safe_demo_id(demo_id)
    engine = Ros2BagEngine()
    errors = engine.availability_errors()
    command = (
        engine.build_command(
            settings=settings, bag_dir=folder / "rosbag", duration_s=duration_s
        )
        if not errors
        else []
    )
    return {
        "demo_id": demo_id,
        "demo_folder": str(folder),
        "topics": settings.topics(),
        "command": command,
        "warnings": [],
        "errors": errors,
    }, not errors


def _audio_number(value: object) -> int:
    if not isinstance(value, (int, float, str)):
        raise TypeError("invalid audio setting")
    return int(value)


def record_live_demo(
    *,
    settings: RecorderSettings,
    demo_id: str,
    product_model_id: str | None = None,
    operator_id: str,
    output_root: str | Path,
    stop_event: Event | None = None,
    duration_s: float | None = None,
    task_hint: str | None = None,
    task_class: str = DEFAULT_TASK_CLASS,
    audio_capture: dict[str, object] | None = None,
    brand: str | None = None,
    model: str | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> DemoResult:
    require_identity(product_model_id, model, operator_id)
    folder = Path(os.path.abspath(Path(output_root).expanduser())) / safe_demo_id(demo_id)
    if folder.exists() or folder.is_symlink():
        raise DemoError("demo_already_exists", str(folder))
    capture = {**settings.audio, **(audio_capture or {})}
    if any(
        str(source.get("source", "")).strip().lower() == "fake" for source in (settings.audio, capture)
    ):
        raise DemoError("microphone_not_ready", "fake audio source")
    if duration_s is not None and (not math.isfinite(duration_s) or duration_s <= 0):
        raise DemoError("recording_failed", "duration_s must be positive")
    stop = stop_event or Event()
    bag_dir = folder / "rosbag"
    report: dict[str, object] = {"demo_id": folder.name, "audio_capture": capture, "success": False}
    created = False
    carrier = None
    temporary = folder / ".incoming.mp4"
    try:
        if stop.is_set():
            raise DemoError("recording_failed", "stopped before recording")
        sample_rate = _audio_number(capture.get("sample_rate_hz", DEFAULT_SAMPLE_RATE))
        channels = _audio_number(capture.get("channels", DEFAULT_CHANNELS))
        if sample_rate <= 0 or channels not in (1, 2):
            raise DemoError("microphone_not_ready", "invalid sample rate or channels")
        engine = Ros2BagEngine()
        warnings: list[str] = []
        if errors := engine.availability_errors():
            raise DemoError("recording_failed", "; ".join(errors))
        started_at: str | None = None

        def mark_started() -> None:
            nonlocal started_at
            started_at = utc_now_iso()
            report.update(started_at=started_at, engine_used=engine.name, warnings=warnings)
            if on_progress:
                on_progress("RECORDING")

        with wait_for_inputs(settings, stop) as inputs:
            if stop.is_set():
                raise DemoError("recording_failed", "stopped before recording")
            try:
                folder.mkdir(parents=True)
            except FileExistsError as exc:
                raise DemoError("demo_already_exists", str(folder)) from exc
            created = True
            if not settings.qos_profile_overrides_path:
                path = write_best_effort_overrides(settings, folder / "qos.yaml")
                if path:
                    settings = settings.model_copy(update={"qos_profile_overrides_path": str(path)})
            run = engine.run(
                settings=settings, bag_dir=bag_dir, duration_s=duration_s, stop_event=stop,
                inputs=inputs, on_started=mark_started,
            )
        report.update(ended_at=utc_now_iso(), command=run.command)
        if run.input_error:
            raise run.input_error
        if not run.ok or run.errors:
            raise DemoError("recording_failed", "; ".join(run.errors) or f"exit {run.returncode}")
        assert started_at is not None
        if on_progress:
            on_progress("FINALIZING")
        warnings.extend(check_recording(settings, bag_dir))
        frames, skipped = encode_mp4(settings, bag_dir, temporary, sample_rate, channels)
        if skipped:
            warnings.append(f"skipped {skipped} color frames with duplicate timestamps")
        probe = probe_video(temporary)
        tracks = {s["codec_type"]: s for s in probe["streams"]}
        if (
            not is_mp4(probe)
            or "audio" not in tracks
            or int(tracks["video"]["nb_frames"]) != frames
        ):
            raise ValueError("incomplete mp4")
        size, sha = temporary.stat().st_size, sha256_stream(temporary)
        name = canonical_carrier_name(folder.name, started_at, size, sha)
        manifest = build_demo_manifest(
            directory=folder,
            carrier=name,
            probe=probe,
            recorded_at=started_at,
            brand=brand,
            model=model,
            product_model_id=(product_model_id or "").strip() or None,
            task_class=task_class,
            task_hint=task_hint,
            operator_id=operator_id,
            recorder_name=engine.name,
            size=size,
            sha=sha,
        )
        result = demo_result(folder, manifest["bag"]["duration_s"], run.stopped)
        pending = write_json(folder / ".manifest.tmp", manifest)
        carrier = temporary.rename(folder / name)
        write_json(folder / "recording_report.json", {**report, **result, "success": True})
        pending.rename(folder / "demo_manifest.json")
        return result
    except Exception as exc:
        if created:
            with suppress(OSError):
                (carrier or temporary).unlink(missing_ok=True)
                (folder / ".manifest.tmp").unlink(missing_ok=True)
            with suppress(OSError):
                write_json(folder / "recording_report.json", {**report, "errors": [str(exc)]})
        if isinstance(exc, DemoError):
            raise
        raise DemoError("recording_failed", str(exc)) from exc
