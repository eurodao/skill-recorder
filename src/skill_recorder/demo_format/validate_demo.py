"""Check that the canonical MP4 filename, manifest, and file contents agree."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import NotRequired, TypedDict, TypeGuard

from .demo_manifest import SHA256_HEX, ManifestData, validate_manifest_dict
from .demo_media import is_mp4, probe_video

CANONICAL_RE = re.compile(
    r"\A(?P<demo_id>[^/\\\x00-\x1f]+)__(?P<date>[0-9]{8})__"
    r"(?P<size_bytes>[1-9][0-9]*)__(?P<sha256_prefix>[0-9a-f]{16})\.mp4\Z"
)
_RECORDED_AT_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])\Z"
)
_CHECKS = (
    "manifest_readable",
    "bag_path_inside_dir",
    "name_matches_rule",
    "name_demo_id_matches",
    "name_size_matches_manifest",
    "name_sha_prefix_matches_manifest",
    "file_exists",
    "file_size_matches",
    "file_sha_matches",
)


def _utc_date(recorded_at: str) -> str:
    if not isinstance(recorded_at, str) or not _RECORDED_AT_RE.fullmatch(recorded_at):
        raise ValueError("recorded_at must be a date-time with a time zone, for example 2026-07-14T08:15:20Z")
    try:
        stamp = datetime.fromisoformat(recorded_at.upper()).astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"Invalid date or time zone in recorded_at: {recorded_at}") from exc
    return f"{stamp.year:04d}{stamp.month:02d}{stamp.day:02d}"


def canonical_carrier_name(
    demo_id: str,
    recorded_at: str,
    size_bytes: int | None,
    sha256_hex: str,
) -> str:
    """Build the canonical filename from the UTC date, byte size, and SHA-256 digest."""
    if not isinstance(demo_id, str) or not re.fullmatch(r"[^/\\\x00-\x1f]+", demo_id):
        raise ValueError("demo_id must be a non-empty string without path separators or control characters")
    if type(size_bytes) is not int or size_bytes < 1:
        raise ValueError("size_bytes must be a positive integer")
    if not isinstance(sha256_hex, str) or not re.fullmatch(SHA256_HEX, sha256_hex):
        raise ValueError("sha256_hex must be 64 lowercase hexadecimal digits without the sha256: prefix")
    return f"{demo_id}__{_utc_date(recorded_at)}__{size_bytes}__{sha256_hex[:16]}.mp4"


def parse_carrier_name(name: str) -> dict[str, object] | None:
    """Parse the basename into demo_id, date (YYYYMMDD), size_bytes (int), and sha256_prefix."""
    if not isinstance(name, str) or (match := CANONICAL_RE.fullmatch(name)) is None:
        return None
    fields = match.groupdict()
    try:
        datetime.strptime(fields["date"], "%Y%m%d")
        size = int(fields["size_bytes"])
    except ValueError:
        return None
    return {**fields, "size_bytes": size}


def sha256_stream(path: Path) -> str:
    """Hash the file in 1 MiB chunks and return the lowercase hexadecimal digest."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_manifest(directory: Path) -> ManifestData:
    if directory.is_symlink():
        raise ValueError(f"Demonstration directory must not be a symbolic link: {directory}")
    target = directory / "demo_manifest.json"
    if target.is_symlink():
        raise ValueError(f"Manifest must not be a symbolic link: {target}")
    data: object = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{target} must contain a JSON object")
    errors: list[str] = []
    if not valid_manifest(data, errors):
        raise ValueError("Manifest failed demo-manifest schema 0.1 validation: " + "; ".join(errors))
    return data


def valid_manifest(data: Mapping[str, object], errors: list[str]) -> TypeGuard[ManifestData]:
    errors.extend(validate_manifest_dict(data))
    return not errors


