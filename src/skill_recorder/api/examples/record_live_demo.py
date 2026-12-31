from pathlib import Path
from threading import Event

from skill_recorder.api import DemoResult, RecorderSettings, record_live_demo


def run(settings: RecorderSettings, output_root: Path, stop_event: Event) -> DemoResult:
    return record_live_demo(
        settings=settings,
        demo_id="take-001",
        product_model_id="sample-board",
        operator_id="operator-01",
        output_root=output_root,
        stop_event=stop_event,
        duration_s=10,
    )
