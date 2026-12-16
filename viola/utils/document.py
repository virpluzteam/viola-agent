"""Document text extraction utilities for viola."""

import mimetypes
import threading
from pathlib import Path

from loguru import logger

from viola.utils.helpers import detect_audio_mime, detect_image_mime

AUDIO_SUFFIX_MIME: dict[str, str] = {
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".oga": "audio/ogg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".mpeg": "audio/mpeg",
    ".mpga": "audio/mpeg",
    ".wav": "audio/wav",
    ".wave": "audio/wav",
    ".webm": "audio/webm",
    ".amr": "audio/amr",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
}


# Supported file extensions for text extraction
SUPPORTED_EXTENSIONS: set[str] = {
    # Document formats
    ".pdf",
    ".docx",
    ".xlsx",
    ".pptx",
    # Text formats
    ".txt",
    ".md",
    ".csv",
    ".json",
    ".xml",
    ".html",
    ".htm",
    ".log",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    # Image formats (for future OCR support)
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
}

_MAX_TEXT_LENGTH = 200_000


def detect_media_mime(path_str: str | Path) -> str | None:
    """Return a MIME type from magic bytes and/or filename, or None if unreadable."""
    p = Path(path_str)
    if not p.is_file():
        return None
    try:
        with open(p, "rb") as f:
            header = f.read(16)
    except OSError:
        return None
    image = detect_image_mime(header)
    if image:
        return image
    audio = detect_audio_mime(header)
    if audio:
        return audio
    guessed = mimetypes.guess_type(str(path_str))[0]
    if guessed in {"application/ogg", "video/ogg"}:
        return "audio/ogg"
    if guessed:
        return guessed
    return AUDIO_SUFFIX_MIME.get(p.suffix.lower())


def is_audio_media(path_str: str | Path) -> bool:
    """True when *path_str* is an audio attachment (magic bytes, MIME, or suffix)."""
    mime = detect_media_mime(path_str)
    if mime and mime.startswith("audio/"):
        return True
    return Path(path_str).suffix.lower() in AUDIO_SUFFIX_MIME


def extract_text(path: Path) -> str | None:
    """Extract text from a file.

    Args:
        path: Path to the file.

    Returns:
        Extracted text as string, None for unsupported types,
        or error string for failures.
    """
    if not isinstance(path, Path):
        path = Path(path)

    if not path.exists():
        return f"[error: file not found: {path}]"

    ext = path.suffix.lower()

    # Document formats -- each branch lazily imports its parser so that
    # startup does not pay the ~25 MB cost of loading openpyxl /
    # python-docx / python-pptx / pypdf up front (see issue #3422).
    if ext == ".pdf":
        return _extract_pdf(path)
    elif ext == ".docx":
        return _extract_docx(path)
    elif ext == ".xlsx":
        return _extract_xlsx(path)
    elif ext == ".pptx":
        return _extract_pptx(path)
    elif _is_text_extension(ext):
        return _extract_text_file(path)
    elif ext in {".png", ".jpg", ".jpeg", ".gif", ".webp"}:
        # Image files - for future OCR support
        return f"[image: {path.name}]"
    else:
        # Unsupported extension
        return None


def _extract_pdf(path: Path) -> str:
    """Extract text from PDF using pypdf."""
    try:
        from pypdf import PdfReader
    except ImportError:
        return "[error: pypdf not installed]"
    try:
        reader = PdfReader(path)
        pages: list[str] = []
        for i, page in enumerate(reader.pages, 1):
            text = page.extract_text() or ""
            pages.append(f"--- Page {i} ---\n{text}")
        return _truncate("\n\n".join(pages), _MAX_TEXT_LENGTH)
    except Exception as e:
        logger.exception("Failed to extract PDF {}", path)
        return f"[error: failed to extract PDF: {e!s}]"


def _extract_docx(path: Path) -> str:
    """Extract text from DOCX using python-docx."""
    try:
        from docx import Document as DocxDocument
    except ImportError:
        return "[error: python-docx not installed]"
    try:
        doc = DocxDocument(path)
        parts: list[str] = []
        paragraphs: list[str] = [p.text for p in doc.paragraphs if p.text.strip()]
        if paragraphs:
            parts.append("\n\n".join(paragraphs))

        table_text = _extract_docx_tables(doc.tables)
        if table_text:
            parts.append(table_text)

        return _truncate("\n\n".join(parts), _MAX_TEXT_LENGTH)
    except Exception as e:
        logger.exception("Failed to extract DOCX {}", path)
        return f"[error: failed to extract DOCX: {e!s}]"


