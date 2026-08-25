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


def extract_txt(file_bytes):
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
        return extract_pdf(file_bytes)
    if ext == "docx":
        return extract_docx(file_bytes)
    if ext in ("xlsx", "xlsm"):
        return extract_xlsx(file_bytes)
    if ext == "pptx":
        return extract_pptx(file_bytes)
    if ext in ("txt", "md", "csv"):
        return extract_txt(file_bytes)
    if ext in ("png", "jpg", "jpeg", "webp", "gif") or (
        mime_type and mime_type.startswith("image/")
    ):
        return extract_image(client, file_bytes, mime_type or f"image/{ext}")

    # Unknown extension — try as plain text before giving up.
    return extract_txt(file_bytes)
  
