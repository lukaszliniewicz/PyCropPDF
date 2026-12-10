"""Bounded, single-page-at-a-time printing through the native QPrinter engine."""

import math
import sys
from collections.abc import Generator
from contextlib import suppress

import pymupdf as fitz
from PyQt6.QtCore import QRectF
from PyQt6.QtGui import QImage, QPainter
from PyQt6.QtPrintSupport import QPrintEngine, QPrinter

MAX_RENDER_DPI = 300.0
MAX_RENDER_PIXELS = 24_000_000
# The Qt 6 CUPS backend's private print-engine property for option pairs.
_CUPS_OPTIONS_KEY_VALUE = 0xFE00


def iter_print_pages(
    printer: QPrinter, document: fitz.Document
) -> Generator[tuple[int, int], None, None]:
    """Print the selected document pages, yielding progress after each page.

    ``printer`` is used exactly as configured by the caller: page size,
    orientation, margins, resolution, copies and page ranges all come from it.
    The document must be open and already cropped; this generator never closes
    it.

    Each yielded value is ``(completed, total)``. The final yield happens only
    after the print engine has successfully ended the job. Closing the
    generator or raising an error aborts the job on a best-effort basis.

    Copies and collation are left to the native print driver. Qt's PDF engine
    ignores both, so PDF output always contains one copy of each selected page.
    When CUPS filters pages server-side, ``total`` counts the pages submitted
    to the driver rather than the pages CUPS may subsequently discard.
    """
    page_count = document.page_count
    if page_count <= 0:
        raise RuntimeError("The document has no pages to print.")

    if not printer.isValid():
        raise RuntimeError("The selected printer is unavailable.")

    ordered_pages = _ordered_page_numbers(printer, page_count)
    total = len(ordered_pages)
    # The painter origin must be the top-left of the printable area, so that
    # centring cannot spill into the printer margins.
    printer.setFullPage(False)

    painter = QPainter()
    if not painter.begin(printer):
        raise RuntimeError("Could not start the print job.")

    finished = False
    try:
        for completed, page_number in enumerate(ordered_pages, start=1):
            if completed > 1 and not printer.newPage():
                raise RuntimeError(f"Could not start print page {completed} of {total}.")
            _paint_page(painter, printer, document, page_number)
            if completed == total:
                if not painter.end() or printer.printerState() in {
                    QPrinter.PrinterState.Aborted,
                    QPrinter.PrinterState.Error,
                }:
                    raise RuntimeError("The print driver failed to finish the print job.")
                finished = True
            yield completed, total
    finally:
        if not finished:
            with suppress(Exception):
                printer.abort()
            if painter.isActive():
                with suppress(Exception):
                    painter.end()


def _ordered_page_numbers(printer: QPrinter, page_count: int) -> list[int]:
    """Return the document page numbers to send to the print engine, in order."""
    native_linux = (
        sys.platform == "linux" and printer.outputFormat() == QPrinter.OutputFormat.NativeFormat
    )
    ranges = printer.pageRanges()
    # Older Qt CUPS dialogs mirror the Pages field into both settings. If CUPS
    # has a range, it needs the original page positions in the submitted stream.
    if ranges.isEmpty() or (native_linux and _cups_has_page_ranges(printer)):
        pages = list(range(1, page_count + 1))
    else:
        pages = [
            page_number for page_number in range(1, page_count + 1) if ranges.contains(page_number)
        ]
        if not pages:
            raise RuntimeError(
                f"The printer's page selection ({ranges.toString()}) does not include any of "
                f"the document's {page_count} pages."
            )

    if len(pages) > 1 and printer.pageOrder() == QPrinter.PageOrder.LastPageFirst:
        if native_linux:
            _reverse_in_cups(printer)
        else:
            pages.reverse()
    return pages


def _cups_has_page_ranges(printer: QPrinter) -> bool:
    engine = printer.printEngine()
    if engine is None:
        return False
    key = QPrintEngine.PrintEnginePropertyKey(_CUPS_OPTIONS_KEY_VALUE)
    options = engine.property(key)
    return isinstance(options, list) and any(
        name.lower() == "page-ranges" and value
        for name, value in zip(options[::2], options[1::2], strict=True)
    )


def _reverse_in_cups(printer: QPrinter) -> None:
    """Reverse after CUPS page filtering so ranges still refer to the right pages."""
    try:
        key = QPrintEngine.PrintEnginePropertyKey(_CUPS_OPTIONS_KEY_VALUE)
        engine = printer.printEngine()
        if engine is None:
            raise ValueError("The print engine is unavailable.")
        options = engine.property(key)
        if not isinstance(options, list):
            raise ValueError("The print engine does not expose CUPS options.")
        updated = _with_cups_option(options, "outputorder", "reverse")
        engine.setProperty(key, updated)
        if engine.property(key) != updated:
            raise ValueError("The print engine did not retain the requested options.")
    except (TypeError, ValueError, RuntimeError) as error:
        raise RuntimeError(
            "CUPS could not set reverse page order. Turn off Reverse and try again."
        ) from error


def _with_cups_option(options: list[str], name: str, value: str) -> list[str]:
    """Replace one CUPS option while keeping every other name/value pair intact."""
    updated: list[str] = []
    for option, option_value in zip(options[::2], options[1::2], strict=True):
        if option.lower() != name:
            updated.extend((option, option_value))
    updated.extend((name, value))
    return updated


def _paint_page(
    painter: QPainter, printer: QPrinter, document: fitz.Document, page_number: int
) -> None:
    """Render one page and centre it on the printer's printable area."""
    page = document.load_page(page_number - 1)
    source = fitz.Rect(page.rect)
    if not all(math.isfinite(value) for value in source) or source.width <= 0 or source.height <= 0:
        raise RuntimeError(f"Page {page_number} has no printable page area.")

    printable_width = float(printer.width())
    printable_height = float(printer.height())
    resolution = float(printer.resolution())
    if printable_width <= 0 or printable_height <= 0:
        raise RuntimeError("The printer did not report a printable page area.")
    if not math.isfinite(resolution) or resolution <= 0:
        raise RuntimeError("The printer did not report a valid resolution.")

    # Points to device pixels. Preserve physical size unless the page does not fit.
    scale = min(resolution / 72, printable_width / source.width, printable_height / source.height)
    target_width, target_height = source.width * scale, source.height * scale

    # Large paper formats must not cause unbounded image allocations.
    pixel_scale = math.sqrt(MAX_RENDER_PIXELS / (source.width * source.height))
    zoom = min(scale, MAX_RENDER_DPI / 72, pixel_scale)
    pixmap = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csRGB, alpha=False)
    image = QImage(
        pixmap.samples, pixmap.width, pixmap.height, pixmap.stride, QImage.Format.Format_RGB888
    ).copy()
    if image.isNull():
        raise RuntimeError(f"Could not allocate the rendered image for page {page_number}.")
    target = QRectF(
        (printable_width - target_width) / 2.0,
        (printable_height - target_height) / 2.0,
        target_width,
        target_height,
    )
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    painter.drawImage(target, image)
