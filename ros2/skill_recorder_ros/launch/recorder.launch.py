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


"""Start the recorder node with the bundled settings by default."""

import os

from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration, PathJoinSubstitution
from launch_ros.actions import Node
from launch_ros.substitutions import FindPackageShare


def generate_launch_description() -> LaunchDescription:
    return LaunchDescription(
        [
            DeclareLaunchArgument(
                "config",
                default_value=PathJoinSubstitution(
                    [
                        FindPackageShare("skill_recorder_ros"),
                        "config",
                        "seedo_recorder.yaml",
                    ]
                ),
            ),
            DeclareLaunchArgument("output_root", default_value="~/skill_recordings"),
            DeclareLaunchArgument(
                "pipeline_venv",
                default_value=os.environ.get("SKILL_PIPELINE_VENV", ""),
            ),
            DeclareLaunchArgument("default_duration_s", default_value="10.0"),
            DeclareLaunchArgument("color_topic", default_value=""),
            DeclareLaunchArgument("audio_topic", default_value=""),
            DeclareLaunchArgument("audio_source", default_value="alsa"),
            DeclareLaunchArgument("alsa_device", default_value="plughw:CARD=PCH,DEV=0"),
            DeclareLaunchArgument("sample_rate", default_value="16000"),
            DeclareLaunchArgument("channels", default_value="1"),
            DeclareLaunchArgument("chunk_samples", default_value="0"),
            Node(
                package="skill_recorder_ros",
                executable="skill_recorder",
                name="skill_recorder",
                output="screen",
                emulate_tty=True,
                parameters=[
                    {
                        "config_path": LaunchConfiguration("config"),
                        "output_root": LaunchConfiguration("output_root"),
                        "pipeline_venv": LaunchConfiguration("pipeline_venv"),
                        "default_duration_s": LaunchConfiguration("default_duration_s"),
                        "color_topic": LaunchConfiguration("color_topic"),
                        "audio_topic": LaunchConfiguration("audio_topic"),
                        "audio_source": LaunchConfiguration("audio_source"),
                        "alsa_device": LaunchConfiguration("alsa_device"),
                        "sample_rate": LaunchConfiguration("sample_rate"),
                        "channels": LaunchConfiguration("channels"),
                        "chunk_samples": LaunchConfiguration("chunk_samples"),
                    }
                ],
            ),
        ]
    )
