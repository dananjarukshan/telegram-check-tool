# Fingerprint Compatibility Audit

Audit date: 2026-09-08; FFmpeg runtime policy revalidated 2026-09-15
Checker audited: the complete current `telegram-check-tool` working tree, including uncommitted and untracked source  
Authority audited: the current sibling `../reference-fingerprint-generator` project, version/schema 1.2.0

## Result

**OVERALL NORMATIVE FINGERPRINT STATUS: COMPATIBLE**

**NO FINGERPRINT ALGORITHM MIGRATION REQUIRED**

The core fingerprint math is compatible. The checker produced every authoritative canonical image value, including all crop-resistant segments, and its production video path produced the same metadata, timestamps, pHash, dHash, and wHash records as the generator for the synthetic one-second video at `D = 0.25`.

The checker now accepts the generator's schema/generator 1.2.0 privacy and
advanced-filename packages, defaults video sampling to 0.25 seconds, persists the
complete algorithm contract per indexed object, and passes the shared image and
video compatibility vectors. Checker matching remains intentionally richer than
the generator's explicitly non-normative benchmark policy; that does not affect
fingerprint interchange compatibility.

## Authority and interpretation

The normative fingerprint authority is [the generator specification](../reference-fingerprint-generator/FINGERPRINT_SPEC.md), [schema](../reference-fingerprint-generator/fingerprint_schema.json), and the constants/normalization/hashing/video source under `../reference-fingerprint-generator/fingerprint_generator/`.

The generator does not define production matching thresholds in `FINGERPRINT_SPEC.md` or the JSON schema. Its only matching implementation is in `fingerprint_generator/benchmarking.py`, and [BENCHMARK.md](../reference-fingerprint-generator/BENCHMARK.md) explicitly calls it an analysis-only candidate policy. To satisfy the requested matching comparison, matching statuses below compare the checker with that benchmark policy; they are not schema or hash-generation compatibility requirements.

## Image fingerprints

### SHA-256

GENERATOR:

Lowercase, 64-character SHA-256 of the exact original file bytes. Video uses a 1 MiB chunk loop. Still-image source reads one byte snapshot with `Path.read_bytes()`, hashes that snapshot with `hashlib.sha256(data).hexdigest()`, and decodes the same bytes. The specification describes 1 MiB chunks for SHA-256 generally; this source-level still-image read difference does not change the digest.

CHECKER:

`calculate_sha256()` reads exact file bytes in 1 MiB chunks and returns `hexdigest()`. `analyze_image()` reads a whole byte snapshot and `analyze_image_bytes()` uses `hashlib.sha256(data).hexdigest()`. Output is lowercase, 64-character hex with no prefix. Both B2 and local reference image indexing use the one-snapshot analysis path.

STATUS:
COMPATIBLE

### pHash

GENERATOR:

ImageHash 4.3.2 `imagehash.phash(image, hash_size=8, highfreq_factor=4)` on the normalized RGB image. This is a 64-bit hash; ImageHash internally converts to luminance and resizes to 32 by 32 for the DCT.

CHECKER:

The exact same ImageHash call and explicit parameters are used by `basic_perceptual_hashes()` for stills and video frames.

STATUS:
COMPATIBLE

### dHash

GENERATOR:

ImageHash 4.3.2 `imagehash.dhash(image, hash_size=8)`, the horizontal difference hash. It is not `dhash_vertical`. ImageHash internally uses a 9 by 8 luminance image to produce 64 comparison bits.

CHECKER:

The exact same horizontal `imagehash.dhash(..., hash_size=8)` call is used.

STATUS:
COMPATIBLE

### wHash

GENERATOR:

ImageHash 4.3.2 `imagehash.whash(image, hash_size=8, image_scale=None, mode="haar", remove_max_haar_ll=True)`. The wavelet hash is 64 bits. With `image_scale=None`, ImageHash selects its natural power-of-two working scale from the image dimensions.

CHECKER:

The exact same ImageHash call and parameters are used.

STATUS:
COMPATIBLE

### aHash

GENERATOR:

ImageHash 4.3.2 `imagehash.average_hash(image, hash_size=8)`, producing 64 bits from ImageHash's internal 8 by 8 luminance resize.

