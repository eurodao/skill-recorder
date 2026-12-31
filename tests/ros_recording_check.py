import errno
import json
import os
import re
import shlex
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import av
import pytest
import rclpy
from action_msgs.msg import GoalStatus
from audio_common_msgs.msg import AudioDataStamped
from rcl_interfaces.srv import GetParameters
from rclpy.action import ActionClient
from rclpy.executors import MultiThreadedExecutor
from rclpy.parameter import Parameter
from rosbags.highlevel import AnyReader
from sensor_msgs.msg import Image
from skill_interfaces.action import RecordDemo
from skill_recorder.api import DemoError, RecorderSettings, record_live_demo, validate_demo
from skill_recorder.live import record_live_demo as live
from skill_recorder_ros.skill_recorder_node import SkillRecorderShell

CONFIG = Path(__file__).parents[1] / "ros2/skill_recorder_ros/config/seedo_recorder.yaml"


def stamp(message, microseconds):
    message.header.stamp.sec = 123 + microseconds // 1000000
    message.header.stamp.nanosec = (microseconds % 1000000) * 1000


@pytest.fixture
def recording(tmp_path):
    rclpy.init()
    shell = SkillRecorderShell(
        parameter_overrides=[
            Parameter("config_path", value=str(CONFIG)),
            Parameter("output_root", value=str(tmp_path / "demos")),
            Parameter("pipeline_venv", value=sys.prefix),
        ]
    )
    node = rclpy.create_node("sample_camera")
    executor = MultiThreadedExecutor(num_threads=3)
    executor.add_node(shell)
    executor.add_node(node)
    try:
        yield node, executor
    finally:
        shell.interrupt_recording()
        executor.shutdown()
        node.destroy_node()
        shell.destroy_node()
        rclpy.shutdown()


def wait_until_connected(node, executor):
    client = node.create_client(GetParameters, "/skill_recorder/get_parameters")
    deadline = time.monotonic() + 10
    answered = False
    while not answered:
        assert time.monotonic() < deadline
        answer = client.call_async(GetParameters.Request(names=["output_root"]))
        executor.spin_until_future_complete(answer, timeout_sec=0.5)
        answered = answer.done()


@pytest.fixture
def bag_process(tmp_path, monkeypatch):
    ros2 = shlex.quote(shutil.which("ros2"))
    pid_file = tmp_path / "bag.pid"
    wrapper = tmp_path / "ros2"

    def install(*, delay=False):
        wrapper.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = bag ] && [ "$2" = record ] && [ "$3" != -h ]; then\n'
            f'    echo "$$" > {shlex.quote(str(pid_file))}\n'
            + ('    sleep 3\n' if delay else '')
            + f'fi\nexec {ros2} "$@"\n'
        )
        wrapper.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
        return pid_file

    return install


def record(recording, *, cancel, disconnect=False, bag_pid=None):
    node, executor = recording
    request = RecordDemo.Goal(
        demo_id="ros-test", operator_id="operator-01", product_model_id="sample-board",
        duration_s=20.0 if cancel or disconnect else 3.0,
    )
    color = node.create_publisher(Image, "/camera/camera/color/image_raw", 10)
    audio = node.create_publisher(AudioDataStamped, "/audio", 10)
    client = ActionClient(node, RecordDemo, "/skill_recorder/record")
    assert client.wait_for_server(timeout_sec=5)
    wait_until_connected(node, executor)
    started = Event()

    def feedback(message):
        if message.feedback.state == "RECORDING":
            started.set()

    goal = client.send_goal_async(request, feedback_callback=feedback)
    executor.spin_until_future_complete(goal, timeout_sec=5)
    handle = goal.result()
    assert handle.accepted
    result = handle.get_result_async()

    def send(i):
        if i < (20 if disconnect else 30):
            image = Image(width=128, height=96, step=384, encoding="rgb8")
            image.data = bytes([i * 8 % 256]) * (128 * 96 * 3)
            stamp(image, i * 40000)
            color.publish(image)
        # Five frame periods per PCM block cover the full requested duration.
        audio_period = 5 if bag_pid else 1
        if i < 0 or i % audio_period == 0:
            sound = AudioDataStamped()
            sound.header.frame_id = "audio"
            sound.audio.data = b"\x00\x10\x00\xf0" * (320 * audio_period)
            stamp(sound, i * 40000)
            audio.publish(sound)

    deadline = time.monotonic() + 12
    # Discovery alone does not guarantee delivery to the best-effort preflight readers.
    while not started.is_set():
        assert not result.done() and time.monotonic() < deadline, result.result()
        if bag_pid is None or not bag_pid.exists():
            send(-1 if bag_pid else 0)
        executor.spin_once(timeout_sec=0.04)
    send_at = time.monotonic()
    for i in range(71 if bag_pid else 30):
        time.sleep(max(0.0, send_at + i * 0.04 - time.monotonic()))
        send(i)
    if cancel:
        time.sleep(0.2)
        response = handle.cancel_goal_async()
        executor.spin_until_future_complete(response, timeout_sec=5)
        assert response.result().goals_canceling
    executor.spin_until_future_complete(result, timeout_sec=12)
    return result.result()


