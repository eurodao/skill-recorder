# Record or import a demonstration

Import the functions from `skill_recorder.api`. The `test_api_examples` test
runs the [examples](examples/).

Supply a named `operator_id` and either `model` or `product_model_id`. The
manifest preserves `brand` and `model` as supplied and omits missing fields.
Set `output_root` to the directory that holds demonstrations, for example
`/workspace/demos`. The manifest resolves `bag.path` relative to its parent
directory (`/workspace` in this example).

## Record live

Call `record_live_demo` with `RecorderSettings` and a `demo_id` in a ROS 2
environment with colour images and timestamped PCM audio. The default
audio format is 16 kHz mono S16LE. Use `audio_capture` to specify
`sample_rate_hz`, `channels` and `source`.

Pass a `threading.Event` as `stop_event` and call `set()` to save a partial
recording. Without `duration_s`, recording continues until stopped.

If image or audio messages stop for over two seconds, the recorder reports
`camera_not_ready` or `microphone_not_ready` with the topic and interruption
time. It retains `rosbag/` and `recording_report.json` without creating a
manifest. Silent audio messages still count as incoming data.

## Import video

Pass a video with audio to `import_video_as_demo`. If it lacks a capture time,
supply `recorded_at` with a time zone. The demonstration ID combines the
product model ID, task abbreviation and a three-digit sequence number.
When the ID is missing, the prefix uses the brand and model or just the
model. A stable suffix distinguishes truncated or non-alphanumeric prefixes.
The generated prefix never populates `product_model_id`.

## Results and validation

Both functions return a dictionary with `demo_id`, `demo_folder`,
`duration_ms` and `status`. A successful import or full recording returns
`complete`. A usable partial recording returns `stopped`.

Check `DemoError.code` for `empty_field`, `demo_already_exists`,
`camera_not_ready`, `microphone_not_ready`, `recording_failed` or
`video_unreadable`. Conversion failures preserve the bag without creating
a manifest.

`validate_demo(demo_folder)` returns a list of problems. An empty list means
the format, filenames, sizes, hashes, video and audio passed validation.
