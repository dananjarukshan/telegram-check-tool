"""Optional deterministic local ONNX embeddings from the generator contract."""

from __future__ import annotations

import hashlib
import math
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from app.fingerprint_spec import EMBEDDING_PREPROCESSING_VERSION


class EmbeddingConfigurationError(RuntimeError):
    pass


class OnnxImageEmbedder:
    """Run one local ONNX visual model without downloads or network access."""

    def __init__(self, model_path: Path):
        model_path = model_path.expanduser()
        if not model_path.is_file():
            raise EmbeddingConfigurationError(f"embedding model is not a file: {model_path}")
        try:
            import onnxruntime as ort
        except ImportError as exc:
            raise EmbeddingConfigurationError(
                "onnxruntime is not installed; install requirements-embedding.txt"
            ) from exc
        options = ort.SessionOptions()
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_DISABLE_ALL
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self._session = ort.InferenceSession(
            str(model_path), sess_options=options, providers=["CPUExecutionProvider"]
        )
        inputs = self._session.get_inputs()
        outputs = self._session.get_outputs()
        if len(inputs) != 1 or not outputs:
            raise EmbeddingConfigurationError(
                "the ONNX model must have exactly one input and at least one output"
            )
        shape = inputs[0].shape
        if len(shape) != 4:
            raise EmbeddingConfigurationError("the ONNX input must be four-dimensional NCHW")
        if isinstance(shape[0], int) and shape[0] != 1:
            raise EmbeddingConfigurationError("the ONNX input batch dimension must accept 1")
        for actual, expected in zip(shape[-3:], (3, 224, 224)):
            if isinstance(actual, int) and actual != expected:
                raise EmbeddingConfigurationError(
                    "the ONNX input must accept shape [1, 3, 224, 224]"
                )
        if inputs[0].type != "tensor(float)":
            raise EmbeddingConfigurationError("the ONNX input type must be float32")
        self._input_name = inputs[0].name
        self._output_name = outputs[0].name
        self._model_sha256 = _sha256(model_path)

    @property
    def model_sha256(self) -> str:
        return self._model_sha256

    @property
    def package_metadata(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "runtime": "onnxruntime-cpu",
            "model_sha256": self._model_sha256,
            "preprocessing_version": EMBEDDING_PREPROCESSING_VERSION,
        }

    def embed(self, image: Image.Image) -> list[float]:
        tensor = _preprocess(image)
        result = self._session.run([self._output_name], {self._input_name: tensor})[0]
        flat = np.asarray(result, dtype=np.float32).reshape(-1).astype(np.float64)
        if flat.size == 0 or not np.all(np.isfinite(flat)):
            raise EmbeddingConfigurationError("the ONNX output must be non-empty and finite")
        norm = math.sqrt(float(np.dot(flat, flat)))
        if norm > 0:
            flat /= norm
        values = np.round(flat, decimals=8)
        return [0.0 if value == 0 else float(value) for value in values]


def _preprocess(image: Image.Image) -> np.ndarray:
    rgb = image.convert("RGB")
    width, height = rgb.size
    scale = 256.0 / min(width, height)
    resized_width = max(256, int(round(width * scale)))
    resized_height = max(256, int(round(height * scale)))
    resized = rgb.resize((resized_width, resized_height), Image.Resampling.BICUBIC)
    left = (resized_width - 224) // 2
    top = (resized_height - 224) // 2
    cropped = resized.crop((left, top, left + 224, top + 224))
    pixels = np.asarray(cropped, dtype=np.float32) / np.float32(255.0)
    mean = np.asarray([0.485, 0.456, 0.406], dtype=np.float32)
    std = np.asarray([0.229, 0.224, 0.225], dtype=np.float32)
    pixels = (pixels - mean) / std
    return np.ascontiguousarray(pixels.transpose(2, 0, 1)[None, ...], dtype=np.float32)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
