from __future__ import annotations

import os
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pymupdf as fitz
import pytest
from PyQt6.QtGui import QPageRanges, QPageSize, QPainter
from PyQt6.QtPrintSupport import QPrinter
from PyQt6.QtWidgets import QApplication

from pycroppdf.printing import _ordered_page_numbers, _with_cups_option, iter_print_pages

COLOURS = {
    "red": (1.0, 0.0, 0.0),
    "green": (0.0, 1.0, 0.0),
    "blue": (0.0, 0.0, 1.0),
    "yellow": (1.0, 1.0, 0.0),
    "magenta": (1.0, 0.0, 1.0),
}
RGB_COLOURS = {
    "red": (255, 0, 0),
    "green": (0, 255, 0),
    "blue": (0, 0, 255),
    "yellow": (255, 255, 0),
    "magenta": (255, 0, 255),
}


@pytest.fixture(scope="module", autouse=True)
def application():
    app = QApplication.instance() or QApplication([])
    yield app


def _pdf_printer(
    path,
    *,
    resolution=150,
    ranges=None,
    page_order=None,
    copies=1,
):
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(path))
    printer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    printer.setResolution(resolution)
    printer.setCopyCount(copies)
    if ranges is not None:
        printer.setPageRanges(ranges)
    if page_order is not None:
        printer.setPageOrder(page_order)
    return printer


def _single_image(document, page):
    images = page.get_images(full=True)
    assert len(images) == 1
    rects = page.get_image_rects(images[0][0])
    assert len(rects) == 1
    return fitz.Pixmap(document, images[0][0]), fitz.Rect(rects[0])


def _nearest_colour(pixel):
    red, green, blue = pixel[:3]
    return min(
        RGB_COLOURS,
        key=lambda name: (
            (red - RGB_COLOURS[name][0]) ** 2
            + (green - RGB_COLOURS[name][1]) ** 2
            + (blue - RGB_COLOURS[name][2]) ** 2
        ),
    )


def _corner(image, horizontal, vertical):
    x = int((0.12 if horizontal == "left" else 0.88) * (image.width - 1))
    y = int((0.12 if vertical == "top" else 0.88) * (image.height - 1))
    return _nearest_colour(image.pixel(x, y))


def _visual_rect(page, pdf_rect):
    crop = page.cropbox
    local = fitz.Rect(
        pdf_rect.x0 - crop.x0,
        pdf_rect.y0 - crop.y0,
        pdf_rect.x1 - crop.x0,
        pdf_rect.y1 - crop.y0,
    )
    return local * page.rotation_matrix


