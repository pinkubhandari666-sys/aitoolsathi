import asyncio
import io
import json
import os
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

from PIL import Image, ImageOps
import fitz
from pypdf import PdfReader, PdfWriter

from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from starlette.background import BackgroundTask

app = FastAPI(title="AIToolSathi PDF Processing API", version="1.10.1")
origins = [
    x.strip()
    for x in os.getenv(
        "ALLOWED_ORIGINS",
        "https://aitoolsathi.in,https://www.aitoolsathi.in",
    ).split(",")
    if x.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=[
        "Content-Disposition",
        "X-Original-Bytes",
        "X-Compressed-Bytes",
        "X-Target-Reached",
        "X-Image-DPI",
        "X-JPEG-Quality",
        "X-Output-Format",
        "X-Image-Quality",
        "X-Page-Count",
        "X-Render-DPI",
    ],
)

MAX_BYTES = int(os.getenv("MAX_UPLOAD_MB", "250")) * 1024 * 1024
# Keep the small Render free instance from running multiple Ghostscript jobs at once.
COMPRESSION_SEMAPHORE = asyncio.Semaphore(1)
GS = os.getenv("GHOSTSCRIPT_BIN", "gs")

# Profiles are ordered from best visual quality to stronger compression.
# Avoid very low-resolution presets by default; the target-size ladder is
# allowed to descend only to 90 DPI.
PROFILES = {
    # Many scanned PDFs are already only 85-175 DPI. Profiles above their
    # source resolution do not downsample them, so they barely reduce size.
    # These ladders step down gradually while keeping text reasonably legible.
    "normal": [(140, 92), (120, 90), (110, 88), (100, 85), (90, 82)],
    # High mode now tries finer, higher-resolution settings first. This gives
    # PDFs that previously landed well below the target (for example ~692 KB
    # against an 800 KB target) a chance to use more pixels while still meeting
    # the requested limit. The existing safer ladder remains as fallback.
    "high": [
        (220, 98), (210, 98), (200, 97), (190, 97),
        (180, 96), (170, 96), (160, 95), (150, 94),
        (140, 93), (120, 90), (110, 88), (100, 85), (90, 82)
    ],
}


IMAGE_MAX_BYTES = int(os.getenv("MAX_IMAGE_UPLOAD_MB", "20")) * 1024 * 1024
IMAGE_FORMATS = {"JPEG", "PNG", "WEBP"}
IMAGE_PROFILES = {
    "normal": [92, 88, 84, 80, 76, 72, 68, 64, 60],
    "high": [88, 82, 76, 70, 64, 58, 52, 46, 40],
}

def _image_bytes(image, fmt, quality):
    out = io.BytesIO()
    save_kwargs = {}
    if fmt in ("JPEG", "WEBP"):
        save_kwargs["quality"] = int(quality)
        save_kwargs["optimize"] = True
        if fmt == "JPEG":
            save_kwargs["progressive"] = True
    elif fmt == "PNG":
        save_kwargs["optimize"] = True
        # PNG is lossless; quality does not control its compression ratio.
    image.save(out, format=fmt, **save_kwargs)
    return out.getvalue()

