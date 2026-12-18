import importlib.util
import threading

from PIL import Image

_ENGINE = None
_ENGINE_LOCK = threading.Lock()


def available() -> bool:
    return importlib.util.find_spec("rapidocr_onnxruntime") is not None


def _get_engine():
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is None:
            from rapidocr_onnxruntime import RapidOCR

            _ENGINE = RapidOCR(det_box_thresh=0.35)
        return _ENGINE


def _reconstruct_lines(result: list) -> str:
    """Group OCR boxes that share a horizontal row into reading-order lines."""
    items = []
    for entry in result:
        if len(entry) < 2 or not str(entry[1]).strip():
            continue
        box, text = entry[0], str(entry[1]).strip()
        xs = [pt[0] for pt in box]
        ys = [pt[1] for pt in box]
        y_center = (min(ys) + max(ys)) / 2.0
        height = max(max(ys) - min(ys), 10.0)
        items.append((y_center, min(xs), height, text))
    items.sort(key=lambda item: (item[0], item[1]))
    rows: list[list[tuple[float, float, float, str]]] = []
    for item in items:
        if rows and abs(item[0] - rows[-1][0][0]) <= max(rows[-1][0][2], item[2]) * 0.55:
            rows[-1].append(item)
        else:
            rows.append([item])
    return "\n".join(" ".join(cell[3] for cell in sorted(row, key=lambda c: c[1])) for row in rows).strip()


def recognize(image: Image.Image) -> str:
    """Run CPU RapidOCR on a preprocessed PIL image and return reading-order lines."""
    result, _ = _get_engine()(image)
    if not result:
        return ""
    return _reconstruct_lines(result)
