from __future__ import annotations

import json
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Annotated, Literal, NotRequired, TypedDict, cast

from pydantic import Field, TypeAdapter

from .learning_modes import LearningMode

MANIFEST_SCHEMA_VERSION = "0.1"
DEFAULT_TASK_CLASS = "computer_teardown"
SHA256_HEX = r"[0-9a-f]{64}"


BoardStatus = Literal["exact", "corrected", "ambiguous", "not_in_library"]


class Recorder(TypedDict):
    name: str
    version: str


class Bag(TypedDict):
    storage_id: str
    path: str
    uri: NotRequired[str]
    sha256: NotRequired[Annotated[str, Field(pattern=f"^sha256:{SHA256_HEX}$")]]
    size_bytes: NotRequired[Annotated[int, Field(ge=1)]]
    duration_s: NotRequired[float]
    compression: NotRequired[str]


class Clock(TypedDict):
    use_sim_time: bool
    time_authority: str
    sync_source: NotRequired[str]
    master_clock: NotRequired[
        Annotated[str, Field(description="Reference stream role for timestamp alignment, such as color.")]
    ]
    max_observed_skew_ms: NotRequired[float]


class Frames(TypedDict):
    base: NotRequired[str]
    tool: NotRequired[str]
    camera_optical: NotRequired[str]


class Stream(TypedDict):
    role: Annotated[
        str,
        Field(
            description=(
                "Stream role: color, depth, camera_info, tf, tf_static, joint_states, wrench, gripper, or audio. "
                "Use suffixes for additional views, for example color_1."
            )
        ),
    ]
    topic: str
    type: str
    encoding: NotRequired[str]
    rate_hz: NotRequired[float]
    count: NotRequired[int]
    dropped: NotRequired[int]
    latched: NotRequired[bool]
    qos: NotRequired[str]


class Audio(TypedDict):
    type: NotRequired[Annotated[str, Field(description="Audio message type, for example AudioDataStamped.")]]
    stamp_source: NotRequired[Annotated[str, Field(description="Timestamp source: capture or receive.")]]
    chunk_samples: NotRequired[int]


class Marker(TypedDict):
    t: float
    label: str


class ManifestData(TypedDict):
    manifest_version: Literal["0.1"]
    demo_id: str
    learning_mode: Annotated[
        LearningMode, Field(description="Required learning mode. Determines which streams must be present.")
    ]
    recorded_at: Annotated[str, Field(json_schema_extra={"format": "date-time"})]
    operator_id: str
    recorder: Recorder
    bag: Bag
    clock: Clock
    frames: Frames
    streams: Annotated[list[Stream], Field(min_length=1)]
    task_hint: NotRequired[str]
    task_class: NotRequired[
        Annotated[str, Field(description="Task class, for example computer_teardown.")]
    ]
    board_brand: NotRequired[Annotated[str, Field(min_length=1)]]
    board_model: NotRequired[Annotated[str, Field(min_length=1)]]
    product_model_id: NotRequired[
        Annotated[
            str | None,
            Field(description="Product model identifier for exact or corrected matches, otherwise null."),
        ]
    ]
    board_status: NotRequired[BoardStatus]
    audio: NotRequired[Audio]
    markers: NotRequired[list[Marker]]


@cache
def manifest_schema() -> dict[str, object]:
    """Build the manifest 0.1 schema with inlined fields and no automatic field titles."""
    schema = TypeAdapter(ManifestData).json_schema()
    definitions = schema.pop("$defs")

    def inline(node: object) -> None:
        if not isinstance(node, dict):
            return
        if "$ref" in node:
            node.update(definitions[node.pop("$ref").split("/")[-1]])
        node.pop("title", None)
        if "properties" in node:
            node["additionalProperties"] = False
            for field in node["properties"].values():
                inline(field)
        if "items" in node:
            inline(node["items"])
        if "anyOf" in node:
            node["type"] = [row["type"] for row in node.pop("anyOf")]

    inline(schema)
    props = schema["properties"]
    props["manifest_version"].pop("type")
    mode = props["learning_mode"]
    mode.pop("type")
    mode["enum"] = [mode.pop("const")]
    schema.update({
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"https://eurodao.com/schemas/demo-manifest/{MANIFEST_SCHEMA_VERSION}/"
        "demo-manifest.schema.json",
        "title": "DemoManifest",
        "description": (
            "The recorder writes demo_manifest.json alongside the recorded media. "
            "Readers validate the manifest before loading the demonstration. "
            "The learning mode determines the required streams (color and audio)."
        ),
    })
    return schema


def validate_manifest_dict(data: Mapping[str, object]) -> list[str]:
    """Validate against the manifest schema and return any validation errors."""
    from jsonschema import Draft202012Validator

    validator = Draft202012Validator(manifest_schema())
    errors: list[str] = []
    for err in sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path)):
        pointer = "/" + "/".join(str(p) for p in err.absolute_path)
        errors.append(f"{pointer or '/'}: {err.message}")
    return errors


def load_manifest(path: str | Path) -> ManifestData:
    """Load a JSON or YAML manifest and validate it against the schema."""
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    if p.suffix.lower() in {".yaml", ".yml"}:
        import yaml

        data = yaml.safe_load(text)
    else:
        data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{p} must contain a JSON or YAML object")
    schema_errors = validate_manifest_dict(data)
    if schema_errors:
        detail = "; ".join(schema_errors[:5])
        raise ValueError(
            f"{p} failed demo-manifest schema {MANIFEST_SCHEMA_VERSION} validation "
            f"({len(schema_errors)} errors): {detail}"
        )
    return cast(ManifestData, data)