def _prepare_image(raw, output_format, max_width, max_height):
    try:
        image = Image.open(io.BytesIO(raw))
        image.load()
    except Exception as exc:
        raise HTTPException(400, "Invalid or unsupported image file.") from exc
    if image.format not in IMAGE_FORMATS:
        raise HTTPException(400, "Only JPG, JPEG, PNG and WebP images are supported.")
    original_format = image.format
    image = ImageOps.exif_transpose(image)
    fmt = (output_format or "original").strip().lower()
    if fmt == "original":
        fmt = original_format.lower()
    if fmt in ("jpg", "jpeg"):
        fmt = "jpeg"
    if fmt not in ("jpeg", "png", "webp"):
        raise HTTPException(400, "Output format must be original, jpeg, png or webp.")
    pil_fmt = {"jpeg": "JPEG", "png": "PNG", "webp": "WEBP"}[fmt]

    if max_width > 0 or max_height > 0:
        w, h = image.size
        if max_width > 0 and max_height > 0:
            # Fit inside the requested box while preserving aspect ratio.
            scale = min(max_width / w, max_height / h, 1.0)
        elif max_width > 0:
            scale = min(max_width / w, 1.0)
        else:
            scale = min(max_height / h, 1.0)
        if scale < 1:
            image = image.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.LANCZOS)

    if pil_fmt == "JPEG":
        if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
            rgba = image.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.getchannel("A"))
            image = background
        else:
            image = image.convert("RGB")
    elif pil_fmt == "PNG" and image.mode not in ("RGB", "RGBA", "L", "LA", "P"):
        image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
    elif pil_fmt == "WEBP" and image.mode not in ("RGB", "RGBA"):
        image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
    return image, pil_fmt, fmt

