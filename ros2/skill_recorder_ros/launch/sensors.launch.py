# Copyright 2026 euroDAO
# SPDX-License-Identifier: GPL-3.0-only
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, version 3 of the License.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.


"""Publish RealSense color and ALSA audio on the seedo topics."""

from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node


def generate_launch_description() -> LaunchDescription:
    return LaunchDescription([
        DeclareLaunchArgument("color_profile", default_value="640x480x30"),
        DeclareLaunchArgument("alsa_device", default_value="plughw:CARD=PCH,DEV=0"),
        Node(
            package="realsense2_camera", executable="realsense2_camera_node",
            namespace="camera", name="camera", output="screen",
            parameters=[{
                "camera_name": "camera",
                "enable_color": True,
                "enable_depth": False,
                "rgb_camera.color_profile": LaunchConfiguration("color_profile"),
                # Keep auto exposure from lowering the frame rate in low light.
                "rgb_camera.auto_exposure_priority": False,
            }],
        ),
        Node(
            package="skill_recorder_ros", executable="skill_audio_capture", output="screen",
            parameters=[{"topic": "/audio", "alsa_device": LaunchConfiguration("alsa_device")}],
        ),
    ])
