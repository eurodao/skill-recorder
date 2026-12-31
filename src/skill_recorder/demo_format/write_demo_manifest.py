from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path

from .demo_manifest import Audio, ManifestData, Stream, validate_manifest_dict
from .demo_media import MediaProbe
from .recording_settings import RecorderSettings


def utc_now_iso() -> str:
    """Current UTC timestamp in schema-friendly form."""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_rosbag_metadata(bag_dir: str | Path) -> dict[str, object]:
    """Load rosbag2 metadata.yaml from a bag directory."""
    import yaml

    path = Path(bag_dir) / "metadata.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a YAML object")
    info = data.get("rosbag2_bagfile_information", data)
    if not isinstance(info, dict):
        raise ValueError(f"{path} missing rosbag2_bagfile_information object")
    return info


def check_recording(settings: RecorderSettings, bag_dir: Path) -> list[str]:
    metadata = load_rosbag_metadata(bag_dir)
    topics = metadata["topics_with_message_count"]
    if not isinstance(topics, list):
        raise ValueError("invalid topics_with_message_count")
    counts = {
        row["topic_metadata"]["name"]: int(row["message_count"])
        for row in topics
    }
    warnings = []
    for role, stream in settings.roles.items():
        if counts.get(stream.topic, 0) <= 0:
            if role in settings.required_roles:
                raise ValueError(f"required role '{role}' has no recorded messages")
            warnings.append(f"optional role '{role}' has no recorded messages")
    if "tf_static" not in settings.roles or counts.get(settings.roles["tf_static"].topic, 0) <= 0:
        warnings.append("tf_static not recorded: hand-eye/camera extrinsics missing")
    return warnings


def _streams(probe: MediaProbe) -> tuple[list[Stream], Audio | None]:
    streams: list[Stream] = []
    audio: Audio | None = None
    counts = {"video": 0, "audio": 0}
    for stream in probe["streams"]:
        kind = stream.get("codec_type")
        if kind is None or kind not in counts:
            continue
        index = counts[kind]
        counts[kind] += 1
        role = "color" if kind == "video" else "audio"
        codec = stream.get("codec_name")
        if not isinstance(codec, str) or not codec:
            raise ValueError(f"ffprobe did not report codec_name for the {kind} stream")
        row: Stream = {
            "role": role if index == 0 else f"{role}_{index}",
            "topic": f"{kind}{index}",
            "type": codec,
        }
        rate = stream.get("avg_frame_rate") if kind == "video" else stream.get("sample_rate")
        try:
            rate_hz = float(Fraction(rate or ""))
            if math.isfinite(rate_hz) and rate_hz > 0:
                row["rate_hz"] = rate_hz
        except (ValueError, TypeError, ZeroDivisionError):
            pass
        count = stream.get("nb_frames")
        if isinstance(count, str) and count.isdigit():
            row["count"] = int(count)
        if kind == "video" and stream.get("pix_fmt"):
            row["encoding"] = stream["pix_fmt"]
        if kind == "audio" and audio is None:
            audio = {"type": codec, "stamp_source": "container"}
        streams.append(row)
    return streams, audio


def build_demo_manifest(
    *,
    directory: Path,
    carrier: str,
    probe: MediaProbe,
    recorded_at: str,
    brand: str | None,
    model: str | None,
    product_model_id: str | None,
    task_class: str,
    task_hint: str | None,
    operator_id: str,
    recorder_name: str = "external-video",
    size: int | None = None,
    sha: str | None = None,
) -> ManifestData:
    streams, audio = _streams(probe)
    data: ManifestData = {
        "manifest_version": "0.1",
        "demo_id": directory.name,
        "learning_mode": "seedo",
        "recorded_at": recorded_at,
        "operator_id": operator_id,
        "recorder": {"name": recorder_name, "version": "0.1"},
        "bag": {
            "storage_id": "mp4",
            "path": f"{directory.parent.name}/{directory.name}/{carrier}",
            "duration_s": float(probe["format"]["duration"]),
        },
        "clock": {"use_sim_time": False, "time_authority": "camera"},
        "frames": {},
        "streams": streams,
        "task_class": task_class,
    }
    if brand and brand.strip():
        data["board_brand"] = brand
    if model and model.strip():
        data["board_model"] = model
    if product_model_id and product_model_id.strip():
        data["product_model_id"] = product_model_id
    if task_hint is not None:
        data["task_hint"] = task_hint
    if audio is not None:
        data["audio"] = audio
    if size is not None and sha is not None:
        data["bag"].update({"size_bytes": size, "sha256": f"sha256:{sha}"})
    errors = validate_manifest_dict(data)
    if errors:
        raise ValueError("Manifest failed schema validation: " + "; ".join(errors))
    return data


def write_json(path: str | Path, obj: Mapping[str, object]) -> Path:
    """Write a JSON object with stable formatting."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"
    path.write_text(text, encoding="utf-8")
    return path