def _carrier_path(directory: Path, value: str, *, ws_root: Path | None = None) -> Path:
    """Check that the workspace-relative bag.path points into the given demonstration directory."""
    relative = PurePosixPath(value)
    if (
        not value
        or relative.is_absolute()
        or "\\" in value
        or ":" in value
        or any(p in {"", ".", ".."} for p in value.split("/"))
    ):
        raise ValueError(f"bag.path must be relative to the workspace and contain no parent traversal: {value!r}")
    prefix = relative.parts[:-1]
    if not prefix:
        raise ValueError("bag.path must include the directory, for example demos/<demo_id>/<filename>")
    carrier = directory / relative.name
    if ws_root is not None:
        from_workspace = (Path(ws_root) / relative).resolve()
        from_directory = carrier.resolve()
        if from_workspace != from_directory:
            raise ValueError(
                f"bag.path points to {from_workspace}, but the demonstration media is at {from_directory}"
            )
    if directory.parts[-len(prefix) :] != prefix:
        raise ValueError(f"bag.path has a directory prefix that does not match {directory}: {value}")
    if carrier.is_symlink() or carrier.resolve().parent != directory.resolve():
        raise ValueError(f"bag.path must point to a file inside the demonstration directory without a symlink: {value}")
    return carrier


class Verification(TypedDict):
    demo_id: str
    ok: bool | None
    expected_name: str | None
    checks: dict[str, dict[str, object]]
    status: NotRequired[str]


def _check(ok: bool, detail: str, what_missing: str = "") -> dict[str, object]:
    return {"ok": ok, "detail": detail, "what_missing": "" if ok else what_missing}


def verify_demo_dir(
    path: Path, *, ws_root: Path | None = None,
    physical_dir: Path | None = None,
) -> Verification:
    """Verify without writing files.

    The manifest must match the final path even when physical_dir holds the files during staging.
    For MP4 files, verify the SHA-256 digest. Other formats return a result with ok set to None.
    """
    result, _ = _verify_carrier(
        path, ws_root=ws_root, physical_dir=physical_dir
    )
    return result


def _verify_carrier(
    path: Path, *, ws_root: Path | None = None,
    physical_dir: Path | None = None,
) -> tuple[Verification, ManifestData | None]:
    directory = Path(path).absolute()
    physical = Path(physical_dir).absolute() if physical_dir is not None else directory
    checks = {key: _check(False, "Not yet verified", "Fix the manifest first") for key in _CHECKS}
    result: Verification = {
        "demo_id": directory.name,
        "ok": False,
        "expected_name": None,
        "checks": checks,
    }

    try:
        if directory.is_symlink():
            raise ValueError(f"Demonstration directory must not be a symbolic link: {directory}")
        data = _read_manifest(physical)
    except (OSError, ValueError, UnicodeError) as exc:
        checks["manifest_readable"] = _check(False, str(exc), "Fix or add demo_manifest.json")
        return result, None
    result["demo_id"] = data["demo_id"]
    checks["manifest_readable"] = _check(True, "Manifest is readable and conforms to schema 0.1")
    bag = data["bag"]
    if bag["storage_id"] != "mp4":
        for key in _CHECKS:
            checks[key] = {
                "ok": None,
                "detail": "Not applicable. Only single files with storage_id set to mp4 are verified.",
                "what_missing": "",
            }
        result.update({"ok": None, "status": "not_applicable"})
        return result, data

    import_hint = "Reimport the original video with skill demo import"
    size, sha = bag.get("size_bytes"), bag.get("sha256")
    try:
        expected = canonical_carrier_name(
            data["demo_id"], data["recorded_at"], size, (sha or "")[7:]
        )
        result["expected_name"] = expected
        date_error = ""
    except ValueError as exc:
        expected, date_error = None, str(exc)
    name = PurePosixPath(bag["path"]).name
    parsed = parse_carrier_name(name)
    missing_file = f"Place `{expected or name or 'the canonical MP4 file'}` in `{directory}`"
    checks["name_matches_rule"] = _check(
        parsed is not None and expected == name,
        f"bag.path filename: {name}, expected: {expected or date_error}",
        import_hint
        if size is None or sha is None
        else "Use the UTC date from recorded_at and the media identity from the manifest in the filename",
    )
    checks["name_demo_id_matches"] = _check(
        parsed is not None and parsed["demo_id"] == data["demo_id"],
        f"Filename demo_id: {parsed['demo_id'] if parsed else 'unparseable'}, manifest demo_id: {data['demo_id']}",
        import_hint if parsed is None else "Use the manifest demo_id in the filename",
    )
    for key, field, declared in (
        ("name_size_matches_manifest", "size_bytes", size),
        ("name_sha_prefix_matches_manifest", "sha256_prefix", sha[7:23] if sha else None),
    ):
        actual = parsed[field] if parsed else None
        checks[key] = _check(
            declared is not None and parsed is not None and actual == declared,
            f"Filename {field}: {actual}, manifest {field}: {declared}",
            import_hint
            if declared is None or parsed is None
            else "Rename the file to match the media identity in the manifest",
        )
    try:
        carrier = _carrier_path(directory, bag["path"], ws_root=ws_root)
        if physical_dir is not None:
            # Preserve every logical-path check above and separately enforce
            # containment of the bytes read from the staging directory.
            carrier = physical / carrier.name
            if carrier.is_symlink() or carrier.resolve().parent != physical.resolve():
                raise ValueError(f"Staged media must be inside the demonstration directory: {carrier}")
    except (OSError, ValueError) as exc:
        checks["bag_path_inside_dir"] = _check(
            False,
            str(exc),
            "Set bag.path to the full workspace-relative media path, for example demos/<demo_id>/<filename>",
        )
        for key in ("file_exists", "file_size_matches", "file_sha_matches"):
            checks[key] = _check(False, "Skipped reading the media because bag.path is unsafe", "Fix bag.path first")
        return result, data
    checks["bag_path_inside_dir"] = _check(True, "bag.path points to media inside the demonstration directory")
    exists = carrier.is_file()
    checks["file_exists"] = _check(
        exists, f"{'Found file' if exists else 'Missing file'}: {carrier}", missing_file
    )
    for key, declared in (("file_size_matches", size), ("file_sha_matches", sha)):
        checks[key] = _check(
            False,
            "Media file or manifest identity is unavailable for verification",
            import_hint if declared is None else missing_file,
        )
    if exists:
        try:
            actual_size = carrier.stat().st_size
            checks["file_size_matches"] = _check(
                size is not None and actual_size == size,
                f"Actual size: {actual_size}, manifest size_bytes: {size}",
                import_hint if size is None else missing_file + " (size must match the manifest)",
            )
            actual_sha = "sha256:" + sha256_stream(carrier)
            checks["file_sha_matches"] = _check(
                sha is not None and actual_sha == sha,
                f"Actual sha256: {actual_sha}, manifest sha256: {sha}",
                import_hint if sha is None else missing_file + " (full digest must match the manifest)",
            )
        except OSError as exc:
            checks["file_sha_matches"] = _check(
                False, f"Cannot read media: {exc}", "Restore the file or fix its read permissions"
            )
    result["ok"] = all(check["ok"] for check in checks.values())
    return result, data


