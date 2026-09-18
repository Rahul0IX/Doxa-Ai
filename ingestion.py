"""
Turns an uploaded file into a list of {content, page_number} text segments,
ready for chunking. Each file type is handled on its own terms:
  - PDFs: per-page text extraction (text-layer PDFs only — scanned/image-only
    PDFs return no pages; see the note in SETUP.md about OCR).
  - docx / xlsx / pptx: parsed with their respective libraries.
  - images: sent to Gemini vision for a detailed description + OCR transcript,
    since there's no "text layer" to extract.
  - txt / csv / md: read directly.
"""
import io
from pypdf import PdfReader
import docx
import openpyxl
from pptx import Presentation


class UnreadableFile(ValueError):
    """Raised when file_bytes' actual content doesn't match what the
    filename/MIME type claim it is. Caught in index.py's upload() and
    turned into a clean 422, instead of either a confusing 500 from a
    parser choking on the wrong bytes, or (for the txt/csv/md fallback,
    which has no parser to choke) silently "succeeding" at decoding
    arbitrary binary junk as garbled text and burning a real embedding
    call on it.
    """


# Enough of each format's magic bytes to distinguish real content from a
# mislabeled/corrupted upload, without pulling in a full type-sniffing
# dependency. PDFs and images have their own fixed signatures; docx/xlsx/
# pptx are all just ZIP archives under the hood, so they share one.
_ZIP_MAGIC = b"PK\x03\x04"
_SIGNATURES = {
    "pdf": (b"%PDF-",),
    "docx": (_ZIP_MAGIC,),
    "xlsx": (_ZIP_MAGIC,),
    "xlsm": (_ZIP_MAGIC,),
    "pptx": (_ZIP_MAGIC,),
    "png": (b"\x89PNG\r\n\x1a\n",),
    "jpg": (b"\xff\xd8\xff",),
    "jpeg": (b"\xff\xd8\xff",),
    "gif": (b"GIF87a", b"GIF89a"),
    "webp": (b"RIFF",),  # full check (RIFF....WEBP) not worth the complexity here
}


def _check_signature(ext, file_bytes):
    sigs = _SIGNATURES.get(ext)
    if sigs and not any(file_bytes.startswith(s) for s in sigs):
        raise UnreadableFile(
            f"This doesn't look like a valid .{ext} file — its content "
            f"doesn't match a .{ext} file's expected format. It may be "
            f"corrupted, renamed, or a different file type."
        )


def extract_pdf(file_bytes):
    reader = PdfReader(io.BytesIO(file_bytes))
    pages = []
    for i, page in enumerate(reader.pages):
        text = (page.extract_text() or "").strip()
        if text:
            pages.append({"content": text, "page_number": i + 1})
    return pages


def extract_docx(file_bytes):
    doc = docx.Document(io.BytesIO(file_bytes))
    parts = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    text = "\n".join(parts)
    return [{"content": text, "page_number": None}] if text else []


def extract_xlsx(file_bytes):
    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
    pages = []
    for sheet in wb.worksheets:
        rows_text = []
        for row in sheet.iter_rows(values_only=True):
            vals = [str(v) for v in row if v is not None]
            if vals:
                rows_text.append(" | ".join(vals))
        if rows_text:
            pages.append({
                "content": f"Sheet: {sheet.title}\n" + "\n".join(rows_text),
                "page_number": None,
            })
    return pages


def extract_pptx(file_bytes):
    prs = Presentation(io.BytesIO(file_bytes))
    pages = []
    for i, slide in enumerate(prs.slides):
        texts = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                for para in shape.text_frame.paragraphs:
                    t = "".join(run.text for run in para.runs)
                    if t.strip():
                        texts.append(t.strip())
        if texts:
            pages.append({"content": "\n".join(texts), "page_number": i + 1})
    return pages


def _looks_like_text(file_bytes, sample=4096):
    """
    Cheap binary sniff for the text path, which has no magic signature to
    check against. A NUL byte never appears in valid UTF-8/UTF-16-decoded
    text, and a high proportion of undecodable bytes means we're about to
    "succeed" at turning binary junk into garbled mojibake — and then spend
    a real embedding call on it. Either is a clear no.
    """
    head = file_bytes[:sample]
    if b"\x00" in head:
        return False
    decoded = head.decode("utf-8", errors="replace")
    if not decoded:
        return False
    replacement_ratio = decoded.count("\ufffd") / len(decoded)
    return replacement_ratio < 0.10


def extract_txt(file_bytes, label="text"):
    if file_bytes and not _looks_like_text(file_bytes):
        raise UnreadableFile(
            f"This doesn't look like a readable {label} file — its content "
            f"appears to be binary. It may be corrupted, renamed, or a file "
            f"type this app doesn't support."
        )
    text = file_bytes.decode("utf-8", errors="ignore")
    return [{"content": text, "page_number": None}] if text.strip() else []


def extract_image(client, file_bytes, mime_type):
    from google.genai import types
    from retry import call_with_retry
    part = types.Part.from_bytes(data=file_bytes, mime_type=mime_type)
    prompt = types.Part.from_text(text=(
        "Describe this image thoroughly and transcribe any visible text "
        "verbatim. This description is the only way a downstream system "
        "will 'see' the image, so be complete and specific."
    ))
    response = call_with_retry(lambda: client.models.generate_content(
        model="gemini-2.5-flash",
        contents=[types.Content(role="user", parts=[part, prompt])],
    ))
    text = (response.text or "").strip()
    return [{"content": text, "page_number": None}] if text else []


def extract_text(client, filename, mime_type, file_bytes):
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""

    if ext == "pdf" or mime_type == "application/pdf":
        _check_signature("pdf", file_bytes)
        return extract_pdf(file_bytes)
    if ext == "docx":
        _check_signature("docx", file_bytes)
        return extract_docx(file_bytes)
    if ext in ("xlsx", "xlsm"):
        _check_signature(ext, file_bytes)
        return extract_xlsx(file_bytes)
    if ext == "pptx":
        _check_signature("pptx", file_bytes)
        return extract_pptx(file_bytes)
    if ext in ("txt", "md", "csv"):
        return extract_txt(file_bytes, label=f".{ext}")
    if ext in ("png", "jpg", "jpeg", "webp", "gif") or (
        mime_type and mime_type.startswith("image/")
    ):
        _check_signature(ext, file_bytes)
        return extract_image(client, file_bytes, mime_type or f"image/{ext}")

    # Unknown extension — try as plain text before giving up, but only if
    # the bytes actually look like text. This is the one path with no magic
    # signature to check, so without the sniff in extract_txt() it would
    # happily decode an arbitrary binary into mojibake and embed it, which
    # is exactly what UnreadableFile exists to prevent.
    return extract_txt(file_bytes)