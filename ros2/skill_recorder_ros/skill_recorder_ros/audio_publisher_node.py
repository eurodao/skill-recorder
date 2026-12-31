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


"""Publish PCM chunks as ``audio_common_msgs/AudioDataStamped``.

The default source is ALSA. Set ``audio_source`` to ``fake`` to publish test audio without a microphone.
"""

from __future__ import annotations

import array
import os
import sys
import threading

import rclpy
from builtin_interfaces.msg import Time
from rclpy.node import Node, Publisher
from rclpy.parameter import Parameter
from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy

from skill_recorder_ros import declare_parameter
from skill_recorder_ros.pipeline_import import PipelineImportError, import_recorder_package

_AUDIO_QOS = QoSProfile(
    depth=10,
    history=HistoryPolicy.KEEP_LAST,
    reliability=ReliabilityPolicy.RELIABLE,
    durability=DurabilityPolicy.VOLATILE,
)


class AudioPublisher(Node):
    """Publish S16LE chunks on ``topic`` (default ``/audio``)."""

    def __init__(self, *, parameter_overrides: list[Parameter] | None = None) -> None:
        super().__init__("skill_audio_capture", parameter_overrides=parameter_overrides)
        declare_parameter(self, "topic", "/audio")
        declare_parameter(self, "pipeline_venv", "")
        declare_parameter(self, "audio_source", "alsa")
        declare_parameter(self, "alsa_device", "plughw:CARD=PCH,DEV=0")
        declare_parameter(self, "sample_rate", 16000)
        declare_parameter(self, "channels", 1)
        declare_parameter(self, "chunk_samples", 1600)

        venv = str(self.get_parameter("pipeline_venv").value)
        import_recorder_package(venv)
        from skill_recorder.live.audio_source import open_audio_source

        self._topic = str(self.get_parameter("topic").value)
        kind = str(self.get_parameter("audio_source").value).strip()
        self._fake = kind == "fake"
        try:
            self._source = open_audio_source(
                kind,
                device=str(self.get_parameter("alsa_device").value),
                sample_rate=_as_int(self.get_parameter("sample_rate").value, "sample_rate"),
                channels=_as_int(self.get_parameter("channels").value, "channels"),
                chunk_samples=_as_int(self.get_parameter("chunk_samples").value, "chunk_samples"),
                pace=True,
            )
        except ValueError as exc:
            raise PipelineImportError(str(exc)) from exc
        self._pub = self._make_publisher()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="skill_audio_capture", daemon=True)
        self._thread.start()
        self.get_logger().info(
            f"audio publisher on {self._topic} source={kind} "
            f"device={self.get_parameter('alsa_device').value}"
        )

    def _make_publisher(self) -> Publisher:
        try:
            from audio_common_msgs.msg import AudioDataStamped
        except ImportError as exc:
            raise PipelineImportError(
                "audio_common_msgs is not installed. "
                "sudo apt install ros-jazzy-audio-common-msgs"
            ) from exc
        self._msg_type = AudioDataStamped
        return self.create_publisher(AudioDataStamped, self._topic, _AUDIO_QOS)

    def _loop(self) -> None:
        from skill_recorder.live.audio_source import AudioCaptureError

        try:
            self._source.start()
            while not self._stop.is_set() and rclpy.ok():
                chunk = self._source.read_chunk()
                if chunk is None or self._stop.is_set():
                    return
                msg = self._msg_type()
                msg.header.stamp = _stamp(chunk.captured_at)
                msg.header.frame_id = "fake" if self._fake else "audio"
                msg.audio.data = array.array("B", chunk.data)
                self._pub.publish(msg)
        except AudioCaptureError as exc:
            if self._stop.is_set():
                return
            self.get_logger().fatal(str(exc))
            # Release the device before exiting the process so ROS launch sees the failure.
            self._source.close()
            os._exit(1)
        finally:
            self._source.close()

    def destroy_node(self) -> bool:
        self._stop.set()
        self._source.close()
        if self._thread is not threading.current_thread():
            self._thread.join(timeout=2)
        return super().destroy_node()


def _stamp(unix_time: float) -> Time:
    sec = int(unix_time)
    nanosec = int(round((unix_time - sec) * 1_000_000_000))
    if nanosec >= 1_000_000_000:
        sec += 1
        nanosec -= 1_000_000_000
    if nanosec < 0:
        sec -= 1
        nanosec += 1_000_000_000
    stamp = Time()
    stamp.sec = sec
    stamp.nanosec = nanosec
    return stamp


def _as_int(value: object, name: str) -> int:
    try:
        if not isinstance(value, (str, bytes, int, float, bytearray)):
            raise TypeError
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise PipelineImportError(f"parameter {name} must be an integer, got {value!r}") from exc
    if parsed <= 0:
        raise PipelineImportError(f"parameter {name} must be > 0, got {parsed}")
    return parsed


def main(args: list[str] | None = None) -> None:
    rclpy.init(args=args)
    try:
        node = AudioPublisher()
    except PipelineImportError as exc:
        print(str(exc), file=sys.stderr)
        if rclpy.ok():
            rclpy.shutdown()
        raise SystemExit(1) from exc
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
