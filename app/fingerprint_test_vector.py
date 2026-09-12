"""Canonical compatibility fixtures shared with ReferenceFingerprintGenerator."""

from __future__ import annotations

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

WIDTH = 96
HEIGHT = 72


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
