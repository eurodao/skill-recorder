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

from rcl_interfaces.msg import ParameterDescriptor
from rclpy.node import Node


def declare_parameter(node: Node, name: str, default: object) -> None:
    node.declare_parameter(name, default, ParameterDescriptor(dynamic_typing=True))