CHECKER:

The exact same `average_hash(..., hash_size=8)` call is used for still images. It is intentionally not generated for video frames, matching the generator.

STATUS:
COMPATIBLE

### Crop-resistant hashes

GENERATOR:

ImageHash 4.3.2 `crop_resistant_hash()` with a pHash callback using `hash_size=8` and `highfreq_factor=4`; `limit_segments=None`, `segment_threshold=128`, `min_segment_size=500`, and `segmentation_image_size=300`. Every segment is a 64-bit pHash. Values are lowercased, sorted by ascending code-point order, and duplicates are retained.

CHECKER:

Uses the exact same callback and segmentation parameters. It returns a sorted tuple in memory and serializes it as a compact JSON array in the database; duplicates are retained.

STATUS:
COMPATIBLE

## Image normalization

### EXIF orientation

GENERATOR:

Records encoded first-frame dimensions before orientation, seeks frame zero, then calls `PIL.ImageOps.exif_transpose()` exactly once. All eight EXIF orientation values are handled and applied orientation metadata is removed from the normalized object.

CHECKER:

Records source dimensions before orientation, seeks frame zero, and calls `ImageOps.exif_transpose()` exactly once.

STATUS:
COMPATIBLE

### Transparency handling and background

GENERATOR:

If the oriented image has an `A` band or a Pillow `transparency` info entry, converts to RGBA, alpha-composites over opaque white `(255,255,255,255)`, then converts to RGB. Otherwise it directly converts to RGB.

CHECKER:

Uses the same alpha/transparency detection and opaque-white RGBA composite.

STATUS:
COMPATIBLE

### RGB conversion

GENERATOR:

Always returns a fully loaded RGB image. No ICC transform, sharpening, denoising, or other preprocessing is applied.

CHECKER:

Always returns a fully loaded RGB image via the same conversion branches. No additional preprocessing is applied before hashes.

STATUS:
COMPATIBLE

### Resize behavior

GENERATOR:

Normalization itself does not resize. Each ImageHash function performs its own pinned-library internal resize. Crop segmentation uses `segmentation_image_size=300`. The optional embedding pipeline has a separate BICUBIC shorter-side-256 and center-crop-224 process, which is not part of perceptual hashing.

CHECKER:

Normalization itself does not resize. The same pinned ImageHash version and calls control internal resizing, and the optional embedding preprocessing separately matches the generator's BICUBIC/224 process.

STATUS:
COMPATIBLE

### Hash sizes

GENERATOR:

`hash_size=8` for pHash, horizontal dHash, Haar wHash, aHash, and every crop segment: 64 bits and 16 hexadecimal characters each.

CHECKER:

Uses `HASH_SIZE = 8` for the same hashes and crop callback. Package validation requires exactly 16 lowercase hexadecimal characters.

STATUS:
COMPATIBLE

### Hash serialization

GENERATOR:

Normal hashes use `str(hash).lower()`: exactly 16 lowercase hex characters, no `0x`, leading zeroes retained. Crop hashes are a sorted JSON array of those strings. SHA-256 is 64 lowercase hex characters. Normative JSON is UTF-8, two-space-indented, LF-terminated, and ends with one newline.

CHECKER:

Generated normal hashes use `str(hash).lower()` and preserve 16 characters and leading zeroes. Crop hashes are sorted and stored as compact JSON arrays in SQLite. The package importer validates the same lowercase hex shapes. The checker does not regenerate the generator's interchange JSON, so JSON whitespace is not a matching input.

STATUS:
COMPATIBLE

## Video fingerprints

### Frame sampling interval

GENERATOR:

Accepts a positive decimal `D`, stores it, and defaults to `D = 0.25` seconds in both CLI and GUI.

CHECKER:

Production `analyze_video()` accepts any positive interval and reproduces generator samples when given the same `D`. `load_config()`, `.env.example`, and the Render Blueprint default `VIDEO_FRAME_INTERVAL_SEC` to `0.25`.

STATUS:
COMPATIBLE

### FFmpeg sampling behavior

GENERATOR:

Probes using `imageio_ffmpeg.read_frames(path, pix_fmt="rgb24")`, converts `str(D)` to `Fraction`, takes the reduced reciprocal `N/M`, then samples with a second reader using exactly `fps=fps=N/M:start_time=0:round=near:eof_action=pass`.

CHECKER:

The active local/B2/upgrade production path is `analyze_video()`, which uses the same two readers, `rgb24`, decimal-to-rational conversion, reduced reciprocal, and exact filter string. The older `sample_video_frames()` helper instead invokes a system `ffmpeg`, uses a decimal FPS string, omits `round=near:eof_action=pass`, and does not apply the duration cutoff. Repository call-site inspection found that helper only in tests; production indexers call `analyze_video()`.

STATUS:
COMPATIBLE

### Frame normalization

GENERATOR:

Uses FFmpeg packed `rgb24` at the sampled output/display dimensions, constructs a Pillow `RGB` image directly, applies no still-image EXIF step, and retains FFmpeg's normal display-rotation behavior. No additional frame resize or preprocessing occurs before perceptual hashes.

CHECKER:

The production path uses the same `rgb24` bytes, sampled dimensions, direct `Image.frombytes("RGB", ...)`, and no EXIF or extra preprocessing.

STATUS:
COMPATIBLE

### Video-frame pHash

GENERATOR:

The same 64-bit pHash call used for still images: `phash(hash_size=8, highfreq_factor=4)`.

CHECKER:

Uses the shared still/frame `basic_perceptual_hashes()` implementation with identical parameters.

STATUS:
COMPATIBLE

### Video-frame dHash

GENERATOR:

The same 64-bit horizontal `dhash(hash_size=8)` used for still images.

CHECKER:

Uses the shared identical horizontal dHash call.

STATUS:
COMPATIBLE

### Video-frame wHash

GENERATOR:

The same 64-bit Haar wHash parameters used for still images. Video frames contain pHash, dHash, and wHash, but no aHash or crop-resistant hash.

CHECKER:

The production path generates pHash, dHash, and wHash with the same shared function and parameters, and does not add aHash or crop segments to frames.

STATUS:
COMPATIBLE

### Timestamp behavior

GENERATOR:

Frame `i` receives `i * D` from rational arithmetic, rounded to nine decimal places with negative zero normalized to `0.0`. A decoded frame is discarded and decoding stops when its assigned timestamp is `>= duration - 1e-9`. Duration and source FPS are rounded to six decimal places.

CHECKER:

Production `analyze_video()` uses the same rational timestamp, nine-place rounding/zero normalization, cutoff, and six-place metadata rounding. The test-only legacy helper rounds timestamps to six places and lacks the cutoff, but it is not a production call path.

STATUS:
COMPATIBLE

## Matching

The `GENERATOR` behavior in this section is the generator repository's **non-normative benchmark policy**, because the authoritative fingerprint specification defines no production matcher.

### Hamming distance implementation

GENERATOR:

Benchmark code parses each hexadecimal hash as an integer, XORs the two values, and returns `.bit_count()`. Distances are bit counts, not hexadecimal-character differences or similarity percentages.

CHECKER:

The package matcher uses the same integer-XOR-bit-count operation and requires 16-character hashes. The legacy matcher uses `ImageHash.hex_to_hash(a) - ImageHash.hex_to_hash(b)`, which is equivalent bitwise Hamming distance for equal-length valid hashes. BK-tree distances also use XOR and `.bit_count()`.

STATUS:
COMPATIBLE

### pHash thresholds

GENERATOR:

Benchmark-only policy uses pHash distance `<= 10` as one vote. It has no strong/review pHash tiers. Video uses the same `<= 10` vote.

CHECKER:

Defaults are pHash strong `<= 6`, review `<= 10`, image shortlist radius `18`, and video-frame pHash `<= 6`. The legacy still and hash-only matchers classify only from pHash at 6/10. The package matcher combines the 6/10 boundaries with other evidence and scores.

STATUS:
INCOMPATIBLE

### dHash thresholds

GENERATOR:

Benchmark-only policy treats dHash `<= 10` as one vote in the two-of-four image or two-of-three frame rule.

CHECKER:

