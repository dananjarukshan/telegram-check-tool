"""Bounded-memory FFprobe metadata and FFmpeg frame fingerprinting."""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any, Callable

import imagehash
from PIL import Image

from app.database import VideoFrameRecord
from app.hashing import calculate_sha256


@dataclass(frozen=True, slots=True)
class VideoProbe:
    duration: float
    width: int
    height: int
    codec_name: str | None
    container_name: str | None
    metadata_json: str


@dataclass(frozen=True, slots=True)
class VideoAnalysis:
    sha256: str
    file_size: int
    probe: VideoProbe
    frames: tuple[VideoFrameRecord, ...]
    decode_seconds: float


class VideoProcessingError(RuntimeError):
    pass


def _positive_number(value: Any, field: str) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise VideoProcessingError(f"ffprobe did not return a valid {field}") from exc
    if parsed <= 0:
        raise VideoProcessingError(f"ffprobe did not return a positive {field}")
    return parsed


def probe_video(
    file_path: str | Path,
    *,
    ffprobe_command: str = "ffprobe",
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> VideoProbe:
    """Read one video's first visual stream and stable container metadata."""
    command = [
        ffprobe_command, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(Path(file_path)),
    ]
    try:
        completed = run(
            command, capture_output=True, text=True, check=False, timeout=60
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise VideoProcessingError("ffprobe could not inspect the video") from exc
    if completed.returncode != 0:
        raise VideoProcessingError("ffprobe could not inspect the video")
    try:
        payload = json.loads(completed.stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise VideoProcessingError("ffprobe returned invalid JSON") from exc
    streams = payload.get("streams")
    if not isinstance(streams, list):
        streams = []
    video_stream = next(
        (stream for stream in streams if stream.get("codec_type") == "video"), None
    )
    if not isinstance(video_stream, dict):
        raise VideoProcessingError("no video stream was found")
    format_data = payload.get("format")
    if not isinstance(format_data, dict):
        format_data = {}
    duration_value = format_data.get("duration", video_stream.get("duration"))
    duration = _positive_number(duration_value, "duration")
    width = int(_positive_number(video_stream.get("width"), "width"))
    height = int(_positive_number(video_stream.get("height"), "height"))
    selected_metadata = {
        "format": {
            key: format_data.get(key)
            for key in ("format_name", "format_long_name", "duration", "bit_rate")
            if format_data.get(key) is not None
        },
        "video_stream": {
            key: video_stream.get(key)
            for key in (
                "codec_name", "codec_long_name", "profile", "pix_fmt", "width",
                "height", "r_frame_rate", "avg_frame_rate", "duration",
            )
            if video_stream.get(key) is not None
        },
    }
    return VideoProbe(
        duration=duration,
        width=width,
        height=height,
        codec_name=video_stream.get("codec_name"),
        container_name=format_data.get("format_name"),
        metadata_json=json.dumps(selected_metadata, sort_keys=True, separators=(",", ":")),
    )


def _read_frame(stream, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def sample_video_frames(
    file_path: str | Path,
    probe: VideoProbe,
    interval_sec: float,
    *,
    ffmpeg_command: str = "ffmpeg",
    popen_factory: Callable[..., subprocess.Popen] = subprocess.Popen,
    stop_event: Event | None = None,
) -> tuple[VideoFrameRecord, ...]:
    """Stream RGB frames from FFmpeg, retaining only compact hashes in memory."""
    if interval_sec <= 0:
        raise ValueError("interval_sec must be greater than zero")
    fps = 1.0 / interval_sec
    command = [
        ffmpeg_command, "-nostdin", "-v", "error", "-i", str(Path(file_path)),
        "-map", "0:v:0", "-an", "-sn", "-dn",
        "-vf", f"fps=fps={fps:.12g}:start_time=0",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
    ]
    try:
        process = popen_factory(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0
        )
    except OSError as exc:
        raise VideoProcessingError("ffmpeg could not start") from exc
    if process.stdout is None:
        process.kill()
        raise VideoProcessingError("ffmpeg frame pipe was unavailable")

    frame_size = probe.width * probe.height * 3
    frames: list[VideoFrameRecord] = []
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                process.terminate()
                raise InterruptedError("video frame extraction interrupted")
            raw_frame = _read_frame(process.stdout, frame_size)
            if not raw_frame:
                break
            if len(raw_frame) != frame_size:
                raise VideoProcessingError("ffmpeg returned a partial video frame")
            with Image.frombytes("RGB", (probe.width, probe.height), raw_frame) as frame:
                phash = str(imagehash.phash(frame))
                dhash = str(imagehash.dhash(frame))
            frame_index = len(frames)
            frames.append(
                VideoFrameRecord(
                    frame_index=frame_index,
                    timestamp=round(frame_index * interval_sec, 6),
                    phash=phash,
                    dhash=dhash,
                )
            )
        stderr = b"" if process.stderr is None else process.stderr.read()
        return_code = process.wait(timeout=30)
        if return_code != 0:
            del stderr
            raise VideoProcessingError("ffmpeg could not decode the video")
    except Exception:
        if process.poll() is None:
            process.kill()
        process.wait()
        raise
    finally:
        process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()
    if not frames:
        raise VideoProcessingError("ffmpeg produced no sampled frames")
    return tuple(frames)


def analyze_video(
    file_path: str | Path,
    interval_sec: float,
    *,
    stop_event: Event | None = None,
) -> VideoAnalysis:
    path = Path(file_path)
    sha256 = calculate_sha256(path)
    probe = probe_video(path)
    decode_started = time.perf_counter()
    frames = sample_video_frames(
        path, probe, interval_sec, stop_event=stop_event
    )
    return VideoAnalysis(
        sha256=sha256,
        file_size=path.stat().st_size,
        probe=probe,
        frames=frames,
        decode_seconds=time.perf_counter() - decode_started,
    )
