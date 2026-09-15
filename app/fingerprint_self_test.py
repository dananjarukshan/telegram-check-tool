"""Offline compatibility self-test using the generator's canonical pixels."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from app.fingerprint_package import FingerprintPackageError, validate_runtime_compatibility
from app.fingerprint_test_vector import (
    TEST_VECTOR_CROP_HASHES,
    TEST_VECTOR_HASHES,
    TEST_VECTOR_SHA256,
    TEST_VECTOR_VIDEO_HASHES,
    TEST_VECTOR_VIDEO_TIMESTAMPS,
    load_canonical_test_image_bytes,
    write_canonical_test_video,
)
from app.hashing import analyze_image_bytes
from app.video_processing import analyze_video


@dataclass(frozen=True, slots=True)
class FingerprintSelfTestResult:
    passed: bool
    checks: tuple[str, ...]
    error: str | None = None


def run_fingerprint_self_test(*, check_runtime: bool = True) -> FingerprintSelfTestResult:
    checks: list[str] = []
    try:
        if check_runtime:
            validate_runtime_compatibility()
            checks.append("library versions")
        canonical_bytes = load_canonical_test_image_bytes()
        result = analyze_image_bytes(canonical_bytes, filename_suffix=".png")
        if result.sha256 != TEST_VECTOR_SHA256:
            raise AssertionError(
                f"sha256 expected {TEST_VECTOR_SHA256}, received {result.sha256}"
            )
        checks.append("sha256")
        for field, expected in TEST_VECTOR_HASHES.items():
            actual = getattr(result, field)
            if actual != expected:
                raise AssertionError(f"{field} expected {expected}, received {actual}")
            checks.append(field)
        if list(result.crop_resistant_phash) != TEST_VECTOR_CROP_HASHES:
            raise AssertionError(
                "crop_resistant_phash differs from the shared canonical vector"
            )
        checks.append("crop_resistant_phash")
        with TemporaryDirectory(prefix="fingerprint-self-test-") as raw:
            video_path = Path(raw) / "test_video.mp4"
            write_canonical_test_video(video_path)
            video = analyze_video(video_path, 0.25)
        timestamps = [frame.timestamp for frame in video.frames]
        if timestamps != TEST_VECTOR_VIDEO_TIMESTAMPS:
            raise AssertionError(
                "video frame timestamps expected "
                f"{TEST_VECTOR_VIDEO_TIMESTAMPS}, received {timestamps}"
            )
        checks.append("video frame timestamps")
        frame_hashes = [
            (frame.phash, frame.dhash, frame.whash) for frame in video.frames
        ]
        if frame_hashes != TEST_VECTOR_VIDEO_HASHES:
            raise AssertionError(
                "video frame hashes differ from the shared canonical vector"
            )
        checks.append("video frame hashes")
    except (Exception, FingerprintPackageError) as exc:
        return FingerprintSelfTestResult(
            passed=False,
            checks=tuple(checks),
            error=f"{type(exc).__name__}: {exc}",
        )
    return FingerprintSelfTestResult(True, tuple(checks))


def assert_fingerprint_self_test() -> None:
    result = run_fingerprint_self_test()
    if not result.passed:
        raise FingerprintPackageError(
            "fingerprint compatibility self-test failed; production search is disabled: "
            + str(result.error)
        )