def test_recording_stops_with_matching_frames(recording, bag_process):
    answer = record(recording, cancel=False, bag_pid=bag_process(delay=True))
    assert answer.status == GoalStatus.STATUS_SUCCEEDED, answer
    assert answer.result.duration_ms >= 3000, answer
    folder = Path(answer.result.demo_folder)
    assert validate_demo(folder) == []
    with av.open(str(next(folder.glob("*.mp4")))) as clip:
        frames = list(clip.decode(video=0))
    assert len(frames) == 30
    for i, frame in enumerate(frames):
        assert frame.time == pytest.approx(i * 0.04, abs=0.001)
        assert frame.to_ndarray(format="rgb24").mean() == pytest.approx(i * 8, abs=4)


@pytest.mark.parametrize(("mode", "message"), [
    ("timeout", "ros2 bag did not subscribe to: /missing_input"),
    ("cancel", "stopped before recording"),
    ("exit", "ros2 bag exited before subscribing"),
])
def test_bag_does_not_start(recording, tmp_path, bag_process, mode, message):
    node, _ = recording
    pid_file = bag_process()
    settings = RecorderSettings.from_yaml(CONFIG)
    color = node.create_publisher(Image, settings.roles["color"].topic, 10)
    audio = node.create_publisher(AudioDataStamped, settings.roles["audio"].topic, 10)
    if mode == "exit":
        settings.storage_id = "invalid_storage"
    else:
        settings.roles["extra"] = settings.roles["color"].model_copy(update={"topic": "/missing_input"})
        node.create_subscription(Image, "/missing_input", lambda _: None, 10)
    image = Image(width=128, height=96, step=384, encoding="rgb8", data=bytes(128 * 96 * 3))
    sound = AudioDataStamped()
    sound.audio.data = b"\x00\x10\x00\xf0" * 320
    states = []
    stop = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            record_live_demo, settings=settings, demo_id="unstarted", operator_id="operator-01",
            product_model_id="sample-board", output_root=tmp_path, stop_event=stop,
            on_progress=states.append,
        )
        deadline = time.monotonic() + 16
        while not future.done() and time.monotonic() < deadline:
            image.header.stamp = sound.header.stamp = node.get_clock().now().to_msg()
            color.publish(image)
            audio.publish(sound)
            if mode == "cancel" and color.get_subscription_count() > 1:
                stop.set()
            time.sleep(0.04)
        stop.set()
        with pytest.raises(DemoError, match=message) as error:
            future.result(timeout=3)
    assert error.value.code == "recording_failed"
    assert "RECORDING" not in states
    with pytest.raises(ProcessLookupError):
        os.killpg(int(pid_file.read_text()), 0)


def test_cancel_recording_keeps_the_demo(recording):
    answer = record(recording, cancel=True)
    assert answer.status == GoalStatus.STATUS_CANCELED, answer
    assert answer.result.status == "stopped"
    assert validate_demo(Path(answer.result.demo_folder)) == []


def test_cancel_recording_reports_save_failure(recording, monkeypatch):
    encode_mp4 = live.encode_mp4

    def encode_to_full_device(settings, bag_dir, destination, sample_rate, channels):
        destination.symlink_to("/dev/full")
        return encode_mp4(settings, bag_dir, destination, sample_rate, channels)

    monkeypatch.setattr(live, "encode_mp4", encode_to_full_device)
    answer = record(recording, cancel=True)
    assert os.strerror(errno.ENOSPC) in answer.result.message, answer
    assert answer.status == GoalStatus.STATUS_ABORTED, answer
    assert answer.result.status == "failed"


def test_action_aborts_when_inputs_stop(recording):
    answer = record(recording, cancel=False, disconnect=True)
    assert answer.status == GoalStatus.STATUS_ABORTED, answer
    assert answer.result.status == "failed"
    assert "camera_not_ready" in answer.result.message


