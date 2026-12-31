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


from __future__ import annotations

import signal
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import rclpy
from rclpy.action import ActionServer, CancelResponse, GoalResponse
from rclpy.action.server import ServerGoalHandle
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import ExternalShutdownException, MultiThreadedExecutor
from rclpy.node import Node
from rclpy.parameter import Parameter
from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
from rclpy.utilities import get_rmw_implementation_identifier
from skill_interfaces.action import RecordDemo
from skill_interfaces.msg import RecordingStatus

from skill_recorder_ros import declare_parameter
from skill_recorder_ros.pipeline_import import PipelineImportError, import_recorder_package

PACKAGE_NAME = "skill_recorder_ros"
SHUTDOWN_POLL_S = 0.5
_STATUS_QOS = QoSProfile(
    depth=10,
    history=HistoryPolicy.KEEP_LAST,
    reliability=ReliabilityPolicy.RELIABLE,
    durability=DurabilityPolicy.VOLATILE,
)


class RecorderStartupError(RuntimeError):
    """The node could not load its settings or the recorder package."""


class SkillRecorderShell(Node):
    def __init__(
        self,
        *,
        parameter_overrides: list[Parameter] | None = None,
    ) -> None:
        super().__init__("skill_recorder", parameter_overrides=parameter_overrides)
        self._stop = threading.Event()
        declare_parameter(self, "config_path", "")
        declare_parameter(self, "output_root", "~/skill_recordings")
        declare_parameter(self, "pipeline_venv", "")
        # Launch substitutions may produce integers or floats. Accept both.
        declare_parameter(self, "default_duration_s", 10.0)
        declare_parameter(self, "feedback_period_s", 0.5)
        declare_parameter(self, "color_topic", "")
        declare_parameter(self, "audio_topic", "")
        declare_parameter(self, "chunk_samples", 0)
        declare_parameter(self, "audio_source", "alsa")
        declare_parameter(self, "sample_rate", 16000)
        declare_parameter(self, "channels", 1)
        declare_parameter(self, "alsa_device", "plughw:CARD=PCH,DEV=0")

        self.get_logger().info(f"RMW implementation: {get_rmw_implementation_identifier()}")
        venv = str(self.get_parameter("pipeline_venv").value)
        try:
            import_recorder_package(venv)
            from skill_recorder.api import RecorderSettings, record_live_demo
            from skill_recorder.demo_format.recording_settings import SettingsError

            self._record_live_demo = record_live_demo
        except PipelineImportError:
            raise
        except ImportError as exc:
            raise PipelineImportError(
                "import skill_recorder.live failed while loading RecorderSettings. "
                "Set pipeline_venv "
                "or SKILL_PIPELINE_VENV to the virtual environment where skill-recorder is installed. "
                f"Original error: {exc}"
            ) from exc

        settings_path = self._settings_path()
        try:
            settings = RecorderSettings.from_yaml(settings_path)
        except SettingsError as exc:
            raise RecorderStartupError(str(exc)) from exc
        color_topic = str(self.get_parameter("color_topic").value).strip()
        audio_topic = str(self.get_parameter("audio_topic").value).strip()
        if color_topic or audio_topic:
            roles = dict(settings.roles)
            if color_topic:
                roles["color"] = roles["color"].model_copy(update={"topic": color_topic})
            if audio_topic:
                roles["audio"] = roles["audio"].model_copy(update={"topic": audio_topic})
            settings = settings.model_copy(update={"roles": roles})
        chunk_samples = _as_int(self.get_parameter("chunk_samples").value, "chunk_samples")
        if chunk_samples > 0:
            audio = dict(settings.audio)
            audio["chunk_samples"] = chunk_samples
            settings = settings.model_copy(update={"audio": audio})
        self._output_root = Path(str(self.get_parameter("output_root").value)).expanduser()
        self._settings = settings
        self._default_duration_s = _as_float(
            self.get_parameter("default_duration_s").value, "default_duration_s"
        )
        self._feedback_period_s = _as_float(
            self.get_parameter("feedback_period_s").value, "feedback_period_s"
        )
        self._audio_source = str(self.get_parameter("audio_source").value).strip() or "alsa"
        self._sample_rate = _as_int(self.get_parameter("sample_rate").value, "sample_rate")
        self._channels = _as_int(self.get_parameter("channels").value, "channels")
        self._alsa_device = str(self.get_parameter("alsa_device").value)
        if self._default_duration_s <= 0:
            raise RecorderStartupError(
                f"default_duration_s must be > 0, got {self._default_duration_s!r}"
            )
        if self._feedback_period_s <= 0:
            raise RecorderStartupError(
                f"feedback_period_s must be > 0, got {self._feedback_period_s!r}"
            )
        if self._sample_rate <= 0 or self._channels <= 0:
            raise RecorderStartupError(
                "sample_rate and channels must be > 0, "
                f"got sample_rate={self._sample_rate} channels={self._channels}"
            )
        if self._audio_source not in {"alsa", "fake"}:
            raise RecorderStartupError(
                f"audio_source must be 'alsa' or 'fake', got {self._audio_source!r}"
            )
        if self._audio_source == "fake":
            self.get_logger().error(
                "audio_source=fake: goals will FAILED. Synthetic PCM is not a "
                "microphone demonstration and no bag directory will be created."
            )

        self._cbg = ReentrantCallbackGroup()
        self._status_pub = self.create_publisher(RecordingStatus, "~/status", _STATUS_QOS)
        self._busy = False
        self._busy_lock = threading.Lock()
        self._depth_lock = threading.Lock()
        self._execute_depth = 0
        self._action_server = ActionServer(
            self,
            RecordDemo,
            "~/record",
            execute_callback=self._execute_callback,
            goal_callback=self._goal_callback,
            cancel_callback=self._cancel_callback,
            callback_group=self._cbg,
        )
        self.get_logger().info(
            "skill_recorder ready: "
            f"learning_mode={settings.learning_mode} topics={settings.topics()} "
            f"output_root={self._output_root} audio_source={self._audio_source}"
        )

    def _goal_callback(self, goal_request: object) -> GoalResponse:
        del goal_request
        with self._busy_lock:
            if self._busy:
                self.get_logger().error("rejecting goal: a recording is already running")
                return GoalResponse.REJECT
            self._stop.clear()
            self._busy = True
            return GoalResponse.ACCEPT

    def _cancel_callback(self, goal_handle: ServerGoalHandle) -> CancelResponse:
        self._stop.set()
        return CancelResponse.ACCEPT

    def interrupt_recording(self) -> None:
        self._stop.set()
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            with self._depth_lock:
                if self._execute_depth == 0:
                    return
            time.sleep(0.05)

    def _settings_path(self) -> Path:
        raw = str(self.get_parameter("config_path").value).strip()
        if raw:
            path = Path(raw).expanduser()
            if not path.is_file():
                raise RecorderStartupError(f"config_path is not a file: {path}")
            return path
        try:
            from ament_index_python.packages import get_package_share_directory
        except ImportError as exc:
            raise RecorderStartupError(
                "config_path is empty and ament_index_python is unavailable. "
                "Pass the seedo_recorder.yaml path in config_path."
            ) from exc
        share = Path(get_package_share_directory(PACKAGE_NAME))
        path = share / "config" / "seedo_recorder.yaml"
        if not path.is_file():
            raise RecorderStartupError(
                f"config_path is empty and {path} is not installed. "
                "Build skill_recorder_ros or pass config_path."
            )
        return path

    def _emit(
        self,
        goal_handle: ServerGoalHandle,
        state: str,
        elapsed_s: float,
        message: str,
        demo_id: str,
    ) -> None:
        feedback = RecordDemo.Feedback()
        feedback.state = state
        feedback.elapsed_s = float(elapsed_s)
        feedback.message = message
        goal_handle.publish_feedback(feedback)

        status = RecordingStatus()
        status.state = state
        status.demo_id = demo_id
        status.elapsed_s = float(elapsed_s)
        status.stamp_iso = _utc_now_iso()
        self._status_pub.publish(status)
        self.get_logger().info(f"[{state}] {message}")

    def _execute_callback(self, goal_handle: ServerGoalHandle) -> RecordDemo.Result:
        with self._depth_lock:
            self._execute_depth += 1
        try:
            return self._execute(goal_handle)
        finally:
            with self._depth_lock:
                self._execute_depth -= 1
            with self._busy_lock:
                self._busy = False

    def _execute(self, goal_handle: ServerGoalHandle) -> RecordDemo.Result:
        request = goal_handle.request
        demo_id = request.demo_id.strip() or datetime.now(UTC).strftime("seedo_%Y%m%dT%H%M%S%fZ")
        duration = request.duration_s if request.duration_s > 0 else self._default_duration_s
        started: float | None = None
        result = RecordDemo.Result()
        result.demo_id = demo_id
        feedback = None

        def elapsed() -> float:
            return time.monotonic() - started if started is not None else 0.0

        def progress(state: str) -> None:
            nonlocal feedback, started
            if feedback:
                self._stop_feedback(*feedback)
                feedback = None
            if state == "RECORDING":
                started = time.monotonic()
                self._emit(goal_handle, state, 0.0, state, demo_id)
                feedback = self._start_feedback(goal_handle, started, demo_id)
            else:
                self._emit(goal_handle, state, elapsed(), state, demo_id)

        progress("ARMED")
        try:
            session = self._record_live_demo(
                settings=self._settings,
                demo_id=demo_id,
                product_model_id=request.product_model_id or None,
                brand=request.board_brand or None,
                model=request.board_model or None,
                operator_id=request.operator_id,
                task_hint=request.task_hint or None,
                output_root=self._output_root,
                duration_s=duration,
                audio_capture=self._audio_capture(),
                stop_event=self._stop,
                on_progress=progress,
            )
        except Exception as exc:
            result.message = str(exc)
            if started is None and goal_handle.is_cancel_requested:
                result.status = "stopped"
                progress("STOPPED")
                goal_handle.canceled()
                return result
            if feedback:
                self._stop_feedback(*feedback)
            result.status = "failed"
            self._emit(goal_handle, "FAILED", elapsed(), str(exc), demo_id)
            goal_handle.abort()
            return result
        result.demo_folder = session["demo_folder"]
        result.duration_ms = session["duration_ms"]
        result.status = session["status"]
        if goal_handle.is_cancel_requested:
            result.status = "stopped"
            progress("STOPPED")
            goal_handle.canceled()
        else:
            progress("DONE")
            goal_handle.succeed()
        return result

    def _start_feedback(
        self, goal_handle: ServerGoalHandle, started: float, demo_id: str
    ) -> tuple[threading.Event, threading.Thread]:
        stop = threading.Event()

        def _loop() -> None:
            while not stop.wait(self._feedback_period_s):
                self._emit(
                    goal_handle,
                    "RECORDING",
                    time.monotonic() - started,
                    "recording",
                    demo_id,
                )

        thread = threading.Thread(target=_loop, name="skill_recorder_feedback", daemon=True)
        thread.start()
        return stop, thread

    def _stop_feedback(self, stop: threading.Event, thread: threading.Thread) -> None:
        stop.set()
        if thread is not threading.current_thread():
            thread.join(timeout=2)

    def _audio_capture(self) -> dict[str, object]:
        return {
            "source": self._audio_source,
            "sample_rate_hz": self._sample_rate,
            "channels": self._channels,
            "encoding": "pcm_s16le",
            "alsa_device": self._alsa_device,
        }


