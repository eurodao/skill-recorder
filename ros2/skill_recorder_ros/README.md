# skill_recorder_ros

The `skill_recorder` node records colour images and narration into an MP4.
It keeps the original messages in `rosbag/` alongside the video.

For single-machine use, set `ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST` in each ROS 2 shell.
Otherwise, other computers on the same subnet may receive camera images and audio.

## Start the recorder

Follow the [video import example](../../README.md) to install the Python
package in `.venv`. In a Jazzy shell with `ros-jazzy-audio-common-msgs`
installed, run these commands from the recorder repository root.

```bash
colcon build --base-paths ros2
source install/setup.bash
export SKILL_PIPELINE_VENV="$PWD/.venv"
ros2 launch skill_recorder_ros recorder.launch.py
```

The default inputs are `/camera/camera/color/image_raw` (`sensor_msgs/msg/Image`)
and `/audio` (`audio_common_msgs/msg/AudioDataStamped`). Set `color_topic` and
`audio_topic` at launch to match your publishers. The separate `sensors.launch.py`
uses `realsense2_camera` and an ALSA capture device. Install `alsa-utils` to provide `arecord`.

To stream a live camera preview with microphone levels as JSON, keep stdin open and run
`python -m skill_recorder.live.preview --settings <recorder-yaml> --deadline <absolute-monotonic-time>`
in the ROS environment using the recorder's Python virtual environment.

## Record a demonstration

In another shell with the same ROS environment, send an eight-second goal.

```bash
ros2 action send_goal /skill_recorder/record skill_interfaces/action/RecordDemo \
  "{operator_id: 'operator-01', product_model_id: 'sample-board', duration_s: 8.0}" --feedback
```

Supply an operator ID and either a product model ID or a board model. Leave
`demo_id` empty to generate one. The node accepts one goal at a time and
does not overwrite existing demonstrations. It publishes status on
`/skill_recorder/status` (reliable, volatile).

The recorder waits for images and non-silent audio before starting. On success
the result identifies the folder under `~/skill_recordings/` containing the
MP4 and `demo_manifest.json`. Cancellation saves the usable segment. If an
input stops for more than two seconds during recording, the action reports
the missing topic and retains the raw bag without a manifest.
