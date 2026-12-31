from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import unicodedata
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import NotRequired, TypedDict

from skill_recorder.demo_format.demo_manifest import DEFAULT_TASK_CLASS, ManifestData
from skill_recorder.demo_format.demo_media import (
    MediaProbe,
    MediaRejectedError,
    MediaStream,
    MediaUnavailableError,
    is_mp4,
    major_brand,
    media_command,
    probe_video,
)
from skill_recorder.demo_format.result import DemoError, DemoResult, demo_result, require_identity
from skill_recorder.demo_format.validate_demo import (
    _CHECKS,
    _utc_date,
    canonical_carrier_name,
    sha256_stream,
    verify_demo_dir,
)
from skill_recorder.demo_format.write_demo_manifest import build_demo_manifest, write_json

_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]{2,63}$")
_OWNER_FILE = ".import-owner.json"
_OWNER_PENDING = _OWNER_FILE + ".tmp"
_PUBLISH_ATTEMPTS = 20


class DemoImportRejected(ValueError):
    """Valid request refused by input state or identity rules."""


class DemoImportInterrupted(BaseException):
    """Unwind subprocesses before best-effort staging cleanup and a signal exit."""

    def __init__(self, signum: int):
        self.signum = signum
        super().__init__(f"Import interrupted by {signal.Signals(signum).name}")


def _owner_location() -> dict[str, object]:
    try:
        namespace = os.readlink("/proc/self/ns/pid")
    except OSError:
        namespace = None
    return {"hostname": socket.gethostname(), "pid_namespace": namespace}


class ManifestFields(TypedDict):
    recorded_at: str
    brand: str | None
    model: str | None
    product_model_id: str | None
    task_class: str
    task_hint: str | None
    operator_id: str