def _as_float(value: object, name: str) -> float:
    try:
        if not isinstance(value, (str, bytes, int, float, bytearray)):
            raise TypeError
        return float(value)
    except (TypeError, ValueError) as exc:
        raise RecorderStartupError(f"parameter {name} must be a number, got {value!r}") from exc


def _as_int(value: object, name: str) -> int:
    try:
        if not isinstance(value, (str, bytes, int, float, bytearray)):
            raise TypeError
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise RecorderStartupError(f"parameter {name} must be an integer, got {value!r}") from exc
    if not number.is_integer():
        raise RecorderStartupError(f"parameter {name} must be an integer, got {value!r}")
    return int(number)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _exit_on_signal(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


def main(args: list[str] | None = None) -> None:
    rclpy.init(args=args)
    try:
        node = SkillRecorderShell()
    except (PipelineImportError, RecorderStartupError) as exc:
        print(str(exc), file=sys.stderr)
        if rclpy.ok():
            rclpy.shutdown()
        raise SystemExit(1) from exc
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _exit_on_signal)
    executor = MultiThreadedExecutor()
    executor.add_node(node)
    try:
        while rclpy.ok():
            executor.spin_once(timeout_sec=SHUTDOWN_POLL_S)
    except ExternalShutdownException:
        pass
    finally:
        node.interrupt_recording()
        executor.shutdown()
        executor.remove_node(node)
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
