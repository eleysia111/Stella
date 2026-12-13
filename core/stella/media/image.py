from __future__ import annotations

import io
import warnings
from dataclasses import dataclass


MAX_IMAGE_PIXELS = 40_000_000


class ImagePreparationError(ValueError):
    pass


@dataclass(frozen=True)
class PreparedImage:
    data: bytes
    mime_type: str
    source_format: str
    output_format: str
    width: int | None
    height: int | None
    frame_count: int
    color_stddev: float | None


def prepare_image_for_upload(
    data: bytes,
    *,
    max_output_bytes: int = 10 * 1024 * 1024,
) -> PreparedImage:
    if not isinstance(data, bytes) or not data:
        raise ImagePreparationError("image_empty")
    if type(max_output_bytes) is not int or max_output_bytes < 1:
        raise ValueError("max_output_bytes must be a positive integer")

    try:
        from PIL import Image, ImageOps, ImageStat
    except ImportError:
        source_format = _sniff_format(data)
        if source_format not in {"JPEG", "PNG"}:
            raise ImagePreparationError("image_decoder_required") from None
        if len(data) > max_output_bytes:
            raise ImagePreparationError("image_too_large_after_normalization")
        return PreparedImage(
            data=data,
            mime_type="image/jpeg" if source_format == "JPEG" else "image/png",
            source_format=source_format,
            output_format=source_format,
            width=None,
            height=None,
            frame_count=1,
            color_stddev=None,
        )

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                source_format = str(image.format or _sniff_format(data) or "UNKNOWN").upper()
                width, height = image.size
                if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                    raise ImagePreparationError("image_dimensions_out_of_range")
                frame_count = max(1, int(getattr(image, "n_frames", 1)))
                image.seek(0)
                frame = ImageOps.exif_transpose(image.copy())
                has_alpha = frame.mode in {"RGBA", "LA"} or "transparency" in image.info
                frame = frame.convert("RGBA" if has_alpha else "RGB")
                stats = ImageStat.Stat(frame.convert("RGB"))
                color_stddev = round(sum(stats.stddev[:3]) / 3, 1)

                output_format = "JPEG" if source_format == "JPEG" and not has_alpha else "PNG"
                output = io.BytesIO()
                if output_format == "JPEG":
                    frame.save(output, format="JPEG", quality=92, optimize=True)
                else:
                    frame.save(output, format="PNG", optimize=True)
                output_data = output.getvalue()
                if len(output_data) > max_output_bytes:
                    raise ImagePreparationError("image_too_large_after_normalization")
                return PreparedImage(
                    data=output_data,
                    mime_type="image/jpeg" if output_format == "JPEG" else "image/png",
                    source_format=source_format,
                    output_format=output_format,
                    width=frame.width,
                    height=frame.height,
                    frame_count=frame_count,
                    color_stddev=color_stddev,
                )
    except ImagePreparationError:
        raise
    except Exception as exc:
        raise ImagePreparationError("image_decode_failed") from exc


def _sniff_format(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "GIF"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    if data.startswith(b"BM"):
        return "BMP"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return "TIFF"
    return None


def image_payload_profile(data: bytes, content_type: str) -> dict[str, str | int]:
    declared_type = content_type.split(";", 1)[0].strip().lower()
    known_types = {
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
        "image/bmp",
        "image/tiff",
        "text/html",
        "application/json",
        "application/octet-stream",
    }
    safe_type = declared_type if declared_type in known_types else ("image/other" if declared_type.startswith("image/") else "other")
    signature = _sniff_format(data)
    sample = data.lstrip()[:32].lower()
    if signature:
        payload_kind = signature.lower()
    elif sample.startswith((b"<!doctype html", b"<html", b"<head", b"<body", b"<?xml")) or safe_type == "text/html":
        payload_kind = "html"
    elif sample.startswith((b"{", b"[")) or safe_type == "application/json":
        payload_kind = "json"
    elif not data:
        payload_kind = "empty"
    else:
        payload_kind = "unknown"
    return {
        "content_type": safe_type if declared_type else "missing",
        "payload_kind": payload_kind,
        "signature": signature.lower() if signature else "unknown",
        "bytes": len(data),
    }