async def _compress_image_response(
    file: UploadFile, mode: str, target_kb: int, max_width: int,
    max_height: int, quality: int, output_format: str, force_jpeg: bool
):
    if not file.filename:
        raise HTTPException(400, "Please upload an image file.")
    raw = await file.read(IMAGE_MAX_BYTES + 1)
    if not raw or len(raw) > IMAGE_MAX_BYTES:
        raise HTTPException(
            413 if len(raw) > IMAGE_MAX_BYTES else 400,
            f"Image must be non-empty and under {IMAGE_MAX_BYTES // (1024 * 1024)} MB."
        )
    if mode not in IMAGE_PROFILES:
        raise HTTPException(400, "Mode must be normal or high.")
    image, pil_fmt, fmt_name = _prepare_image(
        raw, "jpeg" if force_jpeg else output_format, max_width, max_height
    )
    if quality < 0 or quality > 95:
        raise HTTPException(400, "Quality must be between 0 and 95.")
    target_bytes = target_kb * 1024 if target_kb > 0 else 0
    qualities = [quality] if quality > 0 else IMAGE_PROFILES[mode]
    candidates = []
    for q in qualities:
        data = _image_bytes(image, pil_fmt, q)
        candidates.append((data, q))
        if target_bytes and len(data) <= target_bytes:
            break
    # For a target-size request, preserve the highest-quality candidate that
    # reaches the target. If none reaches it, return the smallest tested result.
    if target_bytes:
        fitting = [item for item in candidates if len(item[0]) <= target_bytes]
        result, used_q = fitting[0] if fitting else candidates[-1]
        reached = len(result) <= target_bytes
    else:
        result, used_q = candidates[0]
        reached = True

    # Never return a larger file when the source can be preserved unchanged.
    if len(result) >= len(raw) and not (max_width or max_height) and not force_jpeg:
        result = raw
        fmt_name = (Image.open(io.BytesIO(raw)).format or pil_fmt).lower()
        reached = (not target_bytes) or len(result) <= target_bytes
    media = {"jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(fmt_name, "application/octet-stream")
    ext = "jpg" if fmt_name == "jpeg" else fmt_name
    headers = {
        "X-Original-Bytes": str(len(raw)),
        "X-Compressed-Bytes": str(len(result)),
        "X-Target-Reached": "true" if reached else "false",
        "X-Output-Format": media,
        "X-Image-Quality": str(used_q),
    }
    return Response(
        content=result, media_type=media, headers=headers
    )

@app.post("/compress-jpeg")
async def compress_jpeg(
    file: UploadFile = File(...),
    mode: str = Form("normal"),
    target_kb: int = Form(0),
    max_width: int = Form(0),
    max_height: int = Form(0),
    quality: int = Form(0),
):
    return await _compress_image_response(
        file, mode, target_kb, max_width, max_height, quality, "jpeg", True
    )

@app.post("/compress-image")
async def compress_image(
    file: UploadFile = File(...),
    mode: str = Form("normal"),
    target_kb: int = Form(0),
    max_width: int = Form(0),
    max_height: int = Form(0),
    quality: int = Form(0),
    output_format: str = Form("original"),
):
    return await _compress_image_response(
        file, mode, target_kb, max_width, max_height, quality, output_format, False
    )





def _check_pdf_bytes(data: bytes, label: str = "PDF"):
    if not data or not data.startswith(b"%PDF-"):
        raise HTTPException(400, f"Invalid {label} file.")
    if len(data) > MAX_BYTES:
        raise HTTPException(413, f"{label} must be no larger than {MAX_BYTES // (1024 * 1024)} MB.")
    return data


@app.post("/merge-pdf")
async def merge_pdf(files: list[UploadFile] = File(...)):
    if len(files) < 2:
        raise HTTPException(400, "Please upload at least two PDF files.")
    writer = PdfWriter()
    total = 0
    try:
        for upload in files:
            data = _check_pdf_bytes(await upload.read(MAX_BYTES + 1), upload.filename or "PDF")
            total += len(data)
            if total > MAX_BYTES:
                raise HTTPException(413, f"Combined PDF uploads must not exceed {MAX_BYTES // (1024 * 1024)} MB.")
            try:
                reader = PdfReader(io.BytesIO(data), strict=False)
                if reader.is_encrypted:
                    raise HTTPException(400, f"{upload.filename or 'A PDF'} is password protected.")
                for page in reader.pages:
                    writer.add_page(page)
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(422, f"Could not read {upload.filename or 'a PDF'}.") from exc
        output = io.BytesIO()
        writer.write(output)
        result = output.getvalue()
        if not result:
            raise HTTPException(422, "Merge produced an empty PDF.")
        return Response(result, media_type="application/pdf", headers={"Content-Disposition": 'attachment; filename="merged.pdf"'})
    finally:
        for upload in files:
            await upload.close()


@app.post("/jpg-to-pdf")
async def jpg_to_pdf(
    files: list[UploadFile] = File(...),
    page_size: str = Form("A4"),
    orientation: str = Form("Auto"),
    dpi: int = Form(300),
):
    if not files:
        raise HTTPException(400, "Please upload at least one image.")
    if page_size not in {"A4", "Letter", "Fit image"}:
        raise HTTPException(400, "Unsupported page size.")
    if orientation not in {"Auto", "Portrait", "Landscape"}:
        raise HTTPException(400, "Unsupported orientation.")
    if dpi < 72 or dpi > 600:
        raise HTTPException(400, "DPI must be between 72 and 600.")
    doc = fitz.open()
    total = 0
    try:
        for upload in files:
            raw = await upload.read(IMAGE_MAX_BYTES + 1)
            total += len(raw)
            if not raw or len(raw) > IMAGE_MAX_BYTES or total > MAX_BYTES:
                raise HTTPException(413, "Each image must be under 20 MB and combined uploads under the PDF upload limit.")
            try:
                image = Image.open(io.BytesIO(raw))
                image.load()
                if image.format not in IMAGE_FORMATS:
                    raise ValueError("unsupported format")
                image = ImageOps.exif_transpose(image)
                if image.mode in ("RGBA", "LA", "P"):
                    rgba = image.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, "white")
                    bg.paste(rgba, mask=rgba.getchannel("A"))
                    image = bg
                else:
                    image = image.convert("RGB")
                image_io = io.BytesIO()
                image.save(image_io, format="PNG", optimize=True)
                img_data = image_io.getvalue()
            except Exception as exc:
                raise HTTPException(400, f"Unsupported or invalid image: {upload.filename or 'upload'}.") from exc
            iw, ih = image.size
            if page_size == "Fit image":
                pw, ph = iw * 72 / dpi, ih * 72 / dpi
            elif page_size == "Letter":
                pw, ph = 612, 792
            else:
                pw, ph = 595.276, 841.89
            landscape = orientation == "Landscape" or (orientation == "Auto" and iw > ih)
            if landscape and ph > pw:
                pw, ph = ph, pw
            elif orientation == "Portrait" and pw > ph:
                pw, ph = ph, pw
            page = doc.new_page(width=pw, height=ph)
            scale = min(pw / iw, ph / ih)
            w, h = iw * scale, ih * scale
            rect = fitz.Rect((pw-w)/2, (ph-h)/2, (pw+w)/2, (ph+h)/2)
            page.insert_image(rect, stream=img_data, keep_proportion=True)
        result = doc.tobytes(garbage=4, deflate=True)
        return Response(result, media_type="application/pdf", headers={"Content-Disposition": 'attachment; filename="images.pdf"', "X-Page-Count": str(len(files))})
    finally:
        doc.close()
        for upload in files:
            await upload.close()


@app.post("/pdf-to-jpg")
async def pdf_to_jpg(
    file: UploadFile = File(...),
    dpi: int = Form(200),
    quality: int = Form(95),
):
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(400, "Please upload a PDF file.")
    if dpi < 72 or dpi > 600:
        raise HTTPException(400, "DPI must be between 72 and 600.")
    if quality < 50 or quality > 100:
        raise HTTPException(400, "JPEG quality must be between 50 and 100.")
    raw = await file.read(MAX_BYTES + 1)
    await file.close()
    _check_pdf_bytes(raw)
    try:
        pdf = fitz.open(stream=raw, filetype="pdf")
        if pdf.needs_pass:
            pdf.close()
            raise HTTPException(400, "This PDF is password protected.")
        if pdf.page_count > 500:
            pdf.close()
            raise HTTPException(413, "PDF has too many pages (maximum 500).")
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            scale = dpi / 72.0
            for index, page in enumerate(pdf, start=1):
                pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False, colorspace=fitz.csRGB)
                jpg = pix.tobytes("jpeg", jpg_quality=quality)
                archive.writestr(f"page-{index}.jpg", jpg)
        page_count = pdf.page_count
        pdf.close()
        return Response(output.getvalue(), media_type="application/zip", headers={"Content-Disposition": 'attachment; filename="pdf-pages.zip"', "X-Page-Count": str(page_count), "X-Render-DPI": str(dpi)})
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, "Could not convert this PDF to JPG.") from exc




@app.post("/rearrange-pdf")
async def rearrange_pdf(
    files: list[UploadFile] = File(...),
    order: str = Form(...),
):
    """Reorder/rotate selected source pages without rasterizing their contents."""
    try:
        try:
            sequence = json.loads(order)
        except Exception as exc:
            raise HTTPException(400, "Invalid page order data.") from exc
        if not isinstance(sequence, list) or not sequence:
            raise HTTPException(400, "Please provide at least one page.")
        if len(sequence) > 1000:
            raise HTTPException(413, "A maximum of 1000 output pages is supported.")

        source_docs = []
        total = 0
        try:
            for upload in files:
                raw = await upload.read(MAX_BYTES + 1)
                total += len(raw)
                _check_pdf_bytes(raw, upload.filename or "PDF")
                if total > MAX_BYTES:
                    raise HTTPException(413, f"Combined PDF uploads must not exceed {MAX_BYTES // (1024 * 1024)} MB.")
                try:
                    doc = fitz.open(stream=raw, filetype="pdf")
                    if doc.needs_pass:
                        doc.close()
                        raise HTTPException(400, f"{upload.filename or 'A PDF'} is password protected.")
                    source_docs.append(doc)
                except HTTPException:
                    raise
                except Exception as exc:
                    raise HTTPException(422, f"Could not read {upload.filename or 'a PDF'}.") from exc

            output = fitz.open()
            try:
                for entry in sequence:
                    if not isinstance(entry, dict):
                        raise HTTPException(400, "Invalid page entry.")
                    file_index = entry.get("file_index")
                    page_number = entry.get("page")
                    rotation = entry.get("rotation", 0)
                    if (not isinstance(file_index, int) or isinstance(file_index, bool)
                        or file_index < 0 or file_index >= len(source_docs)):
                        raise HTTPException(400, "Invalid source PDF reference.")
                    if (not isinstance(page_number, int) or isinstance(page_number, bool)
                        or page_number < 1 or page_number > source_docs[file_index].page_count):
                        raise HTTPException(400, "Invalid source page number.")
                    if not isinstance(rotation, int) or rotation not in (0, 90, 180, 270):
                        raise HTTPException(400, "Page rotation must be 0, 90, 180 or 270 degrees.")
                    source = source_docs[file_index]
                    output.insert_pdf(source, from_page=page_number - 1, to_page=page_number - 1)
                    new_page = output[-1]
                    if rotation:
                        new_page.set_rotation((new_page.rotation + rotation) % 360)
                if output.page_count == 0:
                    raise HTTPException(422, "No pages were selected.")
                result = output.tobytes(garbage=3, deflate=True)
                return Response(
                    result,
                    media_type="application/pdf",
                    headers={
                        "Content-Disposition": 'attachment; filename="rearranged.pdf"',
                        "X-Page-Count": str(output.page_count),
                    },
                )
            finally:
                output.close()
        finally:
            for doc in source_docs:
                doc.close()
    finally:
        for upload in files:
            await upload.close()


