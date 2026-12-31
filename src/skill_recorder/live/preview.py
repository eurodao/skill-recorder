"""Read the configured topics and send one JSON line per preview frame."""

import argparse
import base64
import json
import math
import os
import select
import signal
import subprocess
import sys
import time
from fractions import Fraction
from importlib import import_module

import av
import numpy as np

from skill_recorder.demo_format.recording_settings import RecorderSettings
from skill_recorder.demo_format.result import DemoError

from .encode_mp4 import image_frame


def launch_sensors() -> subprocess.Popen[bytes]:
    # As with rosbag, arm the parent-death signal before checking for an early parent exit.
    # With no terminal ros2 launch forwards SIGINT to each node itself.
    return subprocess.Popen(
        [
            "setpriv", "--pdeathsig", "INT", "bash", "-c",
            '[[ $PPID == "$1" ]] || exit 1; shift; exec "$@"',
            "preview", str(os.getpid()), "ros2", "launch", "skill_recorder_ros", "sensors.launch.py",
        ],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def preview(settings: RecorderSettings, deadline: float) -> None:
    rclpy = import_module("rclpy")
    get_message = import_module("rosidl_runtime_py.utilities").get_message
    deserialize = import_module("rclpy.serialization").deserialize_message
    qos = import_module("rclpy.qos")
    profile = qos.QoSProfile(depth=1, reliability=qos.ReliabilityPolicy.BEST_EFFORT)
    color, audio = settings.roles["color"], settings.roles["audio"]
    image_type, audio_type = get_message(color.type), get_message(audio.type)
    last_image = last_audio = sent = -math.inf
    level = -100
    encoder = None

    def sound(raw: bytes) -> None:
        nonlocal last_audio, level
        pcm = deserialize(raw, audio_type).audio.data
        if not pcm or len(pcm) % 2:
            return
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float64)
        rms = math.sqrt(float(np.mean(samples * samples)))
        level = max(-100, round(20 * math.log10(rms / 32768))) if rms else -100
        last_audio = time.monotonic()

    def image(raw: bytes) -> None:
        nonlocal last_image, sent, encoder
        last_image = time.monotonic()
        if last_image - sent < 0.1 or last_image - last_audio > 2:
            return
        frame = image_frame(deserialize(raw, image_type), pad_even=False)
        if encoder is None or (encoder.width, encoder.height) != (frame.width, frame.height):
            encoder = av.CodecContext.create("mjpeg", "w")
            encoder.width, encoder.height = frame.width, frame.height
            encoder.pix_fmt = "yuvj420p"
            encoder.time_base = Fraction(1, 10)
        packet, = encoder.encode(frame)
        print(json.dumps({"jpeg": base64.b64encode(bytes(packet)).decode("ascii"), "level_db": level}), flush=True)
        sent = last_image

    sensors = None
    rclpy.init(args=[])
    try:
        node = rclpy.create_node("skill_record_preview")
        try:
            node.create_subscription(image_type, color.topic, image, profile, raw=True)
            node.create_subscription(audio_type, audio.topic, sound, profile, raw=True)
            listen_until = time.monotonic() + 2
            while rclpy.ok() and not select.select([sys.stdin], [], [], 0)[0]:
                now = time.monotonic()
                if now - min(last_image, last_audio) > 2:
                    if sent > -math.inf or now >= deadline:
                        error = "camera_not_ready" if last_image <= last_audio else "microphone_not_ready"
                        print(json.dumps({"error": error}), flush=True)
                        return
                    if sensors is None and now >= listen_until:
                        sensors = launch_sensors()
                rclpy.spin_once(node, timeout_sec=0.05)
        finally:
            node.destroy_node()
    finally:
        if sensors is not None:
            sensors.send_signal(signal.SIGINT)
            sensors.wait()
        rclpy.try_shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--settings", required=True)
    parser.add_argument("--deadline", type=float, required=True)
    args = parser.parse_args()
    try:
        preview(RecorderSettings.from_yaml(args.settings), args.deadline)
    except DemoError as exc:
        print(json.dumps({"error": exc.code}), flush=True)
    except Exception:
        print(json.dumps({"error": "recorder_unavailable"}), flush=True)
