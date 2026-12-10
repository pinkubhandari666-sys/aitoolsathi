import io, json, os
import fitz
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response

app = FastAPI(title="AIToolSathi PDF Editor Backend Demo", version="0.1.4")
origins = [x.strip() for x in os.getenv("ALLOWED_ORIGINS", "https://aitoolsathi.in,https://www.aitoolsathi.in").split(",") if x.strip()]
app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=False,
                   allow_methods=["GET", "POST", "OPTIONS"], allow_headers=["*"],
                   expose_headers=["Content-Disposition", "X-Page-Count", "X-Input-Page-Count", "X-Deleted-Pages", "X-Deleted-Page-Count", "X-Original-Bytes", "X-Output-Bytes"])
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "50"))
MAX_BYTES = MAX_UPLOAD_MB * 1024 * 1024


def validate_pdf(data: bytes, label="PDF"):
    if not data:
        raise HTTPException(400, f"{label} is empty.")
    if len(data) > MAX_BYTES:
        raise HTTPException(413, f"{label} exceeds the {MAX_UPLOAD_MB} MB demo limit.")
    if not data.startswith(b"%PDF-"):
        raise HTTPException(400, f"{label} is not a valid PDF file.")
    return data


def parse_page_selection(value: str):
    """Accept Swagger form values like [1], [1,2], 1, or 1,2."""
    raw = (value or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        # Friendly fallback for a plain comma-separated form value.
        cleaned = raw.strip().strip("[]")
        try:
            parsed = [part.strip() for part in cleaned.split(",") if part.strip()]
        except Exception as exc:
            raise HTTPException(400, "Pages must be entered as [1], [1,2], or 1,2.") from exc
    if not isinstance(parsed, list):
        parsed = [parsed]
    normalized = []
    for item in parsed:
        if isinstance(item, bool):
            raise HTTPException(400, "Page numbers must be whole numbers starting from 1.")
        if isinstance(item, int):
            number = item
        elif isinstance(item, str) and item.strip().isdigit():
            number = int(item.strip())
        else:
            raise HTTPException(400, "Pages must contain only whole-number page values, e.g. [1,2].")
        normalized.append(number)
    return normalized


@app.get("/")
def root():
    return {"service": "AIToolSathi PDF Editor Backend Demo", "status": "ok", "version": "0.1.4",
            "scope": ["PDF validation/export", "extract pages", "delete pages", "rotate pages"]}


@app.get("/health")
def health():
    return {"status": "ok", "pymupdf": fitz.VersionBind, "max_upload_mb": MAX_UPLOAD_MB,
            "endpoints": ["/pdf-editor-export", "/pdf-pages"]}


@app.post("/pdf-editor-export")
async def pdf_editor_export(file: UploadFile = File(...)):
    raw = validate_pdf(await file.read(MAX_BYTES + 1), file.filename or "Edited PDF")
    try:
        doc = fitz.open(stream=raw, filetype="pdf")
        try:
            if doc.needs_pass:
                raise HTTPException(400, "Password-protected PDFs are not supported by this demo.")
            if doc.page_count < 1:
                raise HTTPException(422, "The PDF has no pages.")
            # Save a structurally cleaned copy without rendering pages to images.
            result = doc.tobytes(garbage=3, deflate=True)
            return Response(result, media_type="application/pdf", headers={
                "Content-Disposition": 'attachment; filename="edited-pdf.pdf"',
                "X-Page-Count": str(doc.page_count), "X-Original-Bytes": str(len(raw)),
                "X-Output-Bytes": str(len(result))})
        finally:
            doc.close()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, "Could not validate/finalize this PDF. Check that it is a valid, unencrypted PDF.") from exc


@app.post("/pdf-pages")
async def pdf_pages(file: UploadFile = File(...), operation: str = Form(...),
                    pages: str = Form("[]"), rotation: int = Form(90)):
    raw = validate_pdf(await file.read(MAX_BYTES + 1), file.filename or "PDF")
    operation = (operation or "").strip().lower()
    if operation not in {"extract", "delete", "rotate"}:
        raise HTTPException(400, "Supported operations are extract, delete and rotate.")
    selected = parse_page_selection(pages)
    try:
        doc = fitz.open(stream=raw, filetype="pdf")
        try:
            if doc.needs_pass:
                raise HTTPException(400, "Password-protected PDFs are not supported by this demo.")
            count = doc.page_count
            if count < 1:
                raise HTTPException(422, "The PDF has no pages.")
            if operation == "rotate":
                if rotation not in (90, 180, 270, -90, -180, -270):
                    raise HTTPException(400, "Rotation must be 90, 180 or 270 degrees.")
                targets = selected or list(range(1, count + 1))
                if len(set(targets)) != len(targets) or any(n < 1 or n > count for n in targets):
                    raise HTTPException(400, "One or more page numbers are invalid.")
                for n in targets:
                    page = doc[n - 1]
                    page.set_rotation((page.rotation + rotation) % 360)
                name = "rotated.pdf"
            else:
                if not selected:
                    raise HTTPException(400, "Select at least one page.")
                if len(set(selected)) != len(selected) or any(n < 1 or n > count for n in selected):
                    raise HTTPException(400, "One or more page numbers are invalid.")
                selected = sorted(selected)
                if operation == "delete":
                    if len(selected) >= count:
                        raise HTTPException(400, "At least one page must remain.")
                    # Delete pages in descending index order so earlier page
                    # indexes never shift before they are processed.
                    # PyMuPDF page indexes are zero-based; API page numbers are 1-based.
                    for page_number in sorted(selected, reverse=True):
                        doc.delete_page(page_number - 1)
                    result = doc.tobytes(garbage=4, deflate=True)
                    name = "pages-deleted.pdf"
                else:
                    output = fitz.open()
                    try:
                        for n in selected:
                            output.insert_pdf(doc, from_page=n - 1, to_page=n - 1)
                        result = output.tobytes(garbage=3, deflate=True)
                    finally:
                        output.close()
                    name = "extracted-pages.pdf"
            if operation == "rotate":
                result = doc.tobytes(garbage=3, deflate=True)
            with fitz.open(stream=result, filetype="pdf") as output_check:
                output_page_count = output_check.page_count
            expected_page_count = (count - len(selected)) if operation == "delete" else (len(selected) if operation == "extract" else count)
            if output_page_count != expected_page_count:
                raise HTTPException(500, f"PDF page-count verification failed: expected {expected_page_count}, got {output_page_count}.")
            headers = {
                "Content-Disposition": f'attachment; filename="{name}"',
                "X-Page-Count": str(output_page_count),
                "X-Input-Page-Count": str(count),
            }
            if operation == "delete":
                # X-Deleted-Pages lists the 1-based page numbers removed;
                # X-Deleted-Page-Count is the number of removed pages.
                headers["X-Deleted-Pages"] = ",".join(str(n) for n in selected)
                headers["X-Deleted-Page-Count"] = str(len(selected))
            return Response(result, media_type="application/pdf", headers=headers)
        finally:
            doc.close()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, "Could not process this PDF. Check that the PDF is valid and not damaged.") from exc
