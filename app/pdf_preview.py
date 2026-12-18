from io import BytesIO
from threading import Lock

import pypdfium2 as pdfium

# PDFium does not support simultaneous calls from multiple threads.
PDF_RENDER_LOCK = Lock()


def page_count(content: bytes) -> int:
    try:
        with PDF_RENDER_LOCK:
            document = pdfium.PdfDocument(content)
            try:
                return len(document)
            finally:
                document.close()
    except Exception:
        return 0


def render_page(content: bytes, page_number: int) -> bytes:
    with PDF_RENDER_LOCK:
        document = pdfium.PdfDocument(content)
        try:
            if page_number < 1 or page_number > len(document):
                raise IndexError("PDF page not found")
            page = document[page_number - 1]
            try:
                width, height = page.get_size()
                if width <= 0 or height <= 0:
                    raise ValueError("Invalid page dimensions")
                scale = min(1.6, 1800 / max(width, height))
                bitmap = page.render(scale=scale)
                try:
                    image = bitmap.to_pil()
                    output = BytesIO()
                    image.save(output, format="PNG")
                    return output.getvalue()
                finally:
                    bitmap.close()
            finally:
                page.close()
        finally:
            document.close()