def _extract_docx_tables(tables) -> str:
    """Extract text from DOCX tables, including nested tables in cells."""
    chunks: list[str] = []
    for table_index, table in enumerate(tables, 1):
        rows: list[str] = []
        for row in table.rows:
            cells: list[str] = []
            for cell in row.cells:
                cell_parts = [p.text.strip() for p in cell.paragraphs if p.text.strip()]
                nested = _extract_docx_tables(cell.tables)
                if nested:
                    cell_parts.append(nested)
                cells.append(" ".join(cell_parts))
            row_text = "\t".join(cells).strip()
            if row_text:
                rows.append(row_text)
        if rows:
            chunks.append(f"--- Table {table_index} ---\n" + "\n".join(rows))
    return "\n\n".join(chunks)


def _extract_xlsx(path: Path) -> str:
    """Extract text from XLSX using openpyxl."""
    try:
        from openpyxl import load_workbook
    except ImportError:
        return "[error: openpyxl not installed]"
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
        try:
            sheets: list[str] = []
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
                rows: list[str] = []
                for row in ws.iter_rows(values_only=True):
                    row_text = "\t".join(str(cell) if cell is not None else "" for cell in row)
                    if row_text.strip():
                        rows.append(row_text)
                if rows:
                    sheets.append(f"--- Sheet: {sheet_name} ---\n" + "\n".join(rows))
            return _truncate("\n\n".join(sheets), _MAX_TEXT_LENGTH)
        finally:
            wb.close()
    except Exception as e:
        logger.exception("Failed to extract XLSX {}", path)
        return f"[error: failed to extract XLSX: {e!s}]"


def _extract_pptx(path: Path) -> str:
    """Extract text from PPTX using python-pptx."""
    try:
        from pptx import Presentation as PptxPresentation
    except ImportError:
        return "[error: python-pptx not installed]"
    try:
        prs = PptxPresentation(path)
        slides: list[str] = []
        for i, slide in enumerate(prs.slides, 1):
            slide_text: list[str] = []
            for shape in slide.shapes:
                _collect_pptx_shape_text(shape, slide_text)
            if slide_text:
                slides.append(f"--- Slide {i} ---\n" + "\n".join(slide_text))
        return _truncate("\n\n".join(slides), _MAX_TEXT_LENGTH)
    except Exception as e:
        logger.exception("Failed to extract PPTX {}", path)
        return f"[error: failed to extract PPTX: {e!s}]"


def _collect_pptx_shape_text(shape, out: list[str]) -> None:
    """Collect text from a PPTX shape, recursing into groups and tables.

    Groups have ``has_text_frame=False`` and must be walked via ``.shapes``;
    tables are GraphicFrame objects whose cell text lives under ``.table``.
    """
    sub_shapes = getattr(shape, "shapes", None)
    if sub_shapes is not None:
        for sub in sub_shapes:
            _collect_pptx_shape_text(sub, out)
        return

    if getattr(shape, "has_table", False):
        for row in shape.table.rows:
            cells = [cell.text.strip() for cell in row.cells]
            line = "\t".join(cell for cell in cells if cell)
            if line:
                out.append(line)
        return

    text = getattr(shape, "text", "")
    if text:
        out.append(text)


def _extract_text_file(path: Path) -> str:
    """Extract text from a plain text file."""
    try:
        # Try UTF-8 first, then latin-1 fallback
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            content = path.read_text(encoding="latin-1")
        return _truncate(content, _MAX_TEXT_LENGTH)
    except Exception as e:
        logger.exception("Failed to read text file {}", path)
        return f"[error: failed to read file: {e!s}]"


def _truncate(text: str, max_length: int) -> str:
    """Truncate text with a suffix indicating truncation."""
    if len(text) <= max_length:
        return text
    return text[:max_length] + f"... (truncated, {len(text)} chars total)"


