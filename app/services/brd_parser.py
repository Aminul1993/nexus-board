"""Text extraction for uploaded Business Requirements Documents (.pdf, .docx, .txt)."""

import io
import re
from pathlib import PurePath

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".txt"}


class BRDParseError(ValueError):
    """Raised with a user-facing message when a document cannot be read."""


def _normalise(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _extract_pdf(data: bytes) -> str:
    import pymupdf

    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:  # PyMuPDF raises several internal types for corrupt files
        raise BRDParseError("The PDF could not be opened. Is the file corrupt?") from exc
    with doc:
        if doc.needs_pass:
            raise BRDParseError("The PDF is password-protected. Upload an unlocked copy.")
        return "\n\n".join(page.get_text("text") for page in doc)


def _extract_docx(data: bytes) -> str:
    from docx import Document as DocxDocument

    try:
        document = DocxDocument(io.BytesIO(data))
    except Exception as exc:  # python-docx raises zipfile/KeyError/ValueError on bad input
        raise BRDParseError("The Word document could not be opened. Is it a valid .docx?") from exc

    parts = [p.text for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def _extract_txt(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-16"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def extension_of(filename: str) -> str:
    return PurePath(filename or "").suffix.lower()


def extract_text(filename: str, data: bytes) -> str:
    """Return normalised plain text, or raise BRDParseError with a readable reason."""
    ext = extension_of(filename)
    if ext not in ALLOWED_EXTENSIONS:
        raise BRDParseError("Unsupported file type. Upload a .pdf, .docx or .txt file.")
    if not data:
        raise BRDParseError("The uploaded file is empty.")

    if ext == ".pdf":
        text = _extract_pdf(data)
    elif ext == ".docx":
        text = _extract_docx(data)
    else:
        text = _extract_txt(data)

    text = _normalise(text)
    if len(text) < 20:
        raise BRDParseError(
            "No readable text was found. Scanned PDFs need OCR before they can be uploaded."
        )
    return text
