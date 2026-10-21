"""Run one OCR page with the explicitly configured local RapidOCR installation."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
import sys
from typing import Any

from json_io import configure_utf8_output


def _load_request() -> dict[str, Any]:
    value = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    if not isinstance(value, dict) or value.get("schema_version") != "1.0" or value.get("backend_kind") != "rapidocr_onnxruntime":
        raise ValueError("invalid worker request")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _score(value: Any) -> float | None:
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _bbox(value: Any) -> list[list[float]] | None:
    if hasattr(value, "tolist"):
        value = value.tolist()
    if not isinstance(value, (list, tuple)):
        return None
    points: list[list[float]] = []
    for point in value:
        try:
            x, y = float(point[0]), float(point[1])
        except (TypeError, ValueError, IndexError):
            return None
        if not math.isfinite(x) or not math.isfinite(y):
            return None
        points.append([x, y])
    return points or None


def run() -> dict[str, Any]:
    request = _load_request()
    page = request.get("page")
    image = Path(request["image_path"])
    models = request.get("models")
    if not isinstance(page, int) or page < 1 or not image.is_file() or not isinstance(models, dict) or set(models) != {"det", "cls", "rec"}:
        raise ValueError("invalid page or model configuration")
    if _sha256(image) != request.get("image_sha256"):
        raise ValueError("page image hash mismatch")
    model_paths: dict[str, str] = {}
    model_hashes: dict[str, str] = {}
    for role in ("det", "cls", "rec"):
        record = models[role]
        model_path = Path(record["path"])
        if not model_path.is_absolute() or not model_path.is_file() or _sha256(model_path) != record.get("sha256"):
            raise ValueError(f"{role} model hash mismatch")
        model_paths[role] = str(model_path)
        model_hashes[role] = record["sha256"]

    import cv2
    from rapidocr_onnxruntime import RapidOCR

    version = importlib.metadata.version("rapidocr-onnxruntime")
    engine = RapidOCR(
        det_model_path=model_paths["det"],
        cls_model_path=model_paths["cls"],
        rec_model_path=model_paths["rec"],
        intra_op_num_threads=1,
        inter_op_num_threads=1,
        det_use_cuda=False,
        cls_use_cuda=False,
        rec_use_cuda=False,
        det_use_dml=False,
        cls_use_dml=False,
        rec_use_dml=False,
    )
    pixels = cv2.imread(str(image))
    if pixels is None:
        raise ValueError("rendered page image could not be decoded")
    result, _elapsed = engine(pixels)
    items: list[dict[str, Any]] = []
    for record in result or []:
        if not isinstance(record, (list, tuple)) or len(record) < 3:
            continue
        text = record[1]
        confidence = _score(record[2])
        if not isinstance(text, str) or confidence is None:
            continue
        items.append({"text": text, "confidence": confidence, "bbox": _bbox(record[0])})
    return {
        "schema_version": "1.0", "backend_kind": "rapidocr_onnxruntime", "page": page,
        "component": "rapidocr-onnxruntime", "component_version": version,
        "onnxruntime_version": importlib.metadata.version("onnxruntime"),
        "model_sha256": model_hashes, "result": items,
    }


def main() -> int:
    configure_utf8_output()
    try:
        output = run()
    except Exception as error:
        # Keep failures machine-readable and avoid returning arbitrary exception text.
        print(json.dumps({"schema_version": "1.0", "status": "failed", "code": type(error).__name__}, ensure_ascii=False))
        return 2
    print(json.dumps(output, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
