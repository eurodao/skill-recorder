import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib import import_module
from threading import Event
from typing import Protocol, runtime_checkable

from skill_recorder.demo_format.recording_settings import RecorderSettings
from skill_recorder.demo_format.result import DemoError

from .audio_source import pcm_is_all_zero

_INPUT_TIMEOUT_S = 5
_PIXEL_FORMATS = {"rgb8": "rgb24", "bgr8": "bgr24", "rgba8": "rgba", "bgra8": "bgra"}


@dataclass(frozen=True)
class InputMonitor:
    subscriptions: Callable[[], dict[str, set[bytes]]]
    check: Callable[[float], DemoError | None]


def pixel_format(encoding: str) -> str:
    if encoding.lower() not in _PIXEL_FORMATS:
        raise DemoError(
            "camera_not_ready",
            f"unsupported encoding {encoding!r}, supported: {', '.join(_PIXEL_FORMATS)}",
        )
    return _PIXEL_FORMATS[encoding.lower()]


class Audio(Protocol):
    data: bytes


@runtime_checkable
class AudioMessage(Protocol):
    header: object
    audio: Audio


@runtime_checkable
class ImageMessage(Protocol):
    encoding: str
    width: int
    height: int
    step: int
    data: bytes


def pcm_data(message: AudioMessage) -> bytes:
    if getattr(message.header, "frame_id", "").strip().lower() == "fake":
        raise DemoError("microphone_not_ready", "fake audio source")
    return bytes(message.audio.data)


@contextmanager
def wait_for_inputs(
    settings: RecorderSettings, stop_event: Event
) -> Iterator[InputMonitor]:
    """Keep the preflight subscriptions connected until the bag stops."""
    rclpy = import_module("rclpy")
    get_message = import_module("rosidl_runtime_py.utilities").get_message
    deserialize = import_module("rclpy.serialization").deserialize_message
    qos = import_module("rclpy.qos")
    profile = qos.QoSProfile(depth=1, reliability=qos.ReliabilityPolicy.BEST_EFFORT)
    image_type = get_message(settings.roles["color"].type)
    audio_type = get_message(settings.roles["audio"].type)
    executor_type = import_module("rclpy.executors").SingleThreadedExecutor
    context = rclpy.Context()
    rclpy.init(args=[], context=context)
    ready: set[str] = set()
    received: set[str] = set()
    last = {"color": 0.0, "audio": 0.0}

    def color(data: bytes) -> None:
        if len(ready) == 2:
            received.add("color")
            return
        message = deserialize(data, image_type)
        pixel_format(message.encoding)
        if (
            message.width
            and message.height
            and message.step
            and len(message.data) >= message.height * message.step
        ):
            ready.add("color")

    def audio(data: bytes) -> None:
        if len(ready) == 2:
            received.add("audio")
            return
        message = deserialize(data, audio_type)
        if not pcm_is_all_zero(pcm_data(message)):
            ready.add("audio")

    def check(elapsed: float) -> DemoError | None:
        received.clear()
        # After a long pause DDS may still be delivering messages when we wake up.
        # Give both overdue streams a single shared window to catch up.
        overdue = {role for role in last if elapsed - last[role] > 2}
        started = time.monotonic()
        deadline = started + 0.3
        while True:
            # Otherwise only drain messages that are already available.
            timeout = max(0.0, deadline - time.monotonic()) if overdue - received else 0.0
            count = len(received)
            executor.spin_once(timeout_sec=timeout)
            if not timeout and len(received) == count:
                break
        now = elapsed + (time.monotonic() - started)
        for role in received:
            last[role] = now
        if overdue <= received:
            return None
        role = min(last, key=last.__getitem__)  # Color wins a tie.
        message = f"{settings.roles[role].topic} stopped at {last[role]:.1f} s into recording"
        if role == "color":
            return DemoError("camera_not_ready", message)
        return DemoError("microphone_not_ready", message)

    try:
        node = rclpy.create_node("skill_record_preflight", context=context)
        executor = executor_type(context=context)
        try:
            executor.add_node(node)
            node.create_subscription(image_type, settings.roles["color"].topic, color, profile, raw=True)
            node.create_subscription(audio_type, settings.roles["audio"].topic, audio, profile, raw=True)
            deadline = time.monotonic() + _INPUT_TIMEOUT_S
            while len(ready) < 2 and time.monotonic() < deadline:
                if stop_event.is_set():
                    raise DemoError("recording_failed", "stopped before recording")
                executor.spin_once(timeout_sec=0.1)
            if "color" not in ready:
                raise DemoError("camera_not_ready", settings.roles["color"].topic)
            if "audio" not in ready:
                raise DemoError("microphone_not_ready", settings.roles["audio"].topic)
            topics = settings.topics()

            def subscriptions() -> dict[str, set[bytes]]:
                return {
                    topic: {bytes(info.endpoint_gid) for info in node.get_subscriptions_info_by_topic(topic)}
                    for topic in topics
                }

            yield InputMonitor(subscriptions, check)
        finally:
            executor.shutdown()
            node.destroy_node()
    finally:
        context.try_shutdown()