def _process_start(pid: int) -> str | None:
    """Linux process identity, including boot ID to reject PID reuse after reboot."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError) as exc:
        # A hidden/unmounted procfs can also make a live PID's stat unavailable.
        # Signal 0 checks existence without signalling or modifying the process.
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        raise OSError(f"Cannot read the start time of live process {pid}") from exc
    if fields[0] in {"Z", "X"}:
        return None
    # Failure to read the boot identity does not establish that the PID is dead.
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if not boot:
        raise OSError("Cannot read the system boot ID")
    return f"{boot}:{fields[19]}"  # stat field 22; fields starts at field 3.


@contextmanager
def _locked_root(root: Path) -> Iterator[int]:
    """Serialize candidate selection and publication, not staging or owner writes.

    A directory lock leaves no lock-file artifact. Recheck the inode after locking:
    a failed first import may have removed the empty root while we waited.
    """
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if os.fstat(fd).st_ino != root.stat().st_ino:
            raise FileNotFoundError(f"Demonstration directory was replaced: {root}")
        yield fd
    finally:
        os.close(fd)


def _check_staging_evidence(directory: Path) -> None:
    """Refuse deletion when completed or pending metadata is present."""
    if os.path.lexists(directory / "demo_manifest.json"):
        raise ValueError("Keeping completed import because demo_manifest.json exists")
    if os.path.lexists(directory / "demo_manifest.json.tmp"):
        raise ValueError("Keeping staging directory because a temporary manifest exists")
    if os.path.lexists(directory / _OWNER_PENDING):
        raise ValueError("Incomplete owner record. Cannot determine whether to keep the staging directory")


def _clean_orphans(root: Path, *, source: Path) -> list[str]:
    stale = []

    def warn(directory: Path, reason: object) -> None:
        stale.append(str(directory))
        print(f"Warning: inspect staging directory {directory}, which was left in place: {reason}", file=sys.stderr)

    if root.is_symlink():
        raise DemoImportRejected(f"The output root must not be a symbolic link: {root}")
    location = _owner_location()
    for directory in sorted(root.glob(".importing-*")):
        try:
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError("Expected a directory that can be removed safely")
            if source.is_relative_to(directory.resolve()):
                raise ValueError("Contains the source video for this import")
            _check_staging_evidence(directory)
            owner_path = directory / _OWNER_FILE
            if owner_path.is_symlink():
                raise ValueError("The owner record is a symbolic link")
            try:
                owner = json.loads(owner_path.read_text())
            except FileNotFoundError:
                raise ValueError("Cannot confirm orphan status without an owner record") from None
            if not isinstance(owner, dict):
                raise ValueError("The owner record must contain a JSON object")
            if owner.get("state") in {"retained", "verify_failed"}:
                raise ValueError("The owner marked the directory for manual review")
            if owner.get("state") != "importing":
                raise ValueError("Cannot confirm this directory is orphaned because the owner state is not importing")
            if any(
                not isinstance(owner.get(key), str) or not owner[key] or owner[key] != value
                for key, value in location.items()
            ):
                raise ValueError("Cannot verify that the owner used the same hostname and PID namespace")
            pid, recorded_start = owner["pid"], owner["process_start"]
            if (
                type(pid) is not int
                or pid < 1
                or not isinstance(recorded_start, str)
                or not recorded_start
            ):
                raise ValueError("Invalid owner PID or process start time")
            start = _process_start(pid)
            if start is not None and start == recorded_start:
                raise ValueError(f"The owner process is still running (PID {pid})")
            # The owner may have finished writing metadata and died after the
            # first check. Recheck only once its recorded process is gone.
            _check_staging_evidence(directory)
        except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError) as exc:
            warn(directory, exc)
            continue
        # Only a readable importing owner whose process is certainly gone can
        # reach deletion. Registration and owner updates need no shared lock.
        try:
            shutil.rmtree(directory)
        except FileNotFoundError:
            if os.path.lexists(directory):
                warn(directory, "The contents changed during cleanup")
        except OSError as exc:
            warn(directory, exc)
    return stale


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_owner(directory: Path, owner: dict[str, object]) -> None:
    """Replace whole owner records; unfinished writes remain evidence for recovery."""
    pending = directory / _OWNER_PENDING
    with pending.open("x", encoding="utf-8") as stream:
        json.dump(owner, stream, ensure_ascii=False, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(pending, directory / _OWNER_FILE)
    _sync_directory(directory)


class _Staging:
    def __init__(self) -> None:
        self.directory: Path | None = None
        self.created_root: Path | None = None
        self.preserve = False
        self.owner: dict[str, object] = {}

    def create(self, root: Path) -> Path:
        self.owner = {
            **_owner_location(),
            "pid": os.getpid(),
            "process_start": _process_start(os.getpid()),
            "state": "importing",
        }
        if self.owner["process_start"] is None:
            raise OSError("Cannot determine the import process start time")
        while True:
            try:
                root.mkdir()
                self.created_root = root
            except FileExistsError:
                if root.is_symlink() or not root.is_dir():
                    raise DemoImportRejected(f"The output root must be a directory without a symlink: {root}") from None
            try:
                self.directory = Path(tempfile.mkdtemp(prefix=".importing-", dir=root))
                _write_owner(self.directory, self.owner)
                return self.directory
            except FileNotFoundError:
                if self.directory is not None:
                    raise
                # Another failed import removed an empty root before registration.

    def begin_verification(self) -> None:
        # Completed contents are evidence before verification starts. Both our
        # cleanup and later orphan scans must retain them if verification stops.
        self.owner["state"] = "retained"
        assert self.directory is not None
        _write_owner(self.directory, self.owner)
        self.preserve = True

    def cleanup(self) -> None:
        # A completed manifest also protects evidence if owner marking or the
        # subsequent in-memory assignment was interrupted.
        if self.preserve or (
            self.directory is not None and os.path.lexists(self.directory / "demo_manifest.json")
        ):
            return
        if self.directory is not None and self.directory.exists():
            shutil.rmtree(self.directory)
        if self.created_root is not None:
            try:
                self.created_root.rmdir()  # Only remove our root if still empty.
            except OSError as exc:
                if exc.errno not in {errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT}:
                    raise


@contextmanager
def _import_transaction() -> Iterator[_Staging]:
    staging = _Staging()
    previous = {}

    def interrupt(signum: int, frame: FrameType | None) -> None:
        raise DemoImportInterrupted(signum)

    try:
        # Worker-thread callers keep their application's process-wide handlers.
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGTERM, signal.SIGINT):
                previous[signum] = signal.signal(signum, interrupt)
        yield staging
    finally:
        try:
            # Best effort: another signal/crash may leave a hidden orphan. The
            # next import recovers it; no unfinished formal demo is ever created.
            staging.cleanup()
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)


def _board_prefix(brand: str | None, model: str | None, short: str) -> str:
    name = unicodedata.normalize("NFKC", f"{brand or ''} {model or ''}").lower()
    name = " ".join(name.split())
    slug = re.sub(r"[^a-z0-9]+", "-", name.replace("+", "-plus")).strip("-")
    limit = 64 - len(f"skill--{short}-001")
    if limit < 1:
        raise DemoImportRejected("The task short name is too long to add the board prefix")
    if slug and len(slug) <= limit and not any(c.isalnum() and not c.isascii() for c in name):
        return slug
    digest = hashlib.sha256(name.encode()).hexdigest()[:10]
    head = slug[:max(0, limit - len(digest) - 1)].rstrip("-")
    return f"{head}-{digest}" if head else digest[:limit]


def _candidate(root: Path, prefix: str) -> Path:
    if root.is_symlink():
        raise DemoImportRejected(f"The output root must not be a symbolic link: {root}")
    pattern = re.compile(re.escape(prefix) + r"([0-9]{3})\Z")
    try:
        with _locked_root(root):
            numbers = [
                int(match[1]) for p in root.iterdir() if (match := pattern.fullmatch(p.name))
            ]
    except FileNotFoundError:
        numbers = []  # The first import has not created demos yet.
    number = max(numbers, default=0) + 1
    if number > 999:
        raise DemoImportRejected(f"All three-digit sequence numbers for prefix {prefix!r} are in use")
    demo_id = f"{prefix}{number:03d}"
    if not _SLUG.fullmatch(demo_id) or not _SLUG.fullmatch(f"skill-{demo_id}"):
        raise DemoImportRejected(f"demo_id or skill_id is not a valid slug: {demo_id}")
    return root / demo_id


def _rename_noreplace(source: Path, destination: Path) -> None:
    """Linux atomic publication: never substitute a potentially overwriting rename."""
    try:
        renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise OSError(errno.ENOSYS, "renameat2(RENAME_NOREPLACE) is unavailable in libc") from exc
    renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    # AT_FDCWD = -100; RENAME_NOREPLACE = 1.
    if renameat2(-100, os.fsencode(source), -100, os.fsencode(destination), 1) != 0:
        code = ctypes.get_errno()
        detail = os.strerror(code)
        if code in {errno.ENOSYS, errno.EINVAL}:
            detail = f"The system or file system does not support renameat2(RENAME_NOREPLACE): {detail}"
        raise OSError(code, detail, str(destination))


def _creation_modes() -> tuple[int, int]:
    # Reading proc avoids temporarily changing the process-wide umask in UI threads.
    status = Path("/proc/self/status").read_text()
    match = re.search(r"^Umask:\s+([0-7]+)$", status, re.MULTILINE)
    if match is None:
        raise OSError("Cannot read umask from /proc/self/status")
    mask = int(match[1], 8)
    return 0o777 & ~mask, 0o666 & ~mask


def _publish(staging: Path, destination: Path) -> bool:
    owner_path = staging / _OWNER_FILE
    owner = json.loads(owner_path.read_text())
    directory_mode, file_mode = _creation_modes()
    for path in staging.iterdir():
        if path == owner_path:
            continue
        with path.open("rb") as stream:
            os.fchmod(stream.fileno(), file_mode)
            os.fsync(stream.fileno())
    staging.chmod(directory_mode)
    _sync_directory(staging)
    try:
        with _locked_root(destination.parent) as root_fd:
            # Keep the marker throughout payload sync, removing it only at the
            # rename boundary. Ownerless completed staging is retained on recovery.
            owner_path.unlink()
            _rename_noreplace(staging, destination)
            os.fsync(root_fd)
    except BaseException as exc:
        # Restore the marker outside the publication lock. A successful rename
        # has already moved the directory away.
        if staging.exists() and not owner_path.exists():
            _write_owner(staging, owner)
        if isinstance(exc, FileExistsError):
            return False
        raise
    return True


def select_demo_streams(probe: MediaProbe) -> tuple[list[MediaStream], list[MediaStream]]:
    """Select one known video and optional audio, retaining original stream indices."""
    chosen, dropped, indices = {}, [], set()
    for stream in probe["streams"]:
        index = stream.get("index")
        if type(index) is not int or index < 0 or index in indices:
            raise DemoImportRejected("ffprobe reported a missing, invalid, or duplicate stream index")
        indices.add(index)
        kind, codec = stream.get("codec_type"), stream.get("codec_name")
        if (
            kind in {"video", "audio"}
            and kind not in chosen
            and isinstance(codec, str)
            and codec.strip()
            and not stream.get("disposition", {}).get("attached_pic")
        ):
            chosen[kind] = stream
        else:
            dropped.append(stream)
    if "video" not in chosen:
        raise DemoImportRejected("No usable video stream. A video track with a known codec is required")
    return [chosen["video"], *([chosen["audio"]] if "audio" in chosen else [])], dropped


def _stream_record(stream: MediaStream) -> dict[str, object]:
    codec = stream.get("codec_name")
    return {
        "index": stream["index"],
        "codec_type": stream.get("codec_type"),
        "codec_name": codec if isinstance(codec, str) and codec.strip() else None,
        "codec_tag_string": stream.get("codec_tag_string"),
    }


def _warn_dropped_streams(streams: list[MediaStream]) -> None:
    for stream in streams:
        record = _stream_record(stream)
        if stream.get("disposition", {}).get("attached_pic"):
            reason = "Attached pictures are excluded from the demonstration"
        elif record["codec_type"] not in {"video", "audio"}:
            reason = "Only selected video and audio streams are included"
        elif record["codec_name"] is None:
            reason = "ffprobe could not identify the codec (missing codec_name)"
        else:
            reason = "Only the first stream of each type with a known codec is included"
        print(
            f"Warning: skipping stream index={record['index']} "
            f"({record['codec_type']}, codec={record['codec_name']}, "
            f"tag={record['codec_tag_string']}): {reason}",
            file=sys.stderr,
        )


class ImportResult(TypedDict):
    schema: str
    ok: bool
    demo_id: str
    skill_id: str
    demo_dir: str
    carrier: str
    duration_s: float
    remuxed: bool
    board: dict[str, str | None]
    verify: Mapping[str, object]
    stale_staging_dirs: list[str]
    selected_streams: list[dict[str, object]]
    dropped_streams: list[dict[str, object]]
    dry_run: NotRequired[bool]
    manifest: NotRequired[ManifestData]
    pending: NotRequired[list[str]]


def import_demo(
    source: Path,
    *,
    output_root: Path,
    product_model_id: str | None,
    brand: str | None,
    model: str | None,
    operator_id: str,
    demo_short_names: Mapping[str, str | None],
    task_class: str,
    task_hint: str | None = None,
    recorded_at: str | None = None,
    dry_run: bool = False,
) -> ImportResult:
    """Import a copy/remux, return demo_import_result/0.1 (negative verify retained).

    A dry run includes a manifest preview. Remux byte identity and post-remux
    stream metadata remain pending until a real import; it writes no files.
    """
    if not demo_short_names:
        raise DemoImportRejected("Provide demo_short_names to name the demonstration")
    require_identity(product_model_id, model, operator_id)
    with _import_transaction() as staging:
        return _import_demo(
            source,
            output_root=output_root,
            product_model_id=product_model_id,
            brand=brand,
            model=model,
            task_class=task_class,
            task_hint=task_hint,
            operator_id=operator_id,
            recorded_at=recorded_at,
            dry_run=dry_run,
            staging=staging,
            demo_short_names=demo_short_names,
        )


def _import_demo(
    source: Path,
    *,
    output_root: Path,
    product_model_id: str | None,
    brand: str | None,
    model: str | None,
    task_class: str,
    task_hint: str | None,
    operator_id: str,
    recorded_at: str | None,
    dry_run: bool,
    staging: _Staging,
    demo_short_names: Mapping[str, str | None],
) -> ImportResult:
    source = Path(source).resolve()
    output_root = Path(os.path.abspath(output_root))
    stale_staging_dirs = [] if dry_run else _clean_orphans(output_root, source=source)
    ffmpeg = media_command("ffmpeg")
    probe = probe_video(source)
    selected, dropped = select_demo_streams(probe)
    if len(selected) != 2:
        raise DemoImportRejected("The video is missing an audio track")
    selected_streams = [_stream_record(stream) for stream in selected]
    dropped_streams = [_stream_record(stream) for stream in dropped]
    _warn_dropped_streams(dropped)
    short = demo_short_names.get(task_class)
    if not short or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", short):
        raise DemoImportRejected(f"Task class {task_class!r} needs a valid demonstration short name")
    board = product_model_id.lower() if product_model_id else _board_prefix(brand, model, short)
    prefix = f"{board}-{short}-"
    directory = _candidate(output_root, prefix)
    recorded_at = (
        recorded_at
        if recorded_at is not None
        else (probe["format"].get("tags", {}).get("creation_time"))
    )
    if not recorded_at:
        raise DemoImportRejected("No creation_time in the video. Supply --recorded-at in ISO 8601 with a time zone")
    date = _utc_date(recorded_at)
    remuxed = not is_mp4(probe) or bool(dropped)
    source_size, source_sha = source.stat().st_size, sha256_stream(source)
    preview_name = (
        f"{directory.name}__{date}__<size_bytes>__<sha256_prefix>.mp4"
        if remuxed
        else canonical_carrier_name(directory.name, recorded_at, source_size, source_sha)
    )
    fields = ManifestFields(
        recorded_at=recorded_at,
        brand=brand,
        model=model,
        product_model_id=product_model_id,
        task_class=task_class,
        task_hint=task_hint,
        operator_id=operator_id,
    )
    # Only the selected source tracks describe the preview. Final metadata is
    # probed again from the actual copied/remuxed carrier.
    preview_probe: MediaProbe = {**probe, "streams": selected}
    preview = build_demo_manifest(
        directory=directory,
        carrier=preview_name,
        probe=preview_probe,
        **fields,
        size=None if remuxed else source_size,
        sha=None if remuxed else source_sha,
    )

    duration_s = float(preview["bag"]["duration_s"])

    def result(
        directory: Path,
        carrier: str,
        ok: bool,
        verification: Mapping[str, object],
        *,
        physical_dir: Path | None = None,
    ) -> ImportResult:
        physical_dir = physical_dir or directory
        return {
            "schema": "demo_import_result/0.1",
            "ok": ok,
            "demo_id": directory.name,
            "skill_id": f"skill-{directory.name}",
            "demo_dir": str(physical_dir),
            "carrier": str(physical_dir / carrier),
            "duration_s": duration_s,
            "remuxed": remuxed,
            "board": {"product_model_id": product_model_id},
            "verify": verification,
            "stale_staging_dirs": stale_staging_dirs,
            "selected_streams": selected_streams,
            "dropped_streams": dropped_streams,
        }

    if dry_run:
        unchecked = {
            key: {"ok": None, "detail": "Dry run. No files written or verified.", "what_missing": "Run the import"}
            for key in _CHECKS
        }
        return {
            **result(directory, preview_name, True, unchecked),
            "dry_run": True,
            "manifest": preview,
            "pending": ["remux", "carrier_identity", "media_metadata", "verify"]
            if remuxed
            else ["verify"],
        }
    try:
        version = subprocess.run(
            [ffmpeg, "-version"], capture_output=True, text=True, check=True, timeout=30
        ).stdout.splitlines()[0]
    except (OSError, subprocess.CalledProcessError, IndexError) as exc:
        raise MediaUnavailableError(f"Could not run ffmpeg: {exc}") from exc
    output_root.parent.mkdir(parents=True, exist_ok=True)
    physical = staging.create(output_root)
    # subprocess.run kills and waits for its child on timeout or any exception,
    # including DemoImportInterrupted, before the transaction removes the files.
    temporary = physical / ".incoming.mp4"
    if remuxed:
        completed = subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-n",
                "-i",
                str(source),
                *(arg for stream in selected for arg in ("-map", f"0:{stream['index']}")),
                "-map_metadata",
                "0",
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(temporary),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=float(probe["format"]["duration"]) * 4 + 120,
        )
        if completed.returncode:
            raise DemoImportRejected(
                "MP4 remux (-c copy) failed without transcoding: " + completed.stderr.strip()
            )
    else:
        shutil.copyfile(source, temporary)
    output_probe = probe_video(temporary)
    if not is_mp4(output_probe):
        raise MediaRejectedError("The output file is not an MP4 container")
    output_selected, output_dropped = select_demo_streams(output_probe)
    if output_dropped or [s["codec_name"] for s in output_selected] != [
        s["codec_name"] for s in selected
    ]:
        raise MediaRejectedError("The output streams do not match the selected tracks")
    duration_s = float(output_probe["format"]["duration"])
    if source.stat().st_size != source_size or sha256_stream(source) != source_sha:
        raise DemoImportRejected("The source video changed during import. Retry once it stops changing")
    size, sha = temporary.stat().st_size, sha256_stream(temporary)
    record = {
        "schema": "demo_import_record/0.1",
        "source": {
            "name": source.name,
            "size_bytes": source_size,
            "sha256": f"sha256:{source_sha}",
            "major_brand": major_brand(probe),
        },
        "remuxed": remuxed,
        "ffmpeg_version": version,
        "imported_at": datetime.now(UTC).isoformat(),
        "selected_streams": selected_streams,
        "dropped_streams": dropped_streams,
    }
    for _ in range(_PUBLISH_ATTEMPTS):
        name = canonical_carrier_name(directory.name, recorded_at, size, sha)
        temporary.rename(physical / name)
        temporary = physical / name
        manifest = build_demo_manifest(
            directory=directory,
            carrier=name,
            probe=output_probe,
            size=size,
            sha=sha,
            **fields,
        )
        write_json(physical / "demo_manifest.json", manifest)
        write_json(physical / "import_record.json", {**record, "demo_id": directory.name})
        staging.begin_verification()
        verification = verify_demo_dir(directory, ws_root=output_root.parent, physical_dir=physical)
        if not verification["ok"]:
            return result(directory, name, False, verification["checks"], physical_dir=physical)
        if _publish(physical, directory):
            return result(directory, name, True, verification["checks"])
        directory = _candidate(output_root, prefix)
    raise DemoImportRejected(f"Publishing hit {_PUBLISH_ATTEMPTS} consecutive demo ID collisions. Retry the import")


def import_video_as_demo(
    source: str | Path,
    *,
    product_model_id: str | None = None,
    operator_id: str,
    output_root: str | Path,
    recorded_at: str | None = None,
    brand: str | None = None,
    model: str | None = None,
) -> DemoResult:
    try:
        result = import_demo(
            Path(source),
            output_root=Path(output_root).expanduser(),
            product_model_id=(product_model_id or "").strip() or None,
            brand=brand,
            model=model,
            operator_id=operator_id,
            demo_short_names={DEFAULT_TASK_CLASS: "teardown"},
            task_class=DEFAULT_TASK_CLASS,
            recorded_at=recorded_at,
        )
    except DemoError:
        raise
    except (ValueError, OSError, MediaUnavailableError, subprocess.SubprocessError) as exc:
        raise DemoError("video_unreadable", str(exc)) from exc
    if not result["ok"]:
        raise DemoError("video_unreadable", str(result["verify"]))
    return demo_result(Path(result["demo_dir"]), result["duration_s"])