@app.post("/pdf-pages")
async def pdf_pages(
    file: UploadFile = File(...),
    operation: str = Form(...),
    pages: str = Form("[]"),
    rotation: int = Form(90),
):
    """Extract, delete or rotate PDF pages without rasterizing page content.

    Page numbers in `pages` are 1-based. An empty list means all pages for
    rotation; extract/delete require an explicit non-empty selection.
    """
    raw = await file.read(MAX_BYTES + 1)
    await file.close()
    _check_pdf_bytes(raw, file.filename or "PDF")
    operation = (operation or "").strip().lower()
    if operation not in {"extract", "split", "delete", "rotate"}:
        raise HTTPException(400, "Unsupported PDF page operation.")
    try:
        try:
            selected = json.loads(pages or "[]")
        except Exception as exc:
            raise HTTPException(400, "Invalid page selection.") from exc
        if not isinstance(selected, list) or any(
            not isinstance(n, int) or isinstance(n, bool) for n in selected
        ):
            raise HTTPException(400, "Page selection must be a list of page numbers.")
        doc = fitz.open(stream=raw, filetype="pdf")
        try:
            if doc.needs_pass:
                raise HTTPException(400, "This PDF is password protected.")
            count = doc.page_count
            if count < 1:
                raise HTTPException(422, "The PDF has no pages.")
            if operation == "rotate":
                if rotation not in (90, 180, 270, -90, -180, -270):
                    raise HTTPException(400, "Rotation must be 90, 180 or 270 degrees.")
                targets = selected or list(range(1, count + 1))
                if not targets or len(set(targets)) != len(targets) or any(n < 1 or n > count for n in targets):
                    raise HTTPException(400, "One or more selected page numbers are invalid.")
                for number in targets:
                    page = doc[number - 1]
                    page.set_rotation((page.rotation + rotation) % 360)
                filename = "rotated.pdf"
            else:
                if not selected:
                    if operation == "split":
                        selected = list(range(1, count + 1))
                    else:
                        raise HTTPException(400, "Select at least one page.")
                if len(set(selected)) != len(selected) or any(n < 1 or n > count for n in selected):
                    raise HTTPException(400, "One or more selected page numbers are invalid.")
                selected = sorted(selected)
                if operation == "delete":
                    if len(selected) >= count:
                        raise HTTPException(400, "At least one page must remain in the PDF.")
                    for number in reversed(selected):
                        doc.delete_page(number - 1)
                    filename = "pages-deleted.pdf"
                elif operation == "split":
                    archive_buffer = io.BytesIO()
                    try:
                        with zipfile.ZipFile(archive_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                            for number in selected:
                                one_page = fitz.open()
                                try:
                                    one_page.insert_pdf(doc, from_page=number - 1, to_page=number - 1)
                                    page_bytes = one_page.tobytes(garbage=3, deflate=True)
                                finally:
                                    one_page.close()
                                archive.writestr(f"page-{number:03d}.pdf", page_bytes)
                    except Exception as exc:
                        raise HTTPException(422, "Could not split this PDF into individual pages.") from exc
                    return Response(
                        archive_buffer.getvalue(),
                        media_type="application/zip",
                        headers={
                            "Content-Disposition": 'attachment; filename="split-pdf-pages.zip"',
                            "X-Page-Count": str(len(selected)),
                        },
                    )
                else:
                    output = fitz.open()
                    try:
                        for number in selected:
                            output.insert_pdf(doc, from_page=number - 1, to_page=number - 1)
                        result = output.tobytes(garbage=3, deflate=True)
                    finally:
                        output.close()
                    return Response(
                        result,
                        media_type="application/pdf",
                        headers={
                            "Content-Disposition": 'attachment; filename="extracted-pages.pdf"',
                            "X-Page-Count": str(len(selected)),
                        },
                    )
            result = doc.tobytes(garbage=3, deflate=True)
            return Response(
                result,
                media_type="application/pdf",
                headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "X-Page-Count": str(doc.page_count),
                },
            )
        finally:
            doc.close()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, "Could not process this PDF. Please check that the file is valid and not damaged.") from exc


