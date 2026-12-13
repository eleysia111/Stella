from __future__ import annotations

import io
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path


MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
MAX_DOCUMENT_TEXT_CHARS = 80_000
MAX_DOCX_EXPANDED_BYTES = 40 * 1024 * 1024
MAX_DOCX_MEMBERS = 1_000
MAX_PDF_PAGES = 200


class DocumentExtractionError(ValueError):
    pass


@dataclass(frozen=True)
class ExtractedDocument:
    text: str
    format: str
    truncated: bool = False


def extract_document(
    data: bytes,
    filename: str,
    *,
    max_bytes: int = MAX_DOCUMENT_BYTES,
    max_text_chars: int = MAX_DOCUMENT_TEXT_CHARS,
) -> ExtractedDocument:
    if not isinstance(data, bytes) or not data:
        raise DocumentExtractionError("document_empty")
    if type(max_bytes) is not int or max_bytes < 1 or len(data) > max_bytes:
        raise DocumentExtractionError("document_too_large")
    if type(max_text_chars) is not int or max_text_chars < 1:
        raise ValueError("max_text_chars must be a positive integer")

    suffix = Path(filename).suffix.casefold()
    if suffix in {".docm", ".dotm", ".xlsm", ".xlam", ".pptm", ".ppsm", ".potm"}:
        raise DocumentExtractionError("document_macro_format_rejected")
    extractors = {
        ".txt": _extract_text,
        ".md": _extract_text,
        ".markdown": _extract_text,
        ".pdf": _extract_pdf,
        ".docx": _extract_docx,
    }
    extractor = extractors.get(suffix)
    if extractor is None:
        raise DocumentExtractionError("document_format_unsupported")
    text = extractor(data)
    text = "\n".join(line.rstrip() for line in text.replace("\x00", "").splitlines()).strip()
    if not text:
        raise DocumentExtractionError("document_text_empty")
    return ExtractedDocument(text[:max_text_chars], suffix[1:], len(text) > max_text_chars)


def _extract_text(data: bytes) -> str:
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError as exc:
        raise DocumentExtractionError("document_text_encoding_unsupported") from exc
    if "\x00" in text:
        raise DocumentExtractionError("document_binary_content_rejected")
    return text


def _extract_pdf(data: bytes) -> str:
    if not data.startswith(b"%PDF-"):
        raise DocumentExtractionError("document_pdf_signature_invalid")
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise DocumentExtractionError("document_pdf_dependency_missing:pypdf") from exc
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            raise DocumentExtractionError("document_pdf_encrypted")
        if len(reader.pages) > MAX_PDF_PAGES:
            raise DocumentExtractionError("document_pdf_page_limit_exceeded")
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    except DocumentExtractionError:
        raise
    except Exception as exc:
        raise DocumentExtractionError("document_pdf_parse_failed") from exc


def _extract_docx(data: bytes) -> str:
    if not zipfile.is_zipfile(io.BytesIO(data)):
        raise DocumentExtractionError("document_docx_package_invalid")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > MAX_DOCX_MEMBERS:
                raise DocumentExtractionError("document_docx_member_limit_exceeded")
            expanded = sum(item.file_size for item in members)
            if expanded > MAX_DOCX_EXPANDED_BYTES:
                raise DocumentExtractionError("document_docx_expanded_size_exceeded")
            if any(item.filename.casefold().endswith("vbaproject.bin") for item in members):
                raise DocumentExtractionError("document_macro_content_rejected")
            names = {item.filename for item in members}
            if "[Content_Types].xml" not in names or "word/document.xml" not in names:
                raise DocumentExtractionError("document_archive_format_rejected")
            xml = archive.read("word/document.xml")
        root = ET.fromstring(xml)
    except DocumentExtractionError:
        raise
    except (OSError, zipfile.BadZipFile, KeyError, ET.ParseError) as exc:
        raise DocumentExtractionError("document_docx_parse_failed") from exc
    namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    paragraphs: list[str] = []
    for paragraph in root.iter(f"{namespace}p"):
        value = "".join(node.text or "" for node in paragraph.iter() if node.tag in {f"{namespace}t", f"{namespace}delText"})
        if value:
            paragraphs.append(value)
    return "\n".join(paragraphs)


__all__ = ["DocumentExtractionError", "ExtractedDocument", "extract_document"]