The package matcher defaults `dhash_support_max` to 10, but dHash is a support signal inside different acceptance rules. The legacy still and hash-only matchers record dHash distance but do not use it for acceptance. The legacy video sequence matcher also gates only on pHash.

STATUS:
INCOMPATIBLE

### Multi-hash scoring

GENERATOR:

Benchmark-only image policy is Boolean: at least two of pHash/dHash/wHash/aHash have distance `<= 10`, or minimum cross-product crop distance is `<= 10`. It has no weighted score. Benchmark video frames use at least two of pHash/dHash/wHash at `<= 10`.

CHECKER:

The primary package image matcher calculates similarities `1 - distance/64`, then a renormalized weighted mean: pHash 0.30, dHash 0.12, wHash 0.15, aHash 0.08, aspect ratio 0.05, crop 0.20, and compatible embedding 0.10. Default score boundaries are 0.90/0.78/0.62, with additional branching rules. The legacy matcher instead uses pHash alone. Neither reproduces the benchmark Boolean policy.

STATUS:
INCOMPATIBLE

### Crop matching

GENERATOR:

The normative spec says to compare segment arrays as candidate sets with ImageHash Hamming distance, not concatenate them. The benchmark-only decision is the minimum distance over every reference/query segment pair `<= 10`.

CHECKER:

The package matcher compares candidates without concatenation, but computes a directional score. For every reference segment it finds the nearest archive segment, converts distances to similarities, calculates coverage at distance `<= 10`, and returns `0.55 * best + 0.30 * mean + 0.15 * coverage`. Default strong/review score boundaries are 0.82/0.65; shortlist crop radius is 12 plus hash-band candidates. Duplicates can affect mean and coverage. This is not equivalent to minimum pair distance `<= 10`.

STATUS:
INCOMPATIBLE

### Image-in-video matching

GENERATOR:

No still-image-in-video matcher is defined by the specification or benchmark. The closest benchmark concept requires two of three frame hashes at distance `<= 10`, but it is used for video-to-video frame coverage.

CHECKER:

Primary package matching shortlists frames by pHash/dHash/wHash and accepts a frame when `(pHash <= 6 OR both dHash and wHash <= 10 OR embedding >= 0.92)` and the combined frame score is at least 0.78. It stores the best qualifying frame per video. The legacy extended matcher accepts the best frame solely when pHash is `<= 10`, using dHash only as a tie-breaker. These are checker-specific and mutually different policies.

STATUS:
INCOMPATIBLE

### Video sequence matching

GENERATOR:

Benchmark-only video policy is unordered coverage: at least 50% of query frames must each find any reference frame where at least two of pHash/dHash/wHash have distance `<= 10`.

CHECKER:

Primary package matching finds a longest strictly increasing reference/archive index chain. A frame pair qualifies on `pHash <= 6` or on both `dHash <= 10` and `wHash <= 10`. It requires at least two pairs and either at least `min(3, reference_frame_count)` pairs or at least 60% reference-frame coverage, scores `0.65 * mean three-hash similarity + 0.35 * coverage`, and stores the result as `VIDEO_CLIP_MATCH`. Exact video SHA-256 equality is separately stored as `EXACT_VIDEO_MATCH`. The legacy sequence matcher greedily finds an ordered chain using pHash `<= 6` only and the same two/min-three-or-60% evidence rule. Neither matches the benchmark's unordered two-of-three/50% policy.

STATUS:
INCOMPATIBLE

## Package and runtime compatibility findings

### Schema and generator version

GENERATOR:

`generator_version = "1.2.0"` and `fingerprint_schema_version = "1.2.0"`, both at the package root and schema version at every media record.

CHECKER:

Requires both values to be `"1.2.0"`. Its bundled `FINGERPRINT_SPEC.md` and `fingerprint_schema.json` are byte-content equivalent to the authority copies. Incompatible packages are rejected before production B2 indexing or matching.

STATUS:
COMPATIBLE

### Reference labels and filename privacy

GENERATOR:

Every media/error record requires a unique package-local `reference_NNN` label. Default `include_original_filenames` is false and `original_filename` must be absent. In advanced mode it must be a basename and the setting is true.

CHECKER:

