"""Read-only media probing shared by demo import and adoption (no CLI dependency)."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import NotRequired, TypedDict


class MediaUnavailableError(Exception):
    """A required external media command cannot run."""


class MediaRejectedError(ValueError):
    """The input cannot serve as a video carrier."""


def media_command(name: str) -> str:
    executable = shutil.which(name)
    if executable is None:
        raise MediaUnavailableError(f"{name} was not found on PATH")
    return executable


class MediaStream(TypedDict, total=False):
    index: int
    codec_type: str
    codec_name: str
    codec_tag_string: str
    disposition: dict[str, int]
    avg_frame_rate: str
    sample_rate: str
    nb_frames: str
    pix_fmt: str
    width: int
    height: int
    channels: int


class MediaFormat(TypedDict):
    duration: str
    tags: NotRequired[dict[str, str]]


class MediaProbe(TypedDict):
    streams: list[MediaStream]
    format: MediaFormat


def probe_video(
    path: Path, *, run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run
) -> MediaProbe:
    """Require a readable file, at least one video stream and positive duration."""
    executable = media_command("ffprobe")
    try:
        with path.open("rb") as stream:
            stream.read(1)
    except OSError as exc:
        raise MediaRejectedError(f"Cannot read video {path}: {exc}") from exc
    try:
        completed = run(
            [executable, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except OSError as exc:
        raise MediaUnavailableError(f"Could not run ffprobe: {exc}") from exc
    if completed.returncode:
        raise MediaRejectedError(f"ffprobe rejected {path}: {completed.stderr.strip()}")
    try:
        data: MediaProbe = json.loads(completed.stdout)
        duration = float(data["format"]["duration"])
        video = any(s.get("codec_type") == "video" for s in data["streams"])
        if not video or not math.isfinite(duration) or duration <= 0:
            raise ValueError("A video stream with positive duration is required")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise MediaRejectedError(f"Invalid ffprobe metadata for {path}: {exc}") from exc
    return data


def major_brand(probe: MediaProbe) -> str | None:
    value = probe.get("format", {}).get("tags", {}).get("major_brand")
    return value if isinstance(value, str) else None


def is_mp4(probe: MediaProbe) -> bool:
    """Positive MP4 brand identification; MOV and MP4 share ffprobe format_name.

    Unknown brands are remuxed, never accepted just because they are not QuickTime.
    """
    brand = (major_brand(probe) or "").strip()
    return brand in {"isom", "mp41", "mp42", "avc1", "M4V", "M4A", "MSNV"} or (
        len(brand) == 4 and brand.startswith("iso") and brand[3] in "23456789"
    )
