#!/usr/bin/env bash
set -eo pipefail
cd "$(dirname "$0")"
source /opt/vulcanexus/jazzy/setup.bash
export RMW_IMPLEMENTATION=rmw_fastrtps_cpp ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends ffmpeg python3-venv ros-jazzy-audio-common-msgs

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
python3 -m venv "$work/venv"
python="$work/venv/bin/python"
"$python" -I -m pip install pytest .

colcon --log-base "$work/log" build --base-paths ros2 \
    --build-base "$work/build" --install-base "$work/install"
source "$work/install/setup.bash"
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
"$python" -m pytest -q tests
"$python" -m pytest -q tests/ros_recording_check.py