Requires and persists unique `reference_label` values, enforces `settings.include_original_filenames`, accepts privacy-mode records without filenames, and accepts only basenames when advanced filename inclusion is enabled.

STATUS:
COMPATIBLE

### Normalization and algorithm metadata versions

GENERATOR:

Normalization is `exif-transpose-rgb-white-v1`; root `algorithm_metadata` is generated from the 1.2.0 constants.

CHECKER:

Uses the same normalization string and an algorithm metadata mapping identical to the current generator. The algorithm metadata is unchanged from 1.1.0 to 1.2.0.

STATUS:
COMPATIBLE

### Required dependency versions

GENERATOR:

Pillow 12.3.0, ImageHash 4.3.2, NumPy 2.2.6, SciPy 1.15.3, PyWavelets 1.8.0, imageio-ffmpeg 0.6.0, optional onnxruntime 1.20.1, and Python 3.10 through 3.13. FFmpeg runtime version is recorded per package.

CHECKER:

Pins the same fingerprint-affecting versions and optional ONNX Runtime. The
human-readable FFmpeg runtime/build field remains recorded as diagnostic
metadata, but literal equality is not required across platforms. A differing
FFmpeg description produces a warning; the exact declared video algorithm,
pinned `imageio-ffmpeg` version, and canonical video timestamps/hashes remain
compatibility gates.

STATUS:
COMPATIBLE

### Still-image immutable-snapshot guarantee

GENERATOR:

Reads still bytes once, deriving SHA-256, byte length, and decoded pixels from that one snapshot.

CHECKER:

Both B2 and local reference indexing read one immutable byte snapshot and derive change detection, SHA-256, size, decoding, normalization, and hashes from that snapshot.

STATUS:
COMPATIBLE

### Non-production legacy video helper

GENERATOR:

Only the exact rational/filter/cutoff video sampler is present.

CHECKER:

The legacy helper now uses the same reduced rational FPS expression, full `round=near:eof_action=pass` filter, nine-place timestamp behavior, and duration cutoff. All production indexers use the directly vector-tested `analyze_video()` implementation.

STATUS:
COMPATIBLE

## Compatibility test evidence

### Canonical image vector

GENERATOR:

The authoritative 96 by 72 RGB PNG produces:

- SHA-256 `463073a89b2179ec74e4764c5e8351425e033a0de9a744970e8d0fb63de33c8e`
- pHash `f2979347c3667007`
- dHash `cc389c31e3946799`
- wHash `669e07dc71c0f1cc`
- aHash `668e07d879c0b1cc`
- the 11 sorted crop hashes declared in `fingerprint_generator/test_vector.py`

The generator offline self-test passed all nine checks during this audit.

CHECKER:

The checker returned the exact same SHA-256, four normal hashes, and all 11 crop
hashes for the authoritative file. Its canonical self-test passed `library
versions`, `sha256`, `phash`, `dhash`, `whash`, `ahash`,
`crop_resistant_phash`, `video frame timestamps`, and `video frame hashes` when
executed with the authority project's compatible virtual environment.

STATUS:
COMPATIBLE

### Synthetic video vector

GENERATOR:

For its one-second, 8-FPS synthetic video sampled at 0.25 seconds, emits four frames at `[0.0, 0.25, 0.5, 0.75]` and deterministic pHash/dHash/wHash values.

CHECKER:

For the same temporary synthetic video and interval, production `analyze_video()` returned equal metadata and equal complete frame dictionaries, including timestamps and all three hashes.

STATUS:
COMPATIBLE

## Audit limitations and safety

- No real B2 client was created and no production B2 listing, read, download, or write operation was performed.
- No production media, database, report, log, or existing generated output was processed.
- Only the generator's canonical PNG and a temporary synthetic self-test video were hashed.
- The checker self-test and offline suite were run with the project's pinned embedded Python runtime.

## Migration disposition

The schema/import/default/snapshot/video-helper compatibility work identified by
the original audit is complete. Existing incompatible database rows are retained
but marked `fingerprint_upgrade_status = 'pending'` and cannot enter matching
until regenerated. The checker-specific staged matching policy is intentionally
not presented as part of the generator's normative fingerprint algorithm.
