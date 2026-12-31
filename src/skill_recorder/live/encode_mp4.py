from fractions import Fraction
from pathlib import Path
from typing import Protocol, runtime_checkable

import av
import numpy as np
from rosbags.highlevel import AnyReader
from rosbags.typesys import Stores, get_types_from_msg, get_typestore

from skill_recorder.demo_format.recording_settings import RecorderSettings

from .audio_source import pcm_is_all_zero
from .preflight import AudioMessage, ImageMessage, pcm_data, pixel_format

_VIDEO_TIME_BASE = Fraction(1, 1_000_000)


class Stamp(Protocol):
    sec: int
    nanosec: int


class Header(Protocol):
    stamp: Stamp


@runtime_checkable
class Stamped(Protocol):
    header: Header


def _stamp(message: object) -> int:
    if not isinstance(message, Stamped):
        raise ValueError("missing message header")
    stamp = message.header.stamp
    return int(stamp.sec * 1_000_000_000 + stamp.nanosec)


def image_frame(message: object, *, pad_even: bool) -> av.VideoFrame:
    if not isinstance(message, ImageMessage):
        raise ValueError("invalid color message")
    fmt = pixel_format(message.encoding)
    channels = 4 if fmt in {"rgba", "bgra"} else 3
    rows = np.frombuffer(message.data, dtype=np.uint8).reshape(message.height, message.step)
    pixels = rows[:, : message.width * channels].reshape(message.height, message.width, channels)
    if pad_even and (message.height % 2 or message.width % 2):
        pixels = np.pad(
            pixels, ((0, message.height % 2), (0, message.width % 2), (0, 0)), mode="edge"
        )
    return av.VideoFrame.from_ndarray(pixels, format=fmt)


def encode_mp4(
    settings: RecorderSettings, bag_dir: Path, destination: Path, sample_rate: int, channels: int
) -> tuple[int, int]:
    store = get_typestore(Stores.LATEST)
    store.register(get_types_from_msg("uint8[] data\n", "audio_common_msgs/msg/AudioData"))
    store.register(
        get_types_from_msg(
            "std_msgs/Header header\naudio_common_msgs/AudioData audio\n",
            "audio_common_msgs/msg/AudioDataStamped",
        )
    )
    with AnyReader([bag_dir], default_typestore=store) as reader:
        color = settings.roles["color"]
        audio = settings.roles["audio"]
        sources = [c for c in reader.connections if c.topic in {color.topic, audio.topic}]
        first: dict[str, object] = {}
        for connection, _, raw in reader.messages(connections=sources):
            if connection.topic not in first:
                first[connection.topic] = reader.deserialize(raw, connection.msgtype)
            if len(first) == 2:
                break
        if len(first) != 2:
            raise ValueError("recording needs both color and audio")
        origin = min(map(_stamp, first.values()))
        image = first[color.topic]
        if not isinstance(image, ImageMessage):
            raise ValueError("invalid color message")
        width, height = image.width, image.height
        with av.open(str(destination), "w") as output:
            video = output.add_stream("libx264", rate=Fraction(str(color.rate_hz or 30)))
            video.codec_context.width = width + width % 2
            video.codec_context.height = height + height % 2
            video.codec_context.pix_fmt = "yuv420p"
            video.codec_context.time_base = _VIDEO_TIME_BASE
            video.codec_context.max_b_frames = 0
            video.codec_context.thread_count = 2
            video.codec_context.options = {"preset": "veryfast"}
            sound = output.add_stream("aac", rate=sample_rate)
            layout = {1: "mono", 2: "stereo"}[channels]
            sound.codec_context.layout = layout
            sound.codec_context.format = "fltp"
            next_sample = 0
            frames = 0
            skipped = 0
            last_color_ns = None
            last_pts = -1
            audible = False
            for connection, _, raw in reader.messages(connections=sources):
                msg = reader.deserialize(raw, connection.msgtype)
                elapsed_ns = _stamp(msg) - origin
                if connection.topic == color.topic:
                    if elapsed_ns == last_color_ns:
                        skipped += 1
                        continue
                    last_color_ns = elapsed_ns
                    pts = round(elapsed_ns / 1000)
                    if pts <= last_pts:
                        raise ValueError("color timestamps must increase")
                    last_pts = pts
                    frame = image_frame(msg, pad_even=True)
                    frame.pts = pts
                    frame.time_base = _VIDEO_TIME_BASE
                    output.mux(video.encode(frame))
                    frames += 1
                else:
                    if not isinstance(msg, AudioMessage):
                        raise ValueError("invalid PCM message")
                    pcm = pcm_data(msg)
                    if not pcm or len(pcm) % (2 * channels):
                        raise ValueError("invalid PCM block")
                    audible |= not pcm_is_all_zero(pcm)
                    block = np.frombuffer(pcm, dtype="<i2").reshape(-1, channels)
                    offset = round(elapsed_ns * sample_rate / 1_000_000_000)
                    gap = offset - next_sample
                    if gap > 0 and (not next_sample or gap >= len(block) // 2):
                        if gap > 60 * sample_rate:
                            raise ValueError("audio timestamp gap exceeds 60 seconds")
                        block = np.pad(block, ((gap, 0), (0, 0)))
                    chunk = av.AudioFrame.from_ndarray(
                        np.ascontiguousarray(block.T), format="s16p", layout=layout
                    )
                    chunk.sample_rate = sample_rate
                    chunk.time_base = Fraction(1, sample_rate)
                    chunk.pts = next_sample
                    next_sample += len(block)
                    output.mux(sound.encode(chunk))
            if not audible or not frames:
                raise ValueError("no color frames or audio PCM is all zeros")
            output.mux(video.encode(None))
            output.mux(sound.encode(None))
            return frames, skipped