def validate_demo(
    demo_folder: str | Path,
    *,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[str]:
    result = read_validated_demo(demo_folder, run=run)
    return result if isinstance(result, list) else []


def read_validated_demo(
    demo_folder: str | Path,
    *,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> ManifestData | list[str]:
    """Return the manifest used to verify the media, or a list of issues."""
    from .demo_media import MediaUnavailableError
    from .learning_modes import required_roles_for
    from .result import require_identity

    directory = Path(demo_folder).absolute()
    result, manifest = _verify_carrier(directory)
    if result["ok"] is None:
        return ["bag.storage_id must be mp4"]
    if not result["ok"]:
        return [
            f"{key}: {check['detail']}"
            for key, check in result["checks"].items()
            if not check["ok"] and (manifest is not None or key == "manifest_readable")
        ]
    issues = []
    assert manifest is not None
    try:
        if directory.name != manifest["demo_id"]:
            issues.append("demo_id does not match the directory name")
        require_identity(
            manifest.get("product_model_id"), manifest.get("board_model"), manifest["operator_id"]
        )
        roles = {stream["role"] for stream in manifest["streams"]}
        for role in sorted(required_roles_for(manifest["learning_mode"]) - roles):
            issues.append(f"Manifest is missing the {role} role")
        assert result["expected_name"] is not None
        probe = probe_video(directory / result["expected_name"], run=run)
        if not is_mp4(probe):
            issues.append("The media file is not MP4")
        kinds = {
            s["codec_type"]
            for s in probe["streams"]
            if not s.get("disposition", {}).get("attached_pic")
        }
        for kind in sorted({"video", "audio"} - kinds):
            issues.append(f"The MP4 is missing a {kind} stream")
    except (
        OSError, ValueError, MediaUnavailableError, KeyError, subprocess.SubprocessError,
    ) as exc:
        issues.append(str(exc))
    return issues if issues else manifest
