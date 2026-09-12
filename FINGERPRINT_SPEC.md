# Fingerprint Compatibility Specification 1.2.0

This document is the compatibility contract between this generator and
`telegram-check-tool`. Implementations are compatible only when they follow the
rules below and use the exact dependency versions in `requirements.txt`.

Schema 1.2.0 makes customer privacy mode the default. It adds the required
package-local `reference_label`, makes `original_filename` optional, and records
the filename policy in `settings.include_original_filenames`. It does not change
image normalization, hashing, hash serialization, or video frame sampling from
schema 1.1.0. The canonical expected hashes therefore remain unchanged.

## Privacy and execution model

All inputs are local filesystem paths. Generation performs no HTTP, telemetry,
cloud API, model download, or media upload. Video decoding uses the FFmpeg binary
bundled by `imageio-ffmpeg`. Decoded frames exist only as RGB bytes in process
memory and are never written to disk.

## Required versions

| Component | Version |
|---|---:|
| Python | 3.10 through 3.13 (the exact runtime patch is recorded) |
| Pillow | 12.3.0 |
| ImageHash | 4.3.2 |
| NumPy | 2.2.6 |
| SciPy | 1.15.3 |
| PyWavelets | 1.8.0 |
| imageio-ffmpeg | 0.6.0 |
| FFmpeg | the bundled runtime version, recorded in every package |
| onnxruntime, optional | 1.20.1 |

`telegram-check-tool` must reject or explicitly migrate an unsupported
`fingerprint_schema_version`, `normalization_version`, or incompatible library
version. A package records versions at its root and on each media record.

The package root also records `generator_version` and `algorithm_metadata`.
`algorithm_metadata` is generated directly from the same constants used by the
hashing implementation. Its normative value is the `algorithmMetadata` constant
in `fingerprint_schema.json`; consumers must not silently substitute different
parameters.

## File selection and identity

Directories are scanned recursively. Supported suffixes are compared
case-insensitively. The image suffixes are `.jpg`, `.jpeg`, `.png`, `.webp`, and
`.bmp`; video suffixes are `.mp4`, `.mov`, `.mkv`, and `.webm`. Results are
ordered by case-folded filename, then case-folded POSIX-style path. Duplicate
resolved paths are processed once. For an animated image, only frame zero is
used.

After supported media are deduplicated and sorted, each item receives a
package-local label in the form `reference_001`, `reference_002`, and so on.
The minimum numeric width is three digits and expands when necessary. A failed
media item keeps the label it received before processing. Input-discovery errors
are labeled after the discovered media in their deterministic discovery-error
order. A reference label is for private human coordination within one package;
it is not a persistent content identity and may change when the input set
changes.

`sha256` is lowercase hexadecimal SHA-256 of the exact input file bytes, read in
1 MiB chunks. It is unrelated to image normalization. The persistent
`reference_id` is `image_sha256:<sha256>` or `video_sha256:<sha256>`.
`file_size` is the exact byte length. In the default privacy mode,
`settings.include_original_filenames` is `false` and `original_filename` is
absent from image, video, and error records. If the user explicitly enables the
advanced filename option, the field contains only the basename and the setting
is `true`. Absolute paths and parent paths are never stored. Original media
bytes are never stored. Image bytes are read once, so their SHA-256, byte length,
and decoded pixels describe the same snapshot. Video `format` is the uppercase
supported filename suffix without its leading dot.

## Image normalization

Normalization version is `exif-transpose-rgb-white-v1`. Every still image goes
through the one implementation in `fingerprint_generator/normalization.py`:

1. Record `original_width` and `original_height` from the encoded, un-oriented
   first frame.
2. Apply `PIL.ImageOps.exif_transpose` exactly once. This handles all eight EXIF
   orientation values and removes the applied orientation metadata.
3. If the oriented image has an alpha band or a Pillow `transparency` entry,
   convert it to RGBA, alpha-composite it over `(255,255,255,255)`, then convert
   to RGB. Otherwise, directly call `convert("RGB")`.
4. Fully load the resulting pixels. Do not apply ICC conversion, sharpening,
   denoising, or any other preprocessing.

`width` and `height` are the normalized display dimensions. `aspect_ratio` is
`round(width / height, 9)`. `format` is Pillow's uppercase format identifier
(`JPEG`, `PNG`, `WEBP`, or `BMP`).

Video frames arrive from FFmpeg already as packed `rgb24`; the still-image EXIF
step is not applied to decoded frames. FFmpeg's normal display-rotation behavior
is retained.

## Perceptual hashes

Hashes are computed by ImageHash 4.3.2. A normal hash is serialized with
`str(hash).lower()`: exactly 16 lowercase hexadecimal characters representing
64 bits. No `0x` prefix is used, and leading zeroes are retained.

