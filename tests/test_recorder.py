from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
from pathlib import Path
from threading import Event

import pytest
from fake_camera import fake_camera, seedo_settings, write_bag
from skill_recorder.api import DemoError, record_live_demo, validate_demo


def _session_kwargs(tmp_path: Path, demo_id: str = "demo1") -> dict:
    return {
        "settings": seedo_settings(),
        "demo_id": demo_id,
        "product_model_id": "sample-board",
        "operator_id": "op1",
        "output_root": tmp_path,
        "duration_s": 1.0,
    }


def test_record_live_demo_refuses_an_existing_package_without_rewriting_it(tmp_path: Path) -> None:
    bag = tmp_path / "demo1"
    bag.mkdir()
    manifest = bag / "demo_manifest.json"
    report = bag / "recording_report.json"
    manifest.write_text('{"demo_id": "demo1"}\n', encoding="utf-8")
    report.write_text('{"success": true, "errors": []}\n', encoding="utf-8")
    before_manifest = manifest.read_bytes()
    before_report = report.read_bytes()
    with pytest.raises(DemoError, match="demo_already_exists") as error:
        record_live_demo(**_session_kwargs(tmp_path))
    assert str(bag) in str(error.value)
    assert manifest.read_bytes() == before_manifest
    assert report.read_bytes() == before_report
    assert not (bag / "demo_manifest.partial.json").exists()


def test_api_examples(tmp_path, monkeypatch):
    fake_camera(monkeypatch)
    from skill_recorder.api.examples import import_video_as_demo, record_live_demo, validate_demo

    root = tmp_path / "demos"
    live = record_live_demo.run(seedo_settings(), root, Event())
    assert live["status"] == "stopped"
    folder = Path(live["demo_folder"])
    video = next(folder.glob("*.mp4"))
    imported = import_video_as_demo.run(video, root)
    assert imported["status"] == "complete"
    assert live["duration_ms"] == imported["duration_ms"]
    assert validate_demo.run(Path(imported["demo_folder"])) == []


def test_import_keeps_source_in_orphan_under_symlinked_parent(tmp_path):
    from skill_recorder.api.examples import import_video_as_demo
    from skill_recorder.video.import_video_as_demo import _owner_location

    parent = tmp_path / "alias"
    parent.symlink_to(tmp_path, target_is_directory=True)
    staging = tmp_path / "demos" / ".importing-old"
    staging.mkdir(parents=True)
    owner = {**_owner_location(), "state": "importing", "pid": os.getpid(), "process_start": "previous-boot"}
    (staging / ".import-owner.json").write_text(json.dumps(owner))
    video = staging / "source.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=64x48",
        "-f", "lavfi", "-i", "sine", "-t", "1", str(video),
    ], check=True)
    original = video.read_bytes()
    import_video_as_demo.run(video, parent / "demos")
    assert video.read_bytes() == original


def test_silent_recording_produces_no_demo(tmp_path, monkeypatch):
    fake_camera(monkeypatch).silent = True
    with pytest.raises(DemoError, match="audio PCM is all zeros"):
        record_live_demo(**_session_kwargs(tmp_path))
    folder = tmp_path / "demo1"
    assert not list(folder.glob("*.mp4"))
    assert not (folder / "demo_manifest.json").exists()


@pytest.fixture
def recording_command(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    (tmp_path / "rclpy.py").write_text("""
import sys
from unittest.mock import Mock
from pathlib import Path

for name in ("rosidl_runtime_py.utilities", "rclpy.executors", "rclpy.qos"):
    sys.modules[name] = Mock()
sys.modules["rclpy.serialization"] = Mock(deserialize_message=lambda data, kind: data)
Context = init = Mock()

def subscribe(kind, topic, callback, qos, *, raw):
    assert raw
    if topic == "/audio":
        callback(Mock(header=Mock(frame_id="audio"), audio=Mock(data=b"ab")))
    else:
        callback(Mock(width=1, height=1, step=3, data=b"abc", encoding="rgb8"))

def subscriptions(topic):
    return [Mock(endpoint_gid=[1])] if Path("pid").exists() else []

create_node = Mock(return_value=Mock(
    create_subscription=subscribe, get_subscriptions_info_by_topic=subscriptions,
))
""")
    ros2 = tmp_path / "ros2"
    ros2.write_text("""#!/usr/bin/env python3
import os
import signal
import sys
from pathlib import Path

if "-h" in sys.argv:
    sys.exit(0)
signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
signal.alarm(20)
Path("input").rename(sys.argv[sys.argv.index("--output") + 1])
Path("pid").write_text(str(os.getpid()))
signal.pause()
""")
    ros2.chmod(0o755)
    settings = seedo_settings()
    (tmp_path / "settings.yaml").write_text(settings.model_dump_json())
    write_bag(settings, tmp_path / "input")
    return [
        str(Path(sys.executable).with_name("skill-record")),
        "--settings", "settings.yaml", "--task-class", "computer_teardown",
        "--board-brand", "Example", "--board-model", "Sample Board",
        "--operator-id", "operator-01", "--demo-id", "take", "--out-dir", "demos",
    ]


def test_record_cli_signal_stops_child_and_keeps_demo(tmp_path, recording_command):
    pid_file = tmp_path / "pid"
    proc = subprocess.Popen(
        [*recording_command, "--product-model-id", "test-board"], cwd=tmp_path,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert select.select([proc.stderr], [], [], 10)[0]
        assert json.loads(proc.stderr.readline()) == {"progress": "RECORDING"}
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
        with pytest.raises(ProcessLookupError):
            os.killpg(int(pid_file.read_text()), 0)
        pid_file.unlink()
        assert proc.returncode == 0
        assert json.loads(proc.stdout.read())["status"] == "stopped"
        assert [json.loads(line) for line in proc.stderr] == [{"progress": "FINALIZING"}]
        folder = tmp_path / "demos" / "take"
        assert json.loads((folder / "demo_manifest.json").read_text())["product_model_id"] == "test-board"
        assert validate_demo(folder) == []
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if pid_file.exists() and pid_file.stat().st_size:
            try:
                os.killpg(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
