"""PCM samples are signed 16-bit little-endian."""

from __future__ import annotations

import subprocess
import threading
import time
from dataclasses import dataclass

DEFAULT_SAMPLE_RATE = 16000
DEFAULT_CHANNELS = 1
DEFAULT_CHUNK_SAMPLES = 1600
#: Select an explicit ALSA capture device.
DEFAULT_ALSA_DEVICE = "plughw:CARD=PCH,DEV=0"


class AudioCaptureError(RuntimeError):
    """The capture device did not open or closed before any PCM arrived."""


@dataclass(frozen=True)
class PcmChunk:
    """One S16LE block and the wall-clock time it was captured."""

    data: bytes
    captured_at: float


def pcm_is_all_zero(data: bytes | bytearray) -> bool:
    """True when ``data`` is empty or every byte is 0."""
    return not data or not data.strip(b"\x00")


def render_fake_pcm(index: int, chunk_samples: int, channels: int) -> bytes:
    """Deterministic S16LE. The same ``index`` always yields the same bytes."""
    if chunk_samples <= 0 or channels <= 0:
        raise ValueError("chunk_samples and channels must be > 0")
    sample_count = chunk_samples * channels
    out = bytearray(sample_count * 2)
    for i in range(sample_count):
        low = (index * 17 + i * 3 + 1) & 0xFF
        if low == 0:
            low = 1
        out[i * 2] = low
        out[i * 2 + 1] = index & 0x7F
    return bytes(out)


class FakeAudioSource:
    """In-process PCM source for tests. Does not touch a microphone."""

    def __init__(
        self,
        *,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        channels: int = DEFAULT_CHANNELS,
        chunk_samples: int = DEFAULT_CHUNK_SAMPLES,
        pace: bool = False,
    ) -> None:
        if sample_rate <= 0 or channels <= 0 or chunk_samples <= 0:
            raise ValueError("sample_rate, channels, and chunk_samples must be > 0")
        self.sample_rate = int(sample_rate)
        self.channels = int(channels)
        self.chunk_samples = int(chunk_samples)
        self._pace = pace
        self._index = 0
        self._stopped = False

    def start(self) -> None:
        self._stopped = False

    def read_chunk(self) -> PcmChunk | None:
        if self._stopped:
            return None
        data = render_fake_pcm(self._index, self.chunk_samples, self.channels)
        self._index += 1
        captured_at = time.time()
        if self._pace and not self._stopped:
            time.sleep(self.chunk_samples / float(self.sample_rate))
        return PcmChunk(data=data, captured_at=captured_at)

    def close(self) -> None:
        self._stopped = True

class AlsaAudioSource:
    """Read S16LE from ``arecord``. One chunk is ``chunk_samples`` frames."""

    def __init__(
        self,
        *,
        device: str = DEFAULT_ALSA_DEVICE,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        channels: int = DEFAULT_CHANNELS,
        chunk_samples: int = DEFAULT_CHUNK_SAMPLES,
    ) -> None:
        if not device or device == "default":
            raise ValueError(
                f"ALSA device must be an explicit capture device, not 'default' (got {device!r})"
            )
        if sample_rate <= 0 or channels <= 0 or chunk_samples <= 0:
            raise ValueError("sample_rate, channels, and chunk_samples must be > 0")
        self.device = device
        self.sample_rate = int(sample_rate)
        self.channels = int(channels)
        self.chunk_samples = int(chunk_samples)
        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr_parts: list[bytes] = []
        self._stderr_thread: threading.Thread | None = None
        self._closing = False
        self.bytes_read = 0

    @property
    def chunk_bytes(self) -> int:
        return self.chunk_samples * self.channels * 2

    def start(self) -> None:
        command = [
            "arecord",
            "-t",
            "raw",
            "-f",
            "S16_LE",
            "-r",
            str(self.sample_rate),
            "-c",
            str(self.channels),
            "-D",
            self.device,
        ]
        try:
            self._proc = subprocess.Popen(  # argv is a fixed arecord invocation
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise AudioCaptureError(
                f"ALSA capture device {self.device!r}: arecord was not found"
            ) from exc
        assert self._proc.stderr is not None

        def _drain() -> None:
            assert self._proc is not None and self._proc.stderr is not None
            self._stderr_parts.append(self._proc.stderr.read())

        self._stderr_thread = threading.Thread(target=_drain, daemon=True)
        self._stderr_thread.start()

    def read_chunk(self) -> PcmChunk | None:
        if self._proc is None or self._proc.stdout is None:
            raise AudioCaptureError(f"ALSA capture device {self.device!r}: source was not started")
        need = self.chunk_bytes
        buf = bytearray()
        while len(buf) < need:
            piece = self._proc.stdout.read(need - len(buf))
            if not piece:
                break
            buf += piece
        if not buf or len(buf) < need:
            if self._closing:
                return None
            if self.bytes_read == 0 and not buf:
                self._raise_open_failure()
            self._raise_ended()
        self.bytes_read += len(buf)
        return PcmChunk(
            data=bytes(buf), captured_at=time.time() - self.chunk_samples / self.sample_rate
        )

    def close(self) -> None:
        self._closing = True
        proc = self._proc
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=2)

    def _raise_ended(self) -> None:
        code = self._wait_code()
        err = self._stderr_text()
        raise AudioCaptureError(
            f"ALSA capture device {self.device!r} ended before the publisher stopped "
            f"(arecord exit {code}): {err or 'EOF'}"
        )

    def _raise_open_failure(self) -> None:
        code = self._wait_code()
        err = self._stderr_text()
        raise AudioCaptureError(
            f"ALSA capture device {self.device!r} failed to open "
            f"(arecord exit {code}): {err or 'immediate EOF'}"
        )

    def _wait_code(self) -> int | None:
        proc = self._proc
        if proc is None:
            return None
        if proc.poll() is not None:
            return proc.returncode
        try:
            return proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            return proc.poll()

    def _stderr_text(self) -> str:
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=2)
        return b"".join(self._stderr_parts).decode("utf-8", errors="replace").strip()


def open_audio_source(
    kind: str,
    *,
    device: str = DEFAULT_ALSA_DEVICE,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    channels: int = DEFAULT_CHANNELS,
    chunk_samples: int = DEFAULT_CHUNK_SAMPLES,
    pace: bool = False,
) -> FakeAudioSource | AlsaAudioSource:
    """``fake`` never opens a device. ``alsa`` starts arecord on ``device``."""
    if kind == "fake":
        return FakeAudioSource(
            sample_rate=sample_rate,
            channels=channels,
            chunk_samples=chunk_samples,
            pace=pace,
        )
    if kind == "alsa":
        return AlsaAudioSource(
            device=device,
            sample_rate=sample_rate,
            channels=channels,
            chunk_samples=chunk_samples,
        )
    raise ValueError(f"unknown audio source {kind!r}; expected 'alsa' or 'fake'")