| Field | Exact ImageHash call/parameters |
|---|---|
| `phash` | `phash(image, hash_size=8, highfreq_factor=4)` |
| `dhash` | `dhash(image, hash_size=8)` (horizontal difference) |
| `whash` | `whash(image, hash_size=8, image_scale=None, mode="haar", remove_max_haar_ll=True)` |
| `ahash` | `average_hash(image, hash_size=8)` |

The crop-resistant field is named `crop_resistant_phash` and is an array. It is
created with ImageHash 4.3.2 `crop_resistant_hash` using a pHash callback with
the pHash parameters above and these segmentation parameters:

- `limit_segments=None`
- `segment_threshold=128`
- `min_segment_size=500`
- `segmentation_image_size=300`

Each segment hash is serialized as a 16-character lowercase hex string. The
array is sorted by ascending code-point order; duplicate values are retained.
Consumers must compare crop-resistant arrays as sets of candidate segment
fingerprints, using ImageHash Hamming distance, rather than concatenating them.

## Video probing and sampling

The source is opened with `imageio_ffmpeg.read_frames(path, pix_fmt="rgb24")`.
The reported input `duration`, `fps`, and output/display `size` supply video
metadata. Duration and FPS are rounded to six decimal places in JSON.

Let the configured decimal interval be `D` seconds (default `0.25`). Convert
`str(D)` to a rational number. Sampling uses a second streaming decoder with
this exact FFmpeg video filter, where `N/M` is the reduced reciprocal of `D`:

```text
fps=fps=N/M:start_time=0:round=near:eof_action=pass
```

Sampled frames are enumerated from zero. Frame `i` receives timestamp `i * D`,
rounded to nine decimal places. A decoded frame is discarded, and decoding
stops, when its assigned timestamp is greater than or equal to
`duration - 1e-9`. Each retained RGB frame gets pHash, dHash, and wHash using the
same calls and serialization above. Frames are processed in memory and released;
no frame files are created.

## Optional ONNX visual embedding

Embeddings are disabled unless `--embedding-model LOCAL_FILE.onnx` is supplied.
The program never searches for or downloads a model. The model must have one
float32 four-dimensional NCHW input accepting `[1,3,224,224]`; the first model
output is used. The package stores the exact model-file SHA-256, so a consumer
must use the same model bytes.

Preprocessing version `imagenet-rgb-224-v1` is:

1. Begin with the normalized RGB still image or decoded RGB video frame.
2. Resize so the shorter side is 256 pixels using Pillow BICUBIC. Compute each
   new dimension with Python's ties-to-even
   `round(old_dimension * 256 / shorter_side)` and clamp to at least 256.
3. Take a 224 by 224 center crop. Integer left/top offsets use floor division.
4. Convert to float32 RGB in `[0,1]`, then channel-normalize with mean
   `[0.485,0.456,0.406]` and standard deviation `[0.229,0.224,0.225]`.
5. Transpose to contiguous float32 NCHW and add a batch dimension.
6. Run on ONNX Runtime CPU with sequential execution, one intra-op thread, one
   inter-op thread, and graph optimizations disabled.
7. Flatten the first output, calculate its L2 norm using float64, normalize when
   nonzero, round each value to eight decimal places, and serialize negative
   zero as `0.0`.

The numeric array is stored as `visual_embedding` on images and sampled frames.
Embedding values are meaningful only when model SHA-256, preprocessing version,
ONNX Runtime version, and model output selection all match.

## JSON and CSV serialization

The normative JSON schema is `fingerprint_schema.json`. JSON is UTF-8, indented
with two spaces, uses LF newlines, and ends with one newline. Arrays are ordered;
object key order is illustrative only. No creation timestamp is written, making
an unchanged run byte-for-byte reproducible. Original media is never embedded.

Before atomic replacement of an output JSON file, the generator validates every
required media and frame field, unique reference labels, the selected filename
privacy policy, basename-only optional filenames, 64-character SHA-256 values,
16-character perceptual hashes, sorted crop-resistant serialization, schema and
normalization versions, reference IDs, algorithm metadata, and finite embedding
values. JSON serialization uses `allow_nan=False`. A validation failure leaves
no new output file and does not replace an existing valid package.

CSV is an optional convenience representation, not the compatibility authority.
It has an image row, a video summary row, and one `video_frame` row per sample.
Array cells are compact JSON. Use JSON for interchange with
`telegram-check-tool`.

## Canonical test vector

`test_vectors/test_image.png` is a 96 by 72 RGB PNG. Its exact pixel recipe and
reproducible PNG encoder settings are in `test_vectors/create_test_image.py`.
With the required versions, its values are:

| Field | Expected value |
|---|---|
| Reference label (single-file package) | `reference_001` |
| SHA-256 | `463073a89b2179ec74e4764c5e8351425e033a0de9a744970e8d0fb63de33c8e` |
| pHash | `f2979347c3667007` |
| dHash | `cc389c31e3946799` |
| wHash | `669e07dc71c0f1cc` |
| aHash | `668e07d879c0b1cc` |

Run `python generate.py --input test_vectors/test_image.png` in both applications
and require all five values above to match before exchanging packages.
