from pathlib import Path

from skill_recorder.api import DemoResult, import_video_as_demo


def run(video: Path, output_root: Path) -> DemoResult:
    return import_video_as_demo(
        video,
        product_model_id="sample-board",
        operator_id="operator-01",
        output_root=output_root,
        recorded_at="2026-07-14T08:15:20Z",
    )
