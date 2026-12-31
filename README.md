# Skill Recorder

[![License: GPL-3.0-only](https://img.shields.io/badge/License-GPL--3.0--only-blue.svg)](LICENSE)

A ROS 2 recorder for colour video and spoken demonstrations. You can also
import an existing video without running ROS. Both paths produce an MP4 and
a manifest that [Skill Synthesizer](https://github.com/eurodao/skill-synthesizer)
can read.

In configuration files and recording data, `seedo` means human demonstration
mode, which records colour video and speech without robot motion data.

## Import a video

Run these commands from the repository root on Ubuntu 24.04 with Python
3.12, `python3-venv` and FFmpeg installed. The first command makes a
two-second video with a test tone. Skip it to use your own `demo.mp4`
with audio and update the recording details below.

```bash
ffmpeg -v error -f lavfi -i testsrc2=size=128x96:rate=10 \
  -f lavfi -i sine=frequency=440:sample_rate=16000 -t 2 -c:v libx264 -c:a aac demo.mp4
python3 -m venv .venv
.venv/bin/python -I -m pip install .
.venv/bin/python - <<'PY'
from skill_recorder.api import import_video_as_demo
print(import_video_as_demo("demo.mp4", output_root="demos", product_model_id="sample-board",
                           operator_id="Example Engineer", recorded_at="2026-12-28T08:00:00+01:00"))
PY
```

Look for `complete` in the result. The printed `demo_folder` under `demos/`
contains the video and `demo_manifest.json`.

## ROS 2 and tests

The [recorder node](ros2/skill_recorder_ros/README.md) provides the
`RecordDemo` action. This repository also supplies the shared ROS 2
[actions and messages](ros2/skill_interfaces/).

Run `./ci.sh` as root in the Vulcanexus Jazzy container specified in
[CI](.github/workflows/ci.yml). It installs dependencies, builds the
ROS packages with colcon, runs the Python tests and records simulated
camera and audio messages over Fast DDS. No devices or credentials are required.

## License

Copyright © 2026 euroDAO SAS.

Code: [GNU General Public License v3.0 only](LICENSE) (`SPDX-License-Identifier: GPL-3.0-only`).

The EU emblem and the ARISE logo in `assets/` belong to their respective owners. They are included for funding acknowledgement only and are not covered by this repository's licenses.

## Maintainer

**euroDAO SAS**, Montpellier, France · [eurodao.com](https://eurodao.com) · info@eurodao.com

## Acknowledgements

Developed by euroDAO SAS within the MENTOR experiment of the ARISE project, for the ARISE Catalog.

<img src="assets/eu-co-funded.png" alt="Co-funded by the European Union" height="60">&nbsp;&nbsp;<img src="assets/arise-logo.jpg" alt="ARISE project" height="40">

Funded by the European Union. Views and opinions expressed are however those of the author(s) only and do not necessarily reflect those of the European Union or European Commission. Neither the European Union nor the granting authority can be held responsible for them. Co-funded under Horizon Europe Programme of the European Union under Grant Agreement no. 101135784.