def _is_text_extension(ext: str) -> bool:
    """Check if extension is a text format."""
    return ext in {
        ".txt",
        ".md",
        ".csv",
        ".json",
        ".xml",
        ".html",
        ".htm",
        ".log",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
    }


# ---------------------------------------------------------------------------
# High-level helper: split media into images + extracted document text
# ---------------------------------------------------------------------------

_MAX_EXTRACT_FILE_SIZE = 50 * 1024 * 1024  # 50 MB

# Longest side of a rendered PDF page. A4 and A3 at 150 DPI fit; a PDF that declares a
# huge page is scaled down instead of exhausting memory.
_MAX_PAGE_IMAGE_SIDE = 2600

# PDFium is not thread-safe, and pdf_to_images runs in worker threads.
_PDFIUM_LOCK = threading.Lock()


def pdf_to_images(
    path: str | Path,
    max_pages: int,
    dpi: int = 150,
    *,
    max_file_size: int = _MAX_EXTRACT_FILE_SIZE,
) -> list[str]:
    """Render the first *max_pages* pages of a PDF as JPEG files next to it.

    Returns the image paths in page order. A file that cannot be rendered is logged and
    yields the pages rendered so far (usually none), so the message is still delivered.
    """
    path = Path(path)
    images: list[str] = []
    if max_pages <= 0:
        return images
    try:
        if path.stat().st_size > max_file_size:
            logger.warning("Skipping oversized PDF for page images: {}", path.name)
            return images

        import pypdfium2 as pdfium

        with _PDFIUM_LOCK, pdfium.PdfDocument(path) as doc:
            doc.init_forms()  # also draw form fields, e.g. a signature field
            for index in range(min(len(doc), max_pages)):
                page = doc[index]
                scale = min(dpi / 72, _MAX_PAGE_IMAGE_SIDE / max(page.get_size()))
                image = page.render(scale=scale).to_pil().convert("RGB")
                target = path.with_name(f"{path.stem}_page{index + 1}.jpg")
                image.save(target, quality=90)
                images.append(str(target))
    except Exception as e:
        logger.warning("Could not render PDF pages of {}: {}", path.name, e)
    return images


def extract_documents(
    text: str,
    media_paths: list[str],
    *,
    max_file_size: int = _MAX_EXTRACT_FILE_SIZE,
    include_local_path: bool = False,
) -> tuple[str, list[str]]:
    """Separate images from documents in *media_paths*.

    Documents (PDF, DOCX, XLSX, PPTX, plain-text, …) have their text
    extracted and appended to *text*.  Only image paths are kept in the
    returned list so that downstream layers only need to handle vision
    blocks.

    Files larger than *max_file_size* bytes are skipped with a warning
    to avoid unbounded memory / CPU usage.

    With *include_local_path*, each ``[File: ...]`` block also says where the
    file is, so the model can pass the path to a tool.
    """
    image_paths: list[str] = []
    doc_texts: list[str] = []

    for path_str in media_paths:
        p = Path(path_str)
        if not p.is_file():
            continue

        try:
            size = p.stat().st_size
        except OSError:
            continue
        if size > max_file_size:
            logger.warning(
                "Skipping oversized file for extraction: {} ({:.1f} MB > {} MB limit)",
                p.name, size / (1024 * 1024), max_file_size // (1024 * 1024),
            )
            continue

        mime = detect_media_mime(path_str)
        if mime and mime.startswith("image/"):
            image_paths.append(path_str)
        elif is_audio_media(path_str):
            doc_texts.append(
                f"[Audio: {p.name}]\n"
                f"Local path (for transcription / tools): {path_str}\n"
                f"MIME: {mime}"
            )
        else:
            extracted = extract_text(p)
            # An empty text file extracts to "" and is reported as an attachment below.
            if extracted:
                path_line = f"Local path: {path_str}\n" if include_local_path else ""
                doc_texts.append(f"[File: {p.name}]\n{path_line}{extracted}")
            else:
                doc_texts.append(
                    f"[Attachment: {p.name}]\n"
                    f"Binary or unsupported extension for text extraction. "
                    f"Local path: {path_str}"
                    + (f"\nDetected MIME: {mime}" if mime else "")
                )

    if doc_texts:
        text = text + "\n\n" + "\n\n".join(doc_texts)

    return text, image_paths
