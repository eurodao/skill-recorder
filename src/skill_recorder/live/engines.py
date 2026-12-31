from __future__ import annotations

import math
import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from skill_recorder.demo_format.recording_settings import RecorderSettings
from skill_recorder.demo_format.result import DemoError

from .preflight import InputMonitor

_SUBSCRIPTION_TIMEOUT_S = 10
_POLL_S = 0.05


@dataclass(frozen=True)
class EngineRunResult:
    command: list[str]
    returncode: int
    stopped: bool = False
    errors: list[str] = field(default_factory=list)
    input_error: DemoError | None = None

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def _signal_group(proc: subprocess.Popen[bytes], sig: int) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        try:
            proc.send_signal(sig)
        except ProcessLookupError:
            return


def _stop_process(proc: subprocess.Popen[bytes]) -> int:
    """SIGINT the process group, then SIGTERM, then SIGKILL. Return the exit code."""
    _signal_group(proc, signal.SIGINT)
    try:
        return int(proc.wait(timeout=10))
    except subprocess.TimeoutExpired:
        _signal_group(proc, signal.SIGTERM)
        try:
            return int(proc.wait(timeout=5))
        except subprocess.TimeoutExpired:
            _signal_group(proc, signal.SIGKILL)
            return int(proc.wait(timeout=5))


def _wait_for_subscriptions(
    proc: subprocess.Popen[bytes],
    inputs: InputMonitor,
    baseline: dict[str, set[bytes]],
    stop_event: threading.Event,
) -> dict[str, set[bytes]]:
    deadline = time.monotonic() + _SUBSCRIPTION_TIMEOUT_S
    missing = list(baseline)
    while True:
        if stop_event.is_set():
            raise DemoError("recording_failed", "stopped before recording")
        if (exit_code := proc.poll()) is not None:
            raise DemoError("recording_failed", f"ros2 bag exited before subscribing (exit {exit_code})")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DemoError("recording_failed", f"ros2 bag did not subscribe to: {', '.join(missing)}")
        current = inputs.subscriptions()
        # Fast DDS can expose an endpoint before it can name the node that owns it.
        added = {topic: current[topic] - existing for topic, existing in baseline.items()}
        missing = [topic for topic, gids in added.items() if not gids]
        if not missing and not stop_event.is_set() and proc.poll() is None:
            return added
        stop_event.wait(min(_POLL_S, remaining))


class Ros2BagEngine:
    name = "ros2bag"

    def availability_errors(self) -> list[str]:
        ros2 = shutil.which("ros2")
        if not ros2:
            return ["ros2 bag record unavailable: ros2 executable not found"]
        try:
            proc = subprocess.run(
                [ros2, "bag", "record", "-h"],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return [f"ros2 bag record unavailable: failed to probe ros2 bag record: {exc}"]
        if proc.returncode != 0:
            reason = (proc.stderr or proc.stdout or "ros2 bag record unavailable").strip()
            return [f"ros2 bag record unavailable: {reason}"]
        return []

    def build_command(
        self,
        *,
        settings: RecorderSettings,
        bag_dir: Path,
        duration_s: float | None,
    ) -> list[str]:
        command = [
            "ros2",
            "bag",
            "record",
            "--topics",
            *settings.topics(),
            "--output",
            str(bag_dir),
            "--storage",
            settings.storage_id,
            "--storage-preset-profile",
            settings.compression,
            "--disable-keyboard-controls",
        ]
        if duration_s is None and settings.max_bag_duration is not None:
            command.extend(["--max-bag-duration", _max_bag_duration_arg(settings.max_bag_duration)])
        if settings.max_bag_size is not None:
            command.extend(["--max-bag-size", str(int(settings.max_bag_size))])
        if settings.qos_profile_overrides_path:
            command.extend(["--qos-profile-overrides-path", settings.qos_profile_overrides_path])
        return command

    def run(
        self,
        *,
        settings: RecorderSettings,
        bag_dir: Path,
        duration_s: float | None,
        stop_event: threading.Event,
        inputs: InputMonitor,
        on_started: Callable[[], None],
    ) -> EngineRunResult:
        command = self.build_command(
            settings=settings,
            bag_dir=bag_dir,
            duration_s=duration_s,
        )
        return self._run_command(command, duration_s, stop_event, inputs, on_started)

    def _run_command(
        self,
        command: list[str],
        duration_s: float | None,
        stop_event: threading.Event,
        inputs: InputMonitor,
        on_started: Callable[[], None],
    ) -> EngineRunResult:
        errors: list[str] = []
        baseline = inputs.subscriptions()
        if stop_event.is_set():
            raise DemoError("recording_failed", "stopped before recording")
        try:
            # Own session so a signal aimed at this PID can reach the whole
            # recorder tree, including when launch later SIGTERMs only the node.
            proc = subprocess.Popen(  # command is explicitly constructed
                # The spawning thread waits here for the bag (also in the action server).
                # Check PPID after arming the signal in case it died before setpriv ran.
                [
                    "setpriv", "--pdeathsig", "INT", "bash", "-c",
                    '[[ $PPID == "$1" ]] || exit 1; shift; exec "$@"',
                    "record-bag", str(os.getpid()), *command,
                ],
                start_new_session=True,
                stderr=subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            return EngineRunResult(command=command, returncode=127, errors=[str(exc)])

        stderr_parts: list[bytes] = []

        def _drain() -> None:
            if proc.stderr is not None:
                stderr_parts.append(proc.stderr.read())

        drain = threading.Thread(target=_drain, name="recorder_stderr", daemon=True)
        drain.start()
        interrupted = False
        input_error = None
        started = None
        try:
            bag_subscriptions = _wait_for_subscriptions(proc, inputs, baseline, stop_event)
            started = time.monotonic()
            on_started()
            while proc.poll() is None:
                # Include any gap already present at stop, never time spent closing the bag.
                elapsed = time.monotonic() - started
                if duration_s is not None:
                    elapsed = min(elapsed, duration_s)
                current = inputs.subscriptions()
                lost = [topic for topic, gids in bag_subscriptions.items() if gids.isdisjoint(current[topic])]
                if lost:
                    input_error = DemoError("recording_failed", f"ros2 bag lost subscriptions to: {', '.join(lost)}")
                    break
                input_error = inputs.check(elapsed)
                if input_error or interrupted or elapsed == duration_s:
                    break
                slice_s = _POLL_S if duration_s is None else min(_POLL_S, duration_s - elapsed)
                interrupted = stop_event.wait(slice_s)
            else:
                errors.append(f"ros2 bag exited during recording (exit {proc.returncode})")
        except DemoError as exc:
            input_error = exc
        except KeyboardInterrupt:
            interrupted = True
            if started is None:
                input_error = DemoError("recording_failed", "stopped before recording")
        finally:
            try:
                returncode = _stop_process(proc)
            finally:
                drain.join(timeout=2)

        stderr_text = b"".join(stderr_parts).decode("utf-8", errors="replace").strip()
        if returncode != 0 and stderr_text:
            errors.append(stderr_text[-2000:])
        return EngineRunResult(
            command=command,
            returncode=int(returncode),
            stopped=interrupted,
            input_error=input_error,
            errors=errors,
        )


def _max_bag_duration_arg(duration_s: float) -> str:
    """Whole seconds for ``ros2 bag record --max-bag-duration``.

    Jazzy types that flag as ``int``. ``str(float(...))`` yields ``2.0``, which
    argparse rejects before any topic is subscribed.
    """
    seconds = math.ceil(float(duration_s))
    if seconds < 1:
        seconds = 1
    return str(seconds)
