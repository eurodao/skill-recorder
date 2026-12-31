from pathlib import Path

from skill_recorder.api import validate_demo


def run(demo_folder: Path) -> list[str]:
    return validate_demo(demo_folder)
