import json
import os

from skill_recorder.video import import_video_as_demo as demo_import


def test_orphan_cleanup_preserves_the_original_video(tmp_path):
    source_dir = tmp_path / ".importing-source"
    orphan = tmp_path / ".importing-orphan"
    owner = {
        "state": "importing", "pid": os.getpid(), "process_start": "gone",
        **demo_import._owner_location(),
    }
    for directory in (source_dir, orphan):
        directory.mkdir()
        (directory / demo_import._OWNER_FILE).write_text(json.dumps(owner))
    source = source_dir / "source.mp4"
    source.write_bytes(b"original")
    demo_import._clean_orphans(tmp_path, source=source)
    assert not orphan.exists()
    assert source.read_bytes() == b"original"
