"""Bounded-memory FFprobe metadata and FFmpeg frame fingerprinting."""

from __future__ import annotations

import json
import subprocess
import time
from fractions import Fraction
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any, Callable

import imageio_ffmpeg
from PIL import Image

from app.database import VideoFrameRecord
from app.hashing import calculate_sha256
from app.hashing import basic_perceptual_hashes
from app.fingerprint_spec import (
    FINGERPRINT_SCHEMA_VERSION,
    NORMALIZATION_VERSION,
    serialized_algorithm_metadata,
)


@dataclass(frozen=True, slots=True)
class VideoProbe:
    duration: float
    width: int
    height: int
    codec_name: str | None
    container_name: str | None
    metadata_json: str
    fps: float | None = None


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
    interval = Fraction(str(interval_sec))
    frame_rate = Fraction(interval.denominator, interval.numerator)
    fps_expression = f"{frame_rate.numerator}/{frame_rate.denominator}"
    command = [
        ffmpeg_command, "-nostdin", "-v", "error", "-i", str(Path(file_path)),
        "-map", "0:v:0", "-an", "-sn", "-dn",
        "-vf",
        f"fps=fps={fps_expression}:start_time=0:round=near:eof_action=pass",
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
                hashes = basic_perceptual_hashes(frame)
            frame_index = len(frames)
            timestamp = float(interval * frame_index)
            if timestamp >= probe.duration - 1e-9:
                break
            frames.append(
                VideoFrameRecord(
                    frame_index=frame_index,
                    timestamp=(
                        0.0 if round(timestamp, 9) == 0 else round(timestamp, 9)
                    ),
                    phash=hashes["phash"],
                    dhash=hashes["dhash"],
                    whash=hashes["whash"],
                    fingerprint_spec_version=FINGERPRINT_SCHEMA_VERSION,
                    fingerprint_schema_version=FINGERPRINT_SCHEMA_VERSION,
                    normalization_version=NORMALIZATION_VERSION,
                    algorithm_metadata_json=serialized_algorithm_metadata(),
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
    embedder: Any | None = None,
) -> VideoAnalysis:
    """Analyze video with the generator's exact FFmpeg sampling contract."""
    if interval_sec <= 0:
        raise ValueError("interval_sec must be greater than zero")
    path = Path(file_path)
    sha256 = calculate_sha256(path)
    source_reader = imageio_ffmpeg.read_frames(str(path), pix_fmt="rgb24")
    try:
        source_meta = next(source_reader)
    finally:
        source_reader.close()
    duration = float(source_meta.get("duration") or 0.0)
    fps = float(source_meta.get("fps") or 0.0)
    source_size = source_meta.get("size") or source_meta.get("source_size")
    if duration <= 0 or fps <= 0 or not source_size or len(source_size) != 2:
        raise VideoProcessingError("FFmpeg did not report complete video metadata")

    interval = Fraction(str(interval_sec))
    frame_rate = Fraction(interval.denominator, interval.numerator)
    fps_filter = (
        f"fps=fps={frame_rate.numerator}/{frame_rate.denominator}:"
        "start_time=0:round=near:eof_action=pass"
    )
    decode_started = time.perf_counter()
    reader = imageio_ffmpeg.read_frames(
        str(path), pix_fmt="rgb24", output_params=["-vf", fps_filter]
    )
    frames_list: list[VideoFrameRecord] = []
    try:
        sampled_meta = next(reader)
        sampled_size = sampled_meta.get("size") or sampled_meta.get("source_size")
        if not sampled_size or len(sampled_size) != 2:
            raise VideoProcessingError("FFmpeg did not report sampled-frame dimensions")
        width, height = int(sampled_size[0]), int(sampled_size[1])
        expected_bytes = width * height * 3
        for frame_index, raw_frame in enumerate(reader):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("video frame extraction interrupted")
            timestamp = float(interval * frame_index)
            if timestamp >= duration - 1e-9:
                break
            if len(raw_frame) != expected_bytes:
                raise VideoProcessingError(
                    f"decoded frame has {len(raw_frame)} bytes; expected {expected_bytes}"
                )
            frame = Image.frombytes("RGB", (width, height), raw_frame)
            hashes = basic_perceptual_hashes(frame)
            embedding_json = (
                json.dumps(embedder.embed(frame), separators=(",", ":"))
                if embedder is not None else None
            )
            frames_list.append(
                VideoFrameRecord(
                    frame_index=frame_index,
                    timestamp=(0.0 if round(timestamp, 9) == 0 else round(timestamp, 9)),
                    phash=hashes["phash"],
                    dhash=hashes["dhash"],
                    whash=hashes["whash"],
                    visual_embedding_json=embedding_json,
                    fingerprint_spec_version=FINGERPRINT_SCHEMA_VERSION,
                    fingerprint_schema_version=FINGERPRINT_SCHEMA_VERSION,
                    normalization_version=NORMALIZATION_VERSION,
                    algorithm_metadata_json=serialized_algorithm_metadata(),
                )
            )
    finally:
        reader.close()
    if not frames_list:
        raise VideoProcessingError("FFmpeg produced no sampled frames")
    probe = VideoProbe(
        duration=(0.0 if round(duration, 6) == 0 else round(duration, 6)),
        width=width,
        height=height,
        codec_name=str(source_meta.get("codec") or "") or None,
        container_name=None,
        metadata_json=json.dumps(source_meta, sort_keys=True, default=str, separators=(",", ":")),
        fps=(0.0 if round(fps, 6) == 0 else round(fps, 6)),
    )
    return VideoAnalysis(
        sha256=sha256,
        file_size=path.stat().st_size,
        probe=probe,
        frames=tuple(frames_list),
        decode_seconds=time.perf_counter() - decode_started,
    )