@app.post("/pdf-editor-export")
async def pdf_editor_export(file: UploadFile = File(...)):
    """Validate and finalize a PDF exported by the browser PDF editor.

    The endpoint preserves the supplied page content; it does not rasterize
    or otherwise recreate pages.
    """
    raw = await file.read(MAX_BYTES + 1)
    await file.close()
    _check_pdf_bytes(raw, file.filename or "Edited PDF")
    try:
        doc = fitz.open(stream=raw, filetype="pdf")
        try:
            if doc.needs_pass:
                raise HTTPException(400, "The edited PDF is password protected and cannot be finalized.")
            if doc.page_count < 1:
                raise HTTPException(422, "The edited PDF has no pages.")
            result = doc.tobytes(garbage=3, deflate=True)
            return Response(
                result,
                media_type="application/pdf",
                headers={
                    "Content-Disposition": 'attachment; filename="edited-pdf.pdf"',
                    "X-Page-Count": str(doc.page_count),
                },
            )
        finally:
            doc.close()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, "Could not finalize the edited PDF.") from exc



@app.get("/")
def root():
    return {
        "service": "AIToolSathi PDF Processing API",
        "status": "ok",
        "engine": "Ghostscript + Pillow + PyMuPDF + pypdf",
        "version": "1.10.1",
        "note": "Quality-first compression; selectable text and vector content are retained where possible.",
    }


@app.get("/health")
def health():
    return {
        "ok": True,
        "engine": "Ghostscript + Pillow + PyMuPDF + pypdf",
        "version": "1.10.1",
        "ghostscript": shutil.which(GS) is not None,
        "pillow": True,
        "pymupdf": True,
        "pypdf": True,
    }


