"""File parsing & document text extraction (.csv, .json, .jsonl, .docx, .pdf, .txt/.md)."""
import csv
import io
import json
import sys
import xml.etree.ElementTree as ET
import zipfile
from email.parser import BytesParser
from email.policy import default as email_default_policy
from pathlib import Path

from app.config import settings

csv.field_size_limit(sys.maxsize)


def extract_uploaded_file(raw_body: bytes, content_type: str, filename: str | None) -> tuple[str, bytes]:
    """Support both standard multipart/form-data (`curl -F file=@...`) and raw file uploads."""
    ct = (content_type or "").lower()
    if ct.startswith("multipart/form-data"):
        header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
        msg = BytesParser(policy=email_default_policy).parsebytes(header + raw_body)
        if msg.is_multipart():
            for part in msg.iter_parts():
                part_name = part.get_filename()
                if part_name or part.get_param("name", header="content-disposition") == "file":
                    return part_name or filename or "upload.csv", part.get_payload(decode=True) or b""
        raise ValueError("no file part found in multipart upload")
    return filename or "", raw_body


def extract_docx_text(data: bytes) -> str:
    """Extract paragraph text from a .docx (ZIP + word/document.xml) using Python stdlib only."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            xml_bytes = zf.read("word/document.xml")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise ValueError(f"invalid .docx file: {exc}") from exc

    root = ET.fromstring(xml_bytes)
    paragraphs: list[str] = []
    for p in root.iter():
        if p.tag.endswith("}p") or p.tag == "p":
            runs = [t.text for t in p.iter() if (t.tag.endswith("}t") or t.tag == "t") and t.text]
            line = "".join(runs).strip()
            if line:
                paragraphs.append(line)
    text = "\n".join(paragraphs).strip()
    if not text:
        raise ValueError(".docx file contains no text")
    return text


def extract_pdf_text(data: bytes) -> str:
    """Extract selectable text from a .pdf using pypdf."""
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ValueError("PDF support requires 'pypdf' (available in Docker Compose)") from exc

    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
    except Exception as exc:
        raise ValueError(f"invalid .pdf file: {exc}") from exc

    text = "\n\n".join(p for p in pages if p).strip()
    if not text:
        raise ValueError("PDF contains no selectable text (scanned image PDFs require OCR)")
    return text


def extract_document_text(data: bytes, filename: str = "", content_type: str = "") -> str:
    """Extract plain text from .docx, .pdf, or UTF-8 text (.txt/.md)."""
    name = filename.lower()
    ct = (content_type or "").lower()
    if name.endswith(".docx") or "wordprocessingml" in ct or data[:4] == b"PK\x03\x04":
        return extract_docx_text(data)
    if name.endswith(".pdf") or "application/pdf" in ct or data[:5] == b"%PDF-":
        return extract_pdf_text(data)
    text = data.decode("utf-8-sig").strip()
    if not text:
        raise ValueError("uploaded document is empty")
    return text


def parse_postings_file(
    data: bytes, filename: str = "", content_type: str = "", limit: int | None = None
) -> list[dict]:
    """Parse .csv, .json, .jsonl, .docx, or .pdf bytes into raw posting dicts."""
    name = filename.lower()
    ct = (content_type or "").lower()

    if (name.endswith((".docx", ".pdf"))
            or "wordprocessingml" in ct
            or "application/pdf" in ct
            or data[:5] == b"%PDF-"
            or data[:4] == b"PK\x03\x04"):
        doc_text = extract_document_text(data, filename=filename, content_type=content_type)
        first_line = doc_text.splitlines()[0].strip() if doc_text else ""
        stem = Path(filename).stem.replace("_", " ").replace("-", " ").strip() if filename else ""
        title = first_line if (0 < len(first_line) <= 120) else (stem or "Uploaded Job Document")
        return [{"title": title, "description": doc_text}]

    text = data.decode("utf-8-sig").strip()
    if not text:
        raise ValueError("uploaded file is empty")

    max_rows = limit or settings.max_batch_size

    if name.endswith(".csv") or "text/csv" in ct:
        rows = []
        for row in csv.DictReader(io.StringIO(text)):
            rows.append(dict(row))
            if len(rows) >= max_rows:
                break
        if not rows:
            raise ValueError("CSV file has no data rows")
        return rows

    if name.endswith(".jsonl") or name.endswith(".ndjson") or "ndjson" in ct or "jsonl" in ct:
        rows = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if not isinstance(obj, dict):
                raise ValueError("each JSONL line must be a JSON object")
            rows.append(obj)
            if len(rows) >= max_rows:
                break
        if not rows:
            raise ValueError("JSONL file has no records")
        return rows

    if text[0] in ("{", "["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and isinstance(parsed.get("postings"), list):
                rows = parsed["postings"]
            elif isinstance(parsed, list):
                rows = parsed
            elif isinstance(parsed, dict):
                rows = [parsed]
            else:
                raise ValueError("JSON must be an object or array of postings")
            return rows[:max_rows]
        except json.JSONDecodeError:
            rows = []
            for line in text.splitlines():
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
                    if len(rows) >= max_rows:
                        break
            if rows:
                return rows
            raise

    rows = []
    for row in csv.DictReader(io.StringIO(text)):
        rows.append(dict(row))
        if len(rows) >= max_rows:
            break
    if not rows:
        raise ValueError("could not parse any postings from file")
    return rows
