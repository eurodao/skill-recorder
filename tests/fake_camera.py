from contextlib import nullcontext

import numpy as np
from skill_recorder.demo_format.recording_settings import RecorderSettings


def seedo_settings() -> RecorderSettings:
    return RecorderSettings.model_validate(
        {
            "learning_mode": "seedo",
            "roles": {
                "color": {
                    "topic": "/camera/camera/color/image_raw",
                    "type": "sensor_msgs/msg/Image",
                },
                "audio": {
                    "topic": "/audio",
                    "type": "audio_common_msgs/msg/AudioDataStamped",
                    "encoding": "pcm_s16le",
                },
            },
            "audio": {
                "type": "audio_common_msgs/msg/AudioDataStamped",
                "stamp_source": "capture",
                "chunk_samples": 1600,
            },
        }
    )


def write_bag(settings, bag_dir, silent=False, frames=31):
    from rosbags.rosbag2 import Writer
    from rosbags.typesys import Stores, get_types_from_msg, get_typestore

    store = get_typestore(Stores.LATEST)
    store.register(get_types_from_msg("uint8[] data\n", "audio_common_msgs/msg/AudioData"))
    store.register(
        get_types_from_msg(
            "std_msgs/Header header\naudio_common_msgs/AudioData audio\n",
            "audio_common_msgs/msg/AudioDataStamped",
        )
    )
    types = store.types

    def header(ms):
        stamp = types["builtin_interfaces/msg/Time"](123 + ms // 1000, ms % 1000 * 1000000)
        return types["std_msgs/msg/Header"](stamp, "test")

    with Writer(bag_dir, version=9) as writer:
        color, audio = [
            writer.add_connection(role.topic, role.type, typestore=store)
            for role in settings.roles.values()
        ]
        width, height = 32, 24
        samples = np.arange(frames * 640, dtype="<i2")
        if silent:
            samples.fill(0)
        for index in range(frames):
            image = types[color.msgtype](
                header(40 * index + index % 4 * 3),
                height,
                width,
                "bgr8",
                0,
                width * 3,
                np.full(height * width * 3, index * 6 % 256, dtype=np.uint8),
            )
            writer.write(
                color, 1_000_000_000 + index * 33_000_000, store.serialize_cdr(image, color.msgtype)
            )
            data = samples[index * 640 : (index + 1) * 640].view(np.uint8)
            chunk = types[audio.msgtype](
                header(index * 40), types["audio_common_msgs/msg/AudioData"](data)
            )
            writer.write(
                audio, 1_000_000_001 + index * 33_000_000, store.serialize_cdr(chunk, audio.msgtype)
            )


def fake_camera(monkeypatch, frames=31):
    from skill_recorder.live import record_live_demo as live
    from skill_recorder.live.engines import EngineRunResult

    class Camera:
        name = "test"
        silent = False

        def availability_errors(self):
            return []

        def run(self, *, settings, bag_dir, stop_event, on_started, **kwargs):
            on_started()
            write_bag(settings, bag_dir, self.silent, frames)
            stop_event.set()
            return EngineRunResult([], 0, stopped=stop_event.is_set())

    engine = Camera()
    monkeypatch.setattr(live, "Ros2BagEngine", lambda: engine)
    monkeypatch.setattr(live, "wait_for_inputs", lambda settings, stop: nullcontext())
    return engine