def live_session(recording, tmp_path, mode):
    node, _ = recording
    settings = RecorderSettings.from_yaml(CONFIG)
    camera = node.create_publisher(Image, settings.roles["color"].topic, 10)
    mic = node.create_publisher(AudioDataStamped, settings.roles["audio"].topic, 10)
    stop = Event()
    started = None

    def progress(state):
        nonlocal started
        if state == "RECORDING":
            started = time.monotonic()

    # Start with live audio. Silent PCM later is still a live stream.
    image = Image(width=128, height=96, step=384, encoding="rgb8")
    image.data = bytes(128 * 96 * 3)
    sound = AudioDataStamped()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            record_live_demo, settings=settings, demo_id="live", operator_id="operator-01",
            product_model_id="sample-board", output_root=tmp_path, stop_event=stop, on_progress=progress,
            duration_s=4 if mode in ("timer", "pause") else 10,
        )
        while not future.done():
            elapsed = time.monotonic() - started if started is not None else 0
            image.header.stamp = sound.header.stamp = node.get_clock().now().to_msg()
            sound.audio.data = b"\x00\x10\x00\xf0" * 320 if elapsed < 1.5 else bytes(1280)
            if mode == "immediate" and started is not None:
                # Neither subscription receives another message after preflight.
                time.sleep(0.04)
                continue
            pause = mode == "pause" and 2 <= elapsed < 3
            tail = mode in ("manual", "timer") and elapsed >= 2.5
            if not pause and not tail and (mode != "color" or elapsed < 2):
                camera.publish(image)
            if mode != "audio" or elapsed < 2:
                mic.publish(sound)
            if mode == "manual" and elapsed >= 4:
                stop.set()
            time.sleep(0.04)
    assert started is not None
    return future, stop, time.monotonic() - started


@pytest.mark.parametrize(("role", "code", "topic"), [
    ("color", "camera_not_ready", "/camera/camera/color/image_raw"),
    ("audio", "microphone_not_ready", "/audio"),
])
def test_live_input_lost(recording, tmp_path, role, code, topic):
    result, stop, elapsed = live_session(recording, tmp_path, role)
    with pytest.raises(DemoError) as error:
        result.result()
    assert error.value.code == code and topic in str(error.value)
    assert re.search(r"stopped at (1\.9|2\.[01]) s", str(error.value))
    assert 3.9 <= elapsed < 5.2
    assert not stop.is_set()
    folder = tmp_path / "live"
    report = json.loads((folder / "recording_report.json").read_text())
    assert report["success"] is False and report["errors"] == [str(error.value)]
    assert not (folder / "demo_manifest.json").exists()
    with AnyReader([folder / "rosbag"]) as bag:
        assert {c.topic for c, _, _ in bag.messages()} == {"/camera/camera/color/image_raw", "/audio"}


def test_both_lost_after_preflight(recording, tmp_path):
    result, stop, elapsed = live_session(recording, tmp_path, "immediate")
    with pytest.raises(DemoError, match=r"camera_not_ready: .* stopped at 0\.0 s"):
        result.result()
    assert not stop.is_set() and 2 <= elapsed < 3.2


@pytest.mark.parametrize("mode", ["pause", "manual", "timer"])
def test_live_input_kept(recording, tmp_path, mode):
    result, stop, _ = live_session(recording, tmp_path, mode)
    assert result.result()["status"] == ("stopped" if mode == "manual" else "complete")
    assert stop.is_set() == (mode == "manual")
    assert validate_demo(tmp_path / "live") == []


@pytest.mark.parametrize("overrides", [{}, {"color_profile": "1280x720x15", "alsa_device": "hw:1,0"}])
def test_sensor_launch_parameters(overrides, monkeypatch):
    # ROS launch uses the distribution's lark. Keep venv packages first.
    monkeypatch.setattr(sys, "path", [*sys.path, "/usr/lib/python3/dist-packages"])
    from ament_index_python.packages import get_package_share_path
    from launch import LaunchContext
    from launch.actions import DeclareLaunchArgument
    from launch.launch_description_sources import PythonLaunchDescriptionSource
    from launch_ros.actions import Node
    from launch_ros.utilities import evaluate_parameters

    share = get_package_share_path("skill_recorder_ros")
    topics = RecorderSettings.from_yaml(share / "config/seedo_recorder.yaml").roles
    context = LaunchContext()
    context.launch_configurations.update(overrides)
    launch = PythonLaunchDescriptionSource(str(share / "launch/sensors.launch.py"))
    nodes = {}
    for action in launch.get_launch_description(context).entities:
        if isinstance(action, DeclareLaunchArgument):
            action.execute(context)
        else:
            assert isinstance(action, Node)
            params, = evaluate_parameters(context, action._Node__parameters)
            nodes[action.node_executable] = action, params
    assert len(nodes) == 2
    camera, params = nodes["realsense2_camera_node"]
    camera._perform_substitutions(context)
    assert camera.node_package == "realsense2_camera"
    assert camera.node_name + "/color/image_raw" == topics["color"].topic
    assert params["camera_name"] == "camera" and params["enable_color"] and not params["enable_depth"]
    assert params["rgb_camera.color_profile"] == overrides.get("color_profile", "640x480x30")
    assert params["rgb_camera.auto_exposure_priority"] is False
    mic, params = nodes["skill_audio_capture"]
    assert mic.node_package == "skill_recorder_ros" and params["topic"] == topics["audio"].topic
    assert params["alsa_device"] == overrides.get("alsa_device", "plughw:CARD=PCH,DEV=0")