@app.post("/compress")
async def compress_pdf(
    file: UploadFile = File(...),
    mode: str = Form("normal"),
    target_kb: int = Form(0),
):
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(400, "Please upload a PDF file.")
    if mode not in PROFILES:
        raise HTTPException(400, "Mode must be normal or high.")
    if target_kb < 0:
        raise HTTPException(400, "Target size cannot be negative.")
    if not shutil.which(GS):
        raise HTTPException(503, "Ghostscript is not installed on this service.")

    # Serialize large PDF uploads as well as compression. Stream to disk so a
    # 250 MB upload does not require a second 250 MB in-memory byte buffer.
    work = Path(tempfile.mkdtemp(prefix="ats-pdf-"))
    src = work / "input.pdf"
    outputs = []
    target_bytes = target_kb * 1024 if target_kb > 0 else 0
    source_size = 0
    try:
        async with COMPRESSION_SEMAPHORE:
            with src.open("wb") as destination:
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    source_size += len(chunk)
                    if source_size > MAX_BYTES:
                        raise HTTPException(
                            413,
                            f"PDF must be non-empty and no larger than {MAX_BYTES // (1024 * 1024)} MB.",
                        )
                    destination.write(chunk)
            if source_size == 0:
                raise HTTPException(400, "Please upload a non-empty PDF file.")
            with src.open("rb") as source:
                if source.read(5) != b"%PDF-":
                    raise HTTPException(400, "Invalid PDF file.")

            for idx, (dpi, jpeg_quality) in enumerate(PROFILES[mode]):
                out = work / f"output-{idx}.pdf"
                cmd = [
                    GS, "-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.5",
                    "-dNOPAUSE", "-dBATCH", "-dSAFER", "-dQUIET",
                    "-dDetectDuplicateImages=true", "-dCompressFonts=true",
                    "-dSubsetFonts=true", "-dAutoRotatePages=/None",
                    "-dPDFSETTINGS=/default", "-dDownsampleColorImages=true",
                    "-dColorImageDownsampleType=/Bicubic",
                    f"-dColorImageResolution={dpi}", "-dColorImageFilter=/DCTEncode",
                    "-dAutoFilterColorImages=false", "-dDownsampleGrayImages=true",
                    "-dGrayImageDownsampleType=/Bicubic",
                    f"-dGrayImageResolution={dpi}", "-dGrayImageFilter=/DCTEncode",
                    "-dAutoFilterGrayImages=false", f"-dJPEGQ={jpeg_quality}",
                    "-dDownsampleMonoImages=true", "-dMonoImageDownsampleType=/Subsample",
                    "-dMonoImageResolution=300", f"-sOutputFile={out}", str(src),
                ]
                try:
                    run = await asyncio.to_thread(
                        subprocess.run, cmd, capture_output=True, text=True, timeout=180
                    )
                except subprocess.TimeoutExpired:
                    continue
                if run.returncode == 0 and out.exists() and out.stat().st_size > 0:
                    outputs.append({"path": out, "dpi": dpi, "quality": jpeg_quality})
                    if target_bytes and out.stat().st_size <= target_bytes:
                        break
                    if not target_bytes:
                        break

            if not outputs:
                raise HTTPException(422, "Could not optimize this PDF. Original file was not changed.")

            # If no profile reaches the requested target, return the smallest
            # successfully generated candidate (the last profile tested), not
            # the first/largest candidate. If a profile reaches the target, the
            # loop stops there and outputs[-1] is that highest-quality fit.
            candidate_info = outputs[-1]
            candidate = candidate_info["path"]
            if candidate.stat().st_size >= source_size:
                best = src
                used_dpi = 0
                used_quality = 0
            else:
                best = candidate
                used_dpi = candidate_info["dpi"]
                used_quality = candidate_info["quality"]

            size = best.stat().st_size
            reached = (not target_bytes) or size <= target_bytes
            return FileResponse(
                best, media_type="application/pdf", filename="compressed.pdf",
                headers={
                    "X-Original-Bytes": str(source_size),
                    "X-Compressed-Bytes": str(size),
                    "X-Target-Reached": "true" if reached else "false",
                    "X-Image-DPI": str(used_dpi),
                    "X-JPEG-Quality": str(used_quality),
                },
                background=BackgroundTask(shutil.rmtree, work, ignore_errors=True),
            )
    except HTTPException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(work, ignore_errors=True)
        raise HTTPException(500, "PDF compression failed. Please try another PDF.") from exc
    finally:
        await file.close()