def test_pdf_page_range_order_and_copies(tmp_path):
    with fitz.open() as document:
        for colour in ("red", "green", "blue", "yellow", "magenta"):
            page = document.new_page(width=200, height=300)
            page.draw_rect(page.rect, color=None, fill=COLOURS[colour])

        ranges = QPageRanges()
        ranges.addRange(2, 3)
        ranges.addPage(5)
        printer = _pdf_printer(
            tmp_path / "range.pdf",
            ranges=ranges,
            page_order=QPrinter.PageOrder.LastPageFirst,
            copies=2,
        )

        assert list(iter_print_pages(printer, document)) == [(1, 3), (2, 3), (3, 3)]

    with fitz.open(tmp_path / "range.pdf") as output:
        assert output.page_count == 3
        printed = []
        for page in output:
            image, _rect = _single_image(output, page)
            printed.append(_nearest_colour(image.pixel(image.width // 2, image.height // 2)))
        assert printed == ["magenta", "blue", "green"]


def test_pdf_centres_small_page_without_enlarging(tmp_path):
    with fitz.open() as document:
        page = document.new_page(width=200, height=300)
        page.draw_rect(fitz.Rect(0, 0, 40, 60), color=None, fill=COLOURS["red"])
        printer = _pdf_printer(tmp_path / "small.pdf")

        assert list(iter_print_pages(printer, document)) == [(1, 1)]
        printable = printer.pageRect(QPrinter.Unit.Point)

    with fitz.open(tmp_path / "small.pdf") as output:
        image, rect = _single_image(output, output[0])

        assert image.width == pytest.approx(200 * 150 / 72, abs=2)
        assert image.height == pytest.approx(300 * 150 / 72, abs=2)
        assert rect.width == pytest.approx(200, abs=0.5)
        assert rect.height == pytest.approx(300, abs=0.5)
        assert rect.x0 == pytest.approx(printable.center().x() - 100, abs=0.5)
        assert rect.y0 == pytest.approx(printable.center().y() - 150, abs=0.5)
        assert printable.left() <= rect.x0
        assert printable.top() <= rect.y0
        assert rect.x1 <= printable.right()
        assert rect.y1 <= printable.bottom()


@pytest.mark.parametrize("rotation", (0, 90, 180, 270))
def test_pdf_honours_cropbox_and_rotation(tmp_path, rotation):
    marks = {
        "red": fitz.Rect(60, 70, 100, 110),
        "green": fitz.Rect(200, 70, 240, 110),
        "blue": fitz.Rect(60, 290, 100, 330),
        "yellow": fitz.Rect(200, 290, 240, 330),
    }
    with fitz.open() as document:
        page = document.new_page(width=300, height=400)
        for colour, rect in marks.items():
            page.draw_rect(rect, color=None, fill=COLOURS[colour])
        page.draw_rect(fitz.Rect(10, 10, 40, 40), color=None, fill=COLOURS["magenta"])
        page.set_cropbox(fitz.Rect(50, 60, 250, 340))
        page.set_rotation(rotation)
        visible = fitz.Rect(page.rect)

        expected = {}
        for colour, rect in marks.items():
            centre = _visual_rect(page, rect)
            horizontal = "left" if (centre.x0 + centre.x1) / 2 < visible.width / 2 else "right"
            vertical = "top" if (centre.y0 + centre.y1) / 2 < visible.height / 2 else "bottom"
            expected[(horizontal, vertical)] = colour

        printer = _pdf_printer(tmp_path / f"rotated-{rotation}.pdf")
        assert list(iter_print_pages(printer, document)) == [(1, 1)]

    with fitz.open(tmp_path / f"rotated-{rotation}.pdf") as output:
        image, rect = _single_image(output, output[0])

        assert rect.width == pytest.approx(visible.width, abs=0.5)
        assert rect.height == pytest.approx(visible.height, abs=0.5)
        for (horizontal, vertical), colour in expected.items():
            assert _corner(image, horizontal, vertical) == colour


def test_pdf_shrinks_oversized_page_to_the_printable_area(tmp_path):
    with fitz.open() as document:
        page = document.new_page(width=1000, height=1400)
        page.draw_rect(page.rect, color=None, fill=COLOURS["red"])
        printer = _pdf_printer(tmp_path / "large.pdf")

        assert list(iter_print_pages(printer, document)) == [(1, 1)]
        printable = printer.pageRect(QPrinter.Unit.Point)
        device_pixel = 72 / printer.resolution()

    with fitz.open(tmp_path / "large.pdf") as output:
        image, rect = _single_image(output, output[0])

        assert rect.width == pytest.approx(printable.width(), abs=1)
        assert rect.height == pytest.approx(printable.width() * 1.4, abs=1)
        assert (rect.x0 + rect.x1) / 2 == pytest.approx(printable.center().x(), abs=0.5)
        assert (rect.y0 + rect.y1) / 2 == pytest.approx(printable.center().y(), abs=0.5)
        # Qt rounds the printable area independently in points and device pixels.
        assert printable.left() - device_pixel <= rect.x0
        assert printable.top() - device_pixel <= rect.y0
        assert rect.x1 <= printable.right() + device_pixel
        assert rect.y1 <= printable.bottom() + device_pixel
        assert image.width <= rect.width * 150 / 72 + 1


def test_page_selection_is_clipped_and_rejects_no_matches(tmp_path):
    with fitz.open() as document:
        for _ in range(3):
            document.new_page(width=200, height=300)

        clipped = QPageRanges()
        clipped.addRange(2, 10)
        printer = _pdf_printer(tmp_path / "clipped.pdf", ranges=clipped)
        assert list(iter_print_pages(printer, document)) == [(1, 2), (2, 2)]

        missing = QPageRanges()
        missing.addPage(9)
        printer = _pdf_printer(tmp_path / "missing.pdf", ranges=missing)
        with pytest.raises(RuntimeError, match="does not include any"):
            next(iter_print_pages(printer, document))

    with fitz.open(tmp_path / "clipped.pdf") as output:
        assert output.page_count == 2


def test_final_progress_waits_for_a_successful_painter_end(tmp_path):
    with fitz.open() as document:
        document.new_page(width=200, height=300)
        document.new_page(width=200, height=300)
        printer = _pdf_printer(tmp_path / "failed-end.pdf")
        iterator = iter_print_pages(printer, document)

        with patch.object(QPainter, "end", return_value=False):
            assert next(iterator) == (1, 2)
            with pytest.raises(RuntimeError, match="failed to finish"):
                next(iterator)


def test_cups_output_order_replaces_only_the_outputorder_pair():
    options = ["page-ranges", "2-4", "outputorder", "normal", "media", "iso_a4_210x297mm"]

    assert _with_cups_option(options, "outputorder", "reverse") == [
        "page-ranges",
        "2-4",
        "media",
        "iso_a4_210x297mm",
        "outputorder",
        "reverse",
    ]


@pytest.mark.parametrize(
    ("cups_options", "expected"),
    [
        (["page-ranges", "2-3,5"], [1, 2, 3, 4, 5]),
        (["page-ranges", ""], [2, 3, 5]),
        (["media", "iso_a4_210x297mm"], [2, 3, 5]),
    ],
)
def test_native_cups_only_filters_locally_without_a_server_range(cups_options, expected):
    printer = Mock(spec=QPrinter)
    printer.outputFormat.return_value = QPrinter.OutputFormat.NativeFormat
    printer.pageOrder.return_value = QPrinter.PageOrder.FirstPageFirst
    printer.pageRanges.return_value = QPageRanges.fromString("2-3,5")
    printer.printEngine.return_value.property.return_value = cups_options

    with patch("pycroppdf.printing.sys.platform", "linux"):
        assert _ordered_page_numbers(printer, page_count=5) == expected
