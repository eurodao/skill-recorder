"""Use best effort for RealSense color images so the recorder can receive them."""

from __future__ import annotations

from pathlib import Path

from skill_recorder.demo_format.recording_settings import RecorderSettings


def write_best_effort_overrides(settings: RecorderSettings, dest: Path) -> Path | None:
    """Write overrides for roles whose ``qos`` is ``best_effort``.

    Returns the path, or ``None`` when no role needs an override. Audio is
    published reliable by this package and is left off the file.
    """
    profiles: dict[str, dict[str, object]] = {}
    for rc in settings.roles.values():
        if rc.qos != "best_effort":
            continue
        profiles[rc.topic] = {
            "reliability": "best_effort",
            "durability": "volatile",
            "history": "keep_last",
            "depth": 5,
        }
    if not profiles:
        return None
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    import yaml

    dest.write_text(yaml.safe_dump(profiles, sort_keys=False), encoding="utf-8")
    return dest
