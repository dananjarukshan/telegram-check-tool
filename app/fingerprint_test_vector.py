"""Canonical compatibility fixtures shared with ReferenceFingerprintGenerator."""

import hashlib
import io
from pathlib import Path

import imageio_ffmpeg
import numpy as np
from PIL import Image


TEST_VECTOR_SHA256 = "463073a89b2179ec74e4764c5e8351425e033a0de9a744970e8d0fb63de33c8e"
TEST_VECTOR_REFERENCE_LABEL = "reference_001"
TEST_VECTOR_HASHES = {
    "phash": "f2979347c3667007",
    "dhash": "cc389c31e3946799",
    "whash": "669e07dc71c0f1cc",
    "ahash": "668e07d879c0b1cc",
}
TEST_VECTOR_CROP_HASHES = [
    "8ca3730eb44f5897",
    "90851f1df957a1e8",
    "95235f807e837c87",
    "c4b5a1bb28da2f52",
    "cf449c1991b6b617",
    "d215698f21ce99e6",
    "d3a5bf604a1a133e",
    "d625a92aaab2a96d",
    "ebb3e240862cbcb6",
    "f10c07499fa47ad3",
    "f2979347c3667007",
]
TEST_VECTOR_VIDEO_TIMESTAMPS = [0.0, 0.25, 0.5, 0.75]
TEST_VECTOR_VIDEO_HASHES = [
    ("95204a970f1e9f1f", "fe9ebefefefcfcf8", "00060e3fffff3e00"),
    ("db346bc2c539b898", "f9f9b9b8f8f9f9f1", "001c1dfffffd0018"),
    ("e4b16e4ec63131f1", "e7879e94e5e3e7e7", "1073c7ffff003070"),
    ("f1938c4c39b3b24e", "9e9e8d8d93978f9f", "c3efefef0000c0e3"),
]

WIDTH = 96
HEIGHT = 72

CANONICAL_TEST_IMAGE_PATH = Path(__file__).parent / "test_vectors" / "test_image.png"
FALLBACK_TEST_IMAGE_PATH = Path(__file__).parent.parent / "test_vectors" / "test_image.png"


def load_canonical_test_image_bytes() -> bytes:
    """Return the exact, byte-stable bytes of the canonical PNG test fixture."""

    if CANONICAL_TEST_IMAGE_PATH.is_file():
        data = CANONICAL_TEST_IMAGE_PATH.read_bytes()
    elif FALLBACK_TEST_IMAGE_PATH.is_file():
        data = FALLBACK_TEST_IMAGE_PATH.read_bytes()
    else:
        output = io.BytesIO()
        build_test_image().save(output, format="PNG", compress_level=9, optimize=False)
        data = output.getvalue()

    digest = hashlib.sha256(data).hexdigest()
    if digest != TEST_VECTOR_SHA256:
        raise ValueError(
            f"canonical test vector SHA256 mismatch: expected {TEST_VECTOR_SHA256}, got {digest}"
        )
    return data


def build_test_image() -> Image.Image:
    """Build the exact RGB pixels represented by the generator's canonical PNG."""

    image = Image.new("RGB", (WIDTH, HEIGHT))
    pixels = image.load()
    for y in range(HEIGHT):
        for x in range(WIDTH):
            checker = 72 if ((x // 12) + (y // 9)) % 2 else 0
            color = (
                (17 * x + 3 * y + checker) % 256,
                (5 * x + 13 * y + checker // 2) % 256,
                (11 * x + 7 * y + checker // 3) % 256,
            )
            if 9 <= x < 41 and 8 <= y < 29:
                color = (238, 42, 51)
            if (x - 70) ** 2 + (y - 20) ** 2 <= 12**2:
                color = (30, 206, 89)
            if 49 <= x < 88 and 43 <= y < 64:
                color = (33, 88, 232)
            if abs((2 * y) - x) <= 2:
                color = (8, 8, 8)
            pixels[x, y] = color
    return image


def write_canonical_test_video(path: str | Path) -> None:
    """Write the generator's deterministic one-second video compatibility fixture."""

    width, height = 96, 64
    writer = imageio_ffmpeg.write_frames(
        str(path),
        (width, height),
        fps=8,
        codec="libx264",
        pix_fmt_in="rgb24",
        pix_fmt_out="yuv420p",
        ffmpeg_log_level="error",
    )
    writer.send(None)
    try:
        for index in range(8):
            yy, xx = np.mgrid[0:height, 0:width]
            frame = np.empty((height, width, 3), dtype=np.uint8)
            frame[..., 0] = (xx * 3 + index * 29) % 256
            frame[..., 1] = (yy * 5 + index * 17) % 256
            frame[..., 2] = ((xx + yy) * 2 + index * 11) % 256
            frame[8 + index:24 + index, 10 + index * 4:30 + index * 4] = (
                245,
                35,
                70,
            )
            writer.send(frame.tobytes())
    finally:
        writer.close()
