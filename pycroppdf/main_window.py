import logging
import os
from contextlib import suppress
from typing import Any

import pymupdf as fitz
from PyQt6.QtCore import QEvent, QRectF, QSignalBlocker, Qt, QThreadPool, QTimer
from PyQt6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QIcon,
    QImage,
    QKeySequence,
    QPainter,
    QPixmap,
    QTransform,
)
from PyQt6.QtPrintSupport import QPrintDialog, QPrinter, QPrinterInfo
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStatusBar,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from .icons import icon_size, vector_icon
from .preview_images import (
    OVERLAY_ASSET,
    CachedImages,
    PreviewFrame,
    PreviewLayout,
    StreamingOverlay,
    decode_overlay,
    rotated_dimensions,
)
from .printing import iter_print_pages
from .processing import CancellationToken
from .provenance import sha256_bytes
from .raster_cache import RasterCache, RasterCacheError, RasterInfo
from .raster_geometry import DEFAULT_MAX_RASTER_SIDE
from .rotation import (
    deskew_available,
    normalize_angle,
    pages_with_interactive_objects,
    recommended_deskew_workers,
)
from .state import (
    UndoSnapshotStore,
    clone_crop_info,
    remap_crop_info_after_deletions,
    remap_page_indices_after_deletions,
    remap_page_mapping_after_deletions,
)
from .thumbnails import ThumbnailView
from .widgets import PageGraphicsView
from .workers import (
    AutoDeskewWorker,
    RenderAllPagesWorker,
    RotatePagesWorker,
    SaveWorker,
    apply_pending_crops,
    pdf_rect_to_scene_coords,
    rect_to_tuple,
    scene_rect_to_pdf_coords,
)

LOGGER = logging.getLogger(__name__)
TOOLBAR_CONTROL_HEIGHT = 32


class PDFViewer(QMainWindow):
    def __init__(self, input_pdf=None, save_directory=None, save_filename=None, manifest_path=None):
        super().__init__()
        self.images: list[QImage | None] | CachedImages = []
        self.preview_cache = RasterCache()
        self._preview_frame: PreviewFrame | None = None
        self._cache_error_pending = False
        self.setAcceptDrops(True)
        self.pdf_doc = None
        self.pdf_path = None
        self.original_pdf_path = None
        self.source_sha256 = None
        self.view_mode = "odd_even"
        self.save_directory = save_directory
        self.save_filename = save_filename
        self.manifest_path = manifest_path
        self.threadpool = QThreadPool()
        self.is_processing = False
        self.pages_rendered = 0
        self._pending_render_pages = set()
        self.preview_page_num = None
        self.pending_status_message = ""
        self._operation_id = 0
        self._processing_kind: str | None = None
        self._operation_cancel_token: CancellationToken | None = None
        self._cancelled_operation_id: int | None = None
        self._failed_operation_id: int | None = None
        self._previews_incomplete = False
        self._close_after_processing = False
        self.is_dirty = False
        self.active_crop_info = None
        self.active_tool = "crop"
        self._is_syncing_selection = False
        self.undo_store = UndoSnapshotStore()
        self.undo_stack = self.undo_store.entries
        self.page_map = []
        self.original_page_count = 0
        self.cover_operations = []
        self.rotation_operations = []
        self.cover_color = (1, 1, 1)
        self.page_crop_overrides = {}
        self.selected_pages = set()
        self.selection_anchor = None
        self._selection_before_preview = None
        self._reload_after_processing = False
        self._reload_render_pages: set[int] | None = None
        self._rotation_pending_snapshot: dict[str, Any] | None = None
        self._rotation_preview_angle = 0.0
        self._status_bar = QStatusBar(self)
        self.setStatusBar(self._status_bar)

        self.single_view_pixmap_cache = None
        self.odd_view_pixmap_cache = None
        self.even_view_pixmap_cache = None

        # Create views
        self.single_view = PageGraphicsView()
        self.odd_view = PageGraphicsView()
        self.even_view = PageGraphicsView()

        self.single_view.selectionChanged.connect(self.sync_selection_from_single)
        self.odd_view.selectionChanged.connect(self.sync_selection_to_even)
        self.even_view.selectionChanged.connect(self.sync_selection_to_odd)

        self.single_view.colorPicked.connect(self.onColorPicked)
        self.odd_view.colorPicked.connect(self.onColorPicked)
        self.even_view.colorPicked.connect(self.onColorPicked)

        self.single_view.coverRequested.connect(self.handleCoverRequest)
        self.odd_view.coverRequested.connect(self.handleCoverRequest)
        self.even_view.coverRequested.connect(self.handleCoverRequest)

        QApplication.instance().installEventFilter(self)

        self.initUI()
        self.showMaximized()

        # Load PDF if provided
        if input_pdf:
            self.loadPDF(input_pdf, confirm_discard=False)

    def initUI(self):
        self.setAcceptDrops(True)
        self.setAttribute(Qt.WidgetAttribute.WA_AcceptDrops, True)
        self.setWindowTitle("PyCropPDF")
        self.setGeometry(100, 100, 1400, 800)

        self.setStyleSheet("""
            QMainWindow, QWidget {
                background-color: #2b2b2b;
                color: #f0f0f0;
            }
            QMenuBar {
                background-color: #3c3c3c;
                color: #f0f0f0;
            }
            QMenuBar::item:selected {
                background-color: #555555;
            }
            QMenu {
                background-color: #3c3c3c;
                color: #f0f0f0;
                border: 1px solid #555555;
            }
            QMenu::item:selected {
                background-color: #555555;
            }
            QToolBar {
                border: none;
                padding: 5px;
                spacing: 5px;
            }
            QPushButton, QToolButton {
                background-color: #555555;
                color: #f0f0f0;
                border: 1px solid #666666;
                padding: 5px 7px;
                border-radius: 4px;
                font-size: 11px;
            }
            QPushButton:hover, QToolButton:hover {
                background-color: #6a6a6a;
            }
            QPushButton:pressed, QToolButton:pressed {
                background-color: #7a7a7a;
            }
            QPushButton:disabled, QToolButton:disabled {
                background-color: #444444;
                color: #888888;
                border-color: #555555;
            }
            QPushButton:checked, QToolButton:checked {
                background-color: #5d4f7f;
                border-color: #9575cd;
            }
            QPushButton#cropToolButton[coActive="true"] {
                border: 2px solid #9575cd;
                padding: 4px 6px;
            }
            QPushButton#cropToolButton[coActive="true"]:disabled {
                background-color: #444444;
                color: #888888;
                border: 2px solid #766892;
                padding: 4px 6px;
            }
            QPushButton#saveButton {
                background-color: #7e57c2;
                color: white;
                border-color: #9575cd;
                font-weight: bold;
            }
            QPushButton#saveButton:hover {
                background-color: #9575cd;
            }
            QPushButton#saveButton:pressed {
                background-color: #5e35b1;
            }
            QPushButton#saveButton:disabled {
                background-color: #444444;
                color: #888888;
                border-color: #555555;
            }
            QToolBar::separator {
                background-color: #555555;
                width: 1px;
                margin: 4px 6px;
            }
            QScrollArea {
                background-color: #2b2b2b;
                border: none;
            }
            QCheckBox {
                color: #f0f0f0;
            }
            QComboBox, QDoubleSpinBox {
                background-color: #454545;
                color: #f0f0f0;
                border: 1px solid #666666;
                border-radius: 3px;
                padding: 4px 6px;
            }
            QLabel {
                color: #f0f0f0;
            }
        """)

        # Create Menus
        menu_bar = self.menuBar()
        assert menu_bar is not None

        # File menu
        file_menu = menu_bar.addMenu("&File")
        assert file_menu is not None
        self.open_action = QAction("&Open PDF...", self)
        self.open_action.setIcon(vector_icon("open"))
        self.open_action.triggered.connect(self.openPDF)
        file_menu.addAction(self.open_action)

        self.reload_original_action = QAction("&Reload Original", self)
        self.reload_original_action.setIcon(vector_icon("reset"))
        self.reload_original_action.setShortcut(QKeySequence("Ctrl+Shift+R"))
        self.reload_original_action.setToolTip(
            "Discard edits and reload the originally opened PDF from disk."
        )
        self.reload_original_action.triggered.connect(self.reloadOriginal)
        file_menu.addAction(self.reload_original_action)

        self.save_action = QAction("&Save PDF...", self)
        self.save_action.setIcon(vector_icon("save"))
        self.save_action.setShortcut(QKeySequence.StandardKey.Save)
        self.save_action.triggered.connect(self.savePDF)
        file_menu.addAction(self.save_action)

        self.print_action = QAction("&Print...", self)
        self.print_action.setShortcut(QKeySequence.StandardKey.Print)
        self.print_action.triggered.connect(self.printPDF)
        file_menu.addAction(self.print_action)
        file_menu.addSeparator()

        self.fast_save_action = QAction("Fast Save (larger file)", self)
        self.fast_save_action.setCheckable(True)
        self.fast_save_action.setChecked(True)
        self.fast_save_action.setToolTip(
            "Skip stream compression and xref compaction while still removing unused PDF "
            "objects. May result in a larger file."
        )
        file_menu.addAction(self.fast_save_action)

        edit_menu = menu_bar.addMenu("&Edit")
        assert edit_menu is not None
        self.undo_action = QAction("&Undo", self)
        self.undo_action.setIcon(vector_icon("undo"))
        self.undo_action.setShortcut(QKeySequence.StandardKey.Undo)
        self.undo_action.triggered.connect(self.undo)
        edit_menu.addAction(self.undo_action)

        # View menu
        view_menu = menu_bar.addMenu("&View")
        assert view_menu is not None
        self.view_mode_group = QActionGroup(self)
        self.view_mode_group.setExclusive(True)

        self.odd_even_action = QAction("Separate Odd/Even Pages", self)
        self.odd_even_action.setIcon(vector_icon("odd-even"))
        self.odd_even_action.setCheckable(True)
        self.odd_even_action.setChecked(self.view_mode == "odd_even")
        self.odd_even_action.triggered.connect(lambda: self.setViewMode("odd_even"))
        self.view_mode_group.addAction(self.odd_even_action)
        view_menu.addAction(self.odd_even_action)

        self.all_pages_action = QAction("All Pages Overlay", self)
        self.all_pages_action.setIcon(vector_icon("stack"))
        self.all_pages_action.setCheckable(True)
        self.all_pages_action.setChecked(self.view_mode == "all")
        self.all_pages_action.triggered.connect(lambda: self.setViewMode("all"))
        self.view_mode_group.addAction(self.all_pages_action)
        view_menu.addAction(self.all_pages_action)

        self.retry_previews_action = QAction("&Retry Page Previews", self)
        self.retry_previews_action.setShortcut(QKeySequence.StandardKey.Refresh)
        self.retry_previews_action.triggered.connect(self.retryPreviews)
        view_menu.addSeparator()
        view_menu.addAction(self.retry_previews_action)

        self.cancel_operation_action = QAction("Cancel Current Operation", self)
        self.cancel_operation_action.setShortcut(QKeySequence("Escape"))
        self.cancel_operation_action.triggered.connect(self.cancelOperation)
        self.addAction(self.cancel_operation_action)

        # Help menu
        help_menu = menu_bar.addMenu("&Help")
        assert help_menu is not None
        about_action = QAction("&About", self)
        about_action.setIcon(vector_icon("info"))
        about_action.triggered.connect(self.showHelp)
        help_menu.addAction(about_action)

        # Create main widget and layout
        main_widget = QWidget()
        self.setCentralWidget(main_widget)
        main_layout = QVBoxLayout(main_widget)

        # Create toolbar
        toolbar = QToolBar()
        toolbar.setMovable(False)
        toolbar.setFloatable(False)
        toolbar.setIconSize(icon_size())
        self.main_toolbar = toolbar

        self.tool_button_group = QButtonGroup(self)
        self.tool_button_group.setExclusive(True)

        self.crop_tool_btn = QPushButton("Crop")
        self.crop_tool_btn.setObjectName("cropToolButton")
        self.crop_tool_btn.setProperty("coActive", False)
        self.crop_tool_btn.setIcon(vector_icon("crop"))
        self.crop_tool_btn.setCheckable(True)
        self.crop_tool_btn.setChecked(True)
        self.crop_tool_btn.setToolTip("Draw or adjust the crop box.")
        self.crop_tool_btn.setAccessibleDescription("Draw or adjust the crop box.")
        self.crop_tool_btn.clicked.connect(lambda: self.setActiveTool("crop"))
        self.tool_button_group.addButton(self.crop_tool_btn)
        toolbar.addWidget(self.crop_tool_btn)

        self.cover_tool_btn = QPushButton("Cover")
        self.cover_tool_btn.setIcon(vector_icon("cover"))
        self.cover_tool_btn.setCheckable(True)
        self.cover_tool_btn.setToolTip(
            "Draw a colored visual cover. The underlying PDF content remains."
        )
        self.cover_tool_btn.clicked.connect(lambda: self.setActiveTool("cover"))
        self.tool_button_group.addButton(self.cover_tool_btn)
        toolbar.addWidget(self.cover_tool_btn)

        toolbar.addSeparator()

        self.rotation_options_toggle_btn = QPushButton("Rotate")
        self.rotation_options_toggle_btn.setIcon(vector_icon("rotate"))
        self.rotation_options_toggle_btn.setCheckable(True)
        self.rotation_options_toggle_btn.setToolTip("Show rotation and Auto deskew controls.")
        self.rotation_options_toggle_btn.clicked.connect(lambda: self.setActiveTool("rotate"))
        self.tool_button_group.addButton(self.rotation_options_toggle_btn)
        toolbar.addWidget(self.rotation_options_toggle_btn)

        self.view_stack_btn = QPushButton("Stack")
        self.view_stack_btn.setIcon(vector_icon("stack"))
        self.view_stack_btn.setToolTip("Leave the page preview and return to the stack view.")
        self.view_stack_btn.clicked.connect(self.showStackView)
        toolbar.addWidget(self.view_stack_btn)

        toolbar.addSeparator()

        self.delete_btn = QPushButton("Delete")
        self.delete_btn.setIcon(vector_icon("delete"))
        self.delete_btn.setToolTip("Delete the pages selected with thumbnail checkboxes.")
        self.delete_btn.clicked.connect(self.deleteSelectedPages)
        toolbar.addWidget(self.delete_btn)

        toolbar.addSeparator()

        # Add Undo button
        self.undo_btn = QPushButton("Undo")
        self.undo_btn.setIcon(vector_icon("undo"))
        self.undo_btn.clicked.connect(self.undo)
        self.undo_btn.setEnabled(False)
        toolbar.addWidget(self.undo_btn)

        self.reload_original_btn = QPushButton("Reload")
        self.reload_original_btn.setIcon(vector_icon("reset"))
        self.reload_original_btn.setToolTip(
            "Discard edits and reload the originally opened PDF from disk."
        )
        self.reload_original_btn.clicked.connect(self.reloadOriginal)
        toolbar.addWidget(self.reload_original_btn)

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        toolbar.addWidget(spacer)

        self.save_btn = QPushButton("Save")
        self.save_btn.setIcon(vector_icon("save"))
        self.save_btn.setObjectName("saveButton")
        self.save_btn.setToolTip("Save the edited PDF and provenance manifest.")
        self.save_btn.clicked.connect(self.savePDF)
        toolbar.addWidget(self.save_btn)

        main_layout.addWidget(toolbar)

        crop_toolbar = QToolBar()
        crop_toolbar.setMovable(False)
        crop_toolbar.setFloatable(False)
        crop_toolbar.setIconSize(icon_size())
        self.crop_toolbar = crop_toolbar

        self.crop_btn = QPushButton("Apply")
        self.crop_btn.setIcon(vector_icon("check"))
        self.crop_btn.setToolTip("Apply the stack crop and any page overrides to all pages.")
        self.crop_btn.clicked.connect(self.cropSelection)
        crop_toolbar.addWidget(self.crop_btn)

        self.reset_crop_btn = QPushButton("Reset")
        self.reset_crop_btn.setIcon(vector_icon("reset"))
        self.reset_crop_btn.setToolTip("Reset the active crop preview.")
        self.reset_crop_btn.clicked.connect(self.resetCrop)
        crop_toolbar.addWidget(self.reset_crop_btn)

        crop_toolbar.addSeparator()

        self.crop_page_override_checkbox = QCheckBox("This page only")
        self.crop_page_override_checkbox.setChecked(False)
        self.crop_page_override_checkbox.setToolTip(
            "In a page preview, give that page its own crop size and position."
        )
        self.crop_page_override_checkbox.toggled.connect(self.onCropPageOverrideToggled)
        crop_toolbar.addWidget(self.crop_page_override_checkbox)
        main_layout.addWidget(crop_toolbar)
        crop_toolbar.show()

        cover_toolbar = QToolBar()
        cover_toolbar.setMovable(False)
        cover_toolbar.setFloatable(False)
        cover_toolbar.setIconSize(icon_size())
        self.cover_toolbar = cover_toolbar

        self.cover_color_btn = QPushButton("Choose color")
        self.cover_color_btn.setToolTip("Choose the visual cover color.")
        self.cover_color_btn.clicked.connect(self.chooseCoverColor)
        cover_toolbar.addWidget(self.cover_color_btn)

        self.pick_cover_color_btn = QPushButton("Pick color")
        self.pick_cover_color_btn.setIcon(vector_icon("eyedropper"))
        self.pick_cover_color_btn.setToolTip("Pick the visual cover color from a page pixel.")
        self.pick_cover_color_btn.clicked.connect(self.pickCoverColor)
        cover_toolbar.addWidget(self.pick_cover_color_btn)

        cover_toolbar.addSeparator()

        self.cover_scope_combo = QComboBox()
        self.cover_scope_combo.addItem("All", "all")
        self.cover_scope_combo.addItem("Odd", "odd")
        self.cover_scope_combo.addItem("Even", "even")
        self.cover_scope_combo.setToolTip(
            "Choose which page stack receives new covers. Existing covers remain."
        )
        self.cover_scope_combo.currentIndexChanged.connect(self.onCoverScopeChanged)
        cover_toolbar.addWidget(self.cover_scope_combo)

        self.cover_page_override_checkbox = QCheckBox("This page only")
        self.cover_page_override_checkbox.setChecked(False)
        self.cover_page_override_checkbox.setToolTip(
            "In a page preview, add covers only to that page. Existing covers remain."
        )
        self.cover_page_override_checkbox.toggled.connect(self.onCoverPageOverrideToggled)
        cover_toolbar.addWidget(self.cover_page_override_checkbox)

        cover_toolbar.addSeparator()
        self.cover_note_label = QLabel("Content remains in PDF")
        self.cover_note_label.setToolTip(
            "Cover draws over content but does not remove it from the PDF."
        )
        cover_toolbar.addWidget(self.cover_note_label)
        self._updateCoverColorIcon()
        main_layout.addWidget(cover_toolbar)
        cover_toolbar.hide()

        rotation_toolbar = QToolBar()
        rotation_toolbar.setMovable(False)
        rotation_toolbar.setFloatable(False)
        rotation_toolbar.setIconSize(icon_size())
        self.rotation_toolbar = rotation_toolbar

        self.rotation_page_override_checkbox = QCheckBox("This page only")
        self.rotation_page_override_checkbox.setChecked(False)
        self.rotation_page_override_checkbox.setToolTip(
            "In a page preview, apply rotation or deskew only to that page."
        )
        self.rotation_page_override_checkbox.toggled.connect(self.rotationPreviewInputsChanged)
        rotation_toolbar.addWidget(self.rotation_page_override_checkbox)
        rotation_toolbar.addSeparator()

        self.rotation_scope_combo = QComboBox()
        self.rotation_scope_combo.addItem("All", "all")
        self.rotation_scope_combo.addItem("Odd", "odd")
        self.rotation_scope_combo.addItem("Even", "even")
        self.rotation_scope_combo.setToolTip(
            "Choose the page stack to rotate, or enable This page only in a page preview."
        )
        self.rotation_scope_combo.currentIndexChanged.connect(self.rotationPreviewInputsChanged)
        rotation_toolbar.addWidget(self.rotation_scope_combo)

        self.rotate_left_btn = QPushButton()
        self.rotate_left_btn.setIcon(vector_icon("rotate-left"))
        self.rotate_left_btn.setAccessibleName("Rotate 90 degrees counter-clockwise")
        self.rotate_left_btn.setToolTip("Rotate the selected page stack 90° counter-clockwise.")
        self.rotate_left_btn.clicked.connect(lambda: self.applyRotation(-90.0))
        rotation_toolbar.addWidget(self.rotate_left_btn)

        self.rotate_right_btn = QPushButton()
        self.rotate_right_btn.setIcon(vector_icon("rotate-right"))
        self.rotate_right_btn.setAccessibleName("Rotate 90 degrees clockwise")
        self.rotate_right_btn.setToolTip("Rotate the selected page stack 90° clockwise.")
        self.rotate_right_btn.clicked.connect(lambda: self.applyRotation(90.0))
        rotation_toolbar.addWidget(self.rotate_right_btn)

        self.rotation_angle_spin = QDoubleSpinBox()
        self.rotation_angle_spin.setRange(-45.0, 45.0)
        self.rotation_angle_spin.setDecimals(1)
        self.rotation_angle_spin.setSingleStep(0.1)
        self.rotation_angle_spin.setSuffix("°")
        self.rotation_angle_spin.setToolTip(
            "Fine rotation to apply. Positive values rotate clockwise."
        )
        self.rotation_angle_spin.valueChanged.connect(self.rotationPreviewInputsChanged)
        rotation_toolbar.addWidget(self.rotation_angle_spin)

        self.preview_rotation_btn = QPushButton("Preview")
        self.preview_rotation_btn.setIcon(vector_icon("preview"))
        self.preview_rotation_btn.setToolTip("Preview the entered angle without changing the PDF.")
        self.preview_rotation_btn.clicked.connect(self.previewRotation)
        rotation_toolbar.addWidget(self.preview_rotation_btn)

        self.discard_rotation_preview_btn = QPushButton("Discard")
        self.discard_rotation_preview_btn.setIcon(vector_icon("discard"))
        self.discard_rotation_preview_btn.setToolTip("Clear the angle and discard its preview.")
        self.discard_rotation_preview_btn.clicked.connect(self.discardRotationPreview)
        rotation_toolbar.addWidget(self.discard_rotation_preview_btn)

        self.apply_rotation_btn = QPushButton("Apply")
        self.apply_rotation_btn.setIcon(vector_icon("check"))
        self.apply_rotation_btn.setToolTip("Apply the fine rotation angle to the target pages.")
        self.apply_rotation_btn.clicked.connect(
            lambda: self.applyRotation(self.rotation_angle_spin.value())
        )
        rotation_toolbar.addWidget(self.apply_rotation_btn)

        self.auto_deskew_btn = QPushButton("Auto deskew")
        self.auto_deskew_btn.setIcon(vector_icon("deskew"))
        self.auto_deskew_btn.clicked.connect(self.autoDeskew)
        if deskew_available():
            self.auto_deskew_btn.setToolTip(
                "Detect and correct a small skew angle independently on each target page."
            )
        else:
            self.auto_deskew_btn.setToolTip(
                "Install pycroppdf[deskew] to enable automatic deskew detection."
            )
        rotation_toolbar.addWidget(self.auto_deskew_btn)
        main_layout.addWidget(rotation_toolbar)
        rotation_toolbar.hide()

        for control in (
            self.crop_tool_btn,
            self.cover_tool_btn,
            self.rotation_options_toggle_btn,
            self.view_stack_btn,
            self.delete_btn,
            self.undo_btn,
            self.reload_original_btn,
            self.save_btn,
            self.crop_btn,
            self.reset_crop_btn,
            self.crop_page_override_checkbox,
            self.cover_color_btn,
            self.pick_cover_color_btn,
            self.cover_scope_combo,
            self.cover_page_override_checkbox,
            self.cover_note_label,
            self.rotation_page_override_checkbox,
            self.rotation_scope_combo,
            self.rotate_left_btn,
            self.rotate_right_btn,
            self.rotation_angle_spin,
            self.preview_rotation_btn,
            self.discard_rotation_preview_btn,
            self.apply_rotation_btn,
            self.auto_deskew_btn,
        ):
            control.setFixedHeight(TOOLBAR_CONTROL_HEIGHT)

        # Create content widget
        content_widget = QWidget()
        content_layout = QHBoxLayout(content_widget)

        # Create sidebar for thumbnails
        sidebar = QWidget()
        sidebar.setMinimumWidth(220)
        sidebar.setMaximumWidth(220)
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(4, 4, 4, 4)  # Add some padding

        self.scroll_area = ThumbnailView()
        self.scroll_area.previewRequested.connect(self.togglePagePreview)
        self.scroll_area.selectionRequested.connect(self.handleThumbnailSelection)
        sidebar_layout.addWidget(self.scroll_area)

        content_layout.addWidget(sidebar)

        # Create view stack
        self.view_stack = QWidget()
        self.view_stack_layout = QHBoxLayout(self.view_stack)
        self.view_stack_layout.addWidget(self.single_view)
        self.single_view.hide()
        self.view_stack_layout.addWidget(self.odd_view)
        self.view_stack_layout.addWidget(self.even_view)

        content_layout.addWidget(self.view_stack)
        main_layout.addWidget(content_widget)
        self.operation_progress = QProgressBar()
        self.operation_progress.setMaximumWidth(140)
        self.operation_progress.setFormat("%v/%m")
        self.operation_progress.setAccessibleName("Operation progress")
        self._status_bar.addPermanentWidget(self.operation_progress)

        self.cancel_operation_btn = QPushButton("Cancel")
        self.cancel_operation_btn.setFixedHeight(24)
        self.cancel_operation_btn.setAccessibleName("Cancel current operation")
        self.cancel_operation_btn.setToolTip(
            "Cancel remaining work; work already in progress finishes first. Escape also cancels."
        )
        self.cancel_operation_btn.clicked.connect(self.cancelOperation)
        self._status_bar.addPermanentWidget(self.cancel_operation_btn)

        self.retry_previews_btn = QPushButton("Retry previews")
        self.retry_previews_btn.setFixedHeight(24)
        self.retry_previews_btn.setAccessibleName("Retry page previews")
        self.retry_previews_btn.clicked.connect(self.retryPreviews)
        self._status_bar.addPermanentWidget(self.retry_previews_btn)
        self._status_bar.showMessage(
            "Crop Box tool selected. Draw a box, then click Apply Crop.",
            6000,
        )
        self.updateActionState()

    def invalidate_pixmap_cache(self):
        self.single_view_pixmap_cache = None
        self.odd_view_pixmap_cache = None
        self.even_view_pixmap_cache = None

    def _has_document_edits(self):
        return bool(
            self.active_crop_info
            or self.rotation_operations
            or self.cover_operations
            or self.page_map != list(range(self.original_page_count))
        )

    def _refresh_dirty_state(self):
        """Derive whether the loaded document has unexported edits."""
        self.is_dirty = self._has_document_edits()

    def _confirm_discard_changes(self) -> bool:
        if not self.is_dirty:
            return True
        response = QMessageBox.question(
            self,
            "Discard unsaved edits?",
            "The current edits have not been exported. Discard them?",
            QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        return response == QMessageBox.StandardButton.Discard

    def resetCrop(self):
        if not self.active_crop_info:
            QMessageBox.information(self, "Info", "No crop is currently active.")
            return

        self.pushUndo(include_pdf=False)
        affected_pages = tuple(self.active_crop_info.get("rects", {}))
        self.active_crop_info = None
        self.clearAllSelections()
        self._refresh_dirty_state()
        self.pending_status_message = "Crop reset."
        self.reloadImages(affected_pages)

    def setActiveTool(self, tool):
        self.active_tool = tool if tool in {"crop", "cover", "rotate"} else "crop"
        self.crop_tool_btn.setChecked(self.active_tool == "crop")
        self.cover_tool_btn.setChecked(self.active_tool == "cover")
        self.rotation_options_toggle_btn.setChecked(self.active_tool == "rotate")
        self.crop_toolbar.setVisible(self.active_tool == "crop")
        self.cover_toolbar.setVisible(self.active_tool == "cover")
        self.rotation_toolbar.setVisible(self.active_tool == "rotate")
        view_tool = "cover" if self.active_tool == "cover" else "select"
        for view in [self.single_view, self.odd_view, self.even_view]:
            view.setTool(view_tool)

        if self.active_tool == "cover":
            self._showCoverScopeStatus()
        elif self.active_tool == "rotate":
            message = "Rotate selected. Choose the target pages and rotation."
            if self.active_crop_info:
                message += " The active crop will follow the rotated pages."
            self._status_bar.showMessage(message, 6000)
        else:
            self._status_bar.showMessage(
                "Crop Box tool selected. Draw a box, then click Apply Crop.",
                6000,
            )
        self.updateActionState()

    def _updateCropToolIndicator(self, coordinate_tools_available):
        co_active = self.active_tool == "rotate" and self.pdf_doc is not None
        preview_blocked = (
            co_active
            and not coordinate_tools_available
            and not self.is_processing
            and abs(self._rotation_preview_angle) >= 0.01
        )
        processing_blocked = co_active and not coordinate_tools_available and self.is_processing
        previews_blocked = self._previews_incomplete and not self.is_processing
        if previews_blocked:
            state = "previews-blocked-coactive" if co_active else "previews-blocked"
        elif processing_blocked:
            state = "processing-blocked"
        elif preview_blocked:
            state = "preview-blocked"
        elif co_active:
            state = "coactive"
        else:
            state = "normal"
        if getattr(self, "_crop_tool_indicator_state", None) == state:
            return
        self._crop_tool_indicator_state = state

        self.crop_tool_btn.setProperty("coActive", co_active)
        if previews_blocked:
            description = "Retry page previews before drawing or adjusting the crop box."
            icon_name = "crop-coactive" if co_active else "crop"
        elif processing_blocked:
            description = (
                "Crop remains active and will be available when the current operation finishes."
            )
            icon_name = "crop-coactive"
        elif preview_blocked:
            description = (
                "Crop remains active but is temporarily locked. Apply or discard the rotation "
                "preview to adjust it."
            )
            icon_name = "crop-coactive"
        elif co_active:
            description = "Crop adjustment remains available while rotation controls are open."
            icon_name = "crop-coactive"
        else:
            description = "Draw or adjust the crop box."
            icon_name = "crop"
        if getattr(self, "_crop_tool_icon_name", None) != icon_name:
            self.crop_tool_btn.setIcon(vector_icon(icon_name))
            self._crop_tool_icon_name = icon_name
        self.crop_tool_btn.setToolTip(description)
        self.crop_tool_btn.setAccessibleDescription(description)

        style = self.crop_tool_btn.style()
        style.unpolish(self.crop_tool_btn)
        style.polish(self.crop_tool_btn)
        self.crop_tool_btn.update()

    def _updateCoverColorIcon(self):
        color = QColor.fromRgbF(*self.cover_color)
        swatch = QPixmap(18, 18)
        swatch.fill(color)
        self.cover_color_btn.setIcon(QIcon(swatch))
        self.cover_color_btn.setToolTip(
            f"Choose the visual cover color. Current color: {color.name().upper()}."
        )

    def chooseCoverColor(self):
        current = QColor.fromRgbF(*self.cover_color)
        color = QColorDialog.getColor(current, self, "Choose cover color")
        if color.isValid():
            self.onColorPicked(color)

    def pickCoverColor(self):
        for view in [self.single_view, self.odd_view, self.even_view]:
            view.setTool("pick_color")
        self._status_bar.showMessage("Click a page pixel to choose the cover color.", 6000)

    def onColorPicked(self, color):
        self.cover_color = (color.redF(), color.greenF(), color.blueF())
        self._updateCoverColorIcon()
        self._status_bar.showMessage(
            f"Cover color set to RGB({color.red()}, {color.green()}, {color.blue()}).",
            6000,
        )
        self.setActiveTool("cover")

    def eventFilter(self, watched, event):
        if (
            event.type() in {QEvent.Type.KeyPress, QEvent.Type.KeyRelease}
            and event.key() == Qt.Key.Key_Space
            and (
                any(view.hasFocus() for view in (self.single_view, self.odd_view, self.even_view))
                or (
                    event.type() == QEvent.Type.KeyRelease
                    and any(view._pan for view in (self.single_view, self.odd_view, self.even_view))
                )
            )
        ):
            if not event.isAutoRepeat():
                active = event.type() == QEvent.Type.KeyPress
                for view in (self.single_view, self.odd_view, self.even_view):
                    view.setPanActive(active)
            return True
        return super().eventFilter(watched, event)

    def pushUndo(self, include_pdf: bool = True, *, defer: bool = False) -> dict[str, Any] | None:
        if self.pdf_doc is None:
            return None

        pdf_path = None
        pdf_size = 0
        if include_pdf:
            try:
                pdf_path, pdf_size = self.undo_store.write_document(self.pdf_doc)
            except Exception as error:
                LOGGER.exception("Failed to create an undo document snapshot.")
                QMessageBox.critical(
                    self,
                    "Undo Snapshot Failed",
                    "The edit was not applied because its undo snapshot could not be created.\n\n"
                    f"{error}",
                )
                return None

        snapshot = {
            "pdf_path": pdf_path,
            "pdf_size": pdf_size,
            "page_map": list(self.page_map),
            "covers": [dict(operation) for operation in self.cover_operations],
            "rotations": [dict(operation) for operation in self.rotation_operations],
            "active_crop_info": clone_crop_info(self.active_crop_info),
            "selected_pages": set(self.selected_pages),
            "selection_anchor": self.selection_anchor,
            "preview_page_num": self.preview_page_num,
            "page_crop_overrides": dict(self.page_crop_overrides),
            "crop_selections": {
                "single": self._selection_copy(self.single_view),
                "odd": self._selection_copy(self.odd_view),
                "even": self._selection_copy(self.even_view),
                "before_preview": (
                    QRectF(self._selection_before_preview)
                    if self._selection_before_preview
                    else None
                ),
            },
            "crop_page_override": self._per_page_crop_override_enabled(),
            "cover_page_override": self._per_page_cover_override_enabled(),
            "rotation_page_override": self._per_page_rotation_override_enabled(),
            "is_dirty": self.is_dirty,
        }
        if not defer:
            self.undo_store.append(snapshot)
        self.updateActionState()
        return snapshot

    def _restoreUndoSnapshot(self, snapshot: dict[str, Any]) -> None:
        if snapshot.get("pdf_path"):
            new_document = fitz.open("pdf", self.undo_store.read_document(snapshot))
            old_document = self.pdf_doc
            self.pdf_doc = new_document
            if old_document is not None:
                old_document.close()
            self.invalidate_pixmap_cache()

        self.page_map = list(snapshot["page_map"])
        self.cover_operations = list(snapshot.get("covers", snapshot.get("whiteouts", [])))
        self.rotation_operations = list(snapshot.get("rotations", []))
        self.active_crop_info = clone_crop_info(snapshot.get("active_crop_info"))
        self.selected_pages = set(snapshot.get("selected_pages", set()))
        self.selection_anchor = snapshot.get("selection_anchor")
        self.preview_page_num = snapshot.get("preview_page_num")
        self.page_crop_overrides = dict(snapshot.get("page_crop_overrides", {}))
        crop_selections = snapshot.get("crop_selections", {})
        for name, view in (
            ("single", self.single_view),
            ("odd", self.odd_view),
            ("even", self.even_view),
        ):
            selection = crop_selections.get(name)
            if selection:
                view.setSelection(QRectF(selection), notify=False)
            else:
                view.clearSelection(notify=False)
        self._selection_before_preview = crop_selections.get("before_preview")
        with QSignalBlocker(self.crop_page_override_checkbox):
            self.crop_page_override_checkbox.setChecked(
                bool(snapshot.get("crop_page_override") and self.preview_page_num is not None)
            )
        with QSignalBlocker(self.cover_page_override_checkbox):
            self.cover_page_override_checkbox.setChecked(
                bool(snapshot.get("cover_page_override") and self.preview_page_num is not None)
            )
        with QSignalBlocker(self.rotation_page_override_checkbox):
            self.rotation_page_override_checkbox.setChecked(
                bool(snapshot.get("rotation_page_override") and self.preview_page_num is not None)
            )
        self.is_dirty = bool(snapshot.get("is_dirty", False))
        self.updateActionState()

    def _discardLastUndoSnapshot(self) -> None:
        if not self.undo_stack:
            return
        self.undo_store.release(self.undo_store.pop())
        self.updateActionState()

    def _release_rotation_snapshot(self) -> None:
        snapshot = self._rotation_pending_snapshot
        self._rotation_pending_snapshot = None
        if snapshot is not None:
            self.undo_store.release(snapshot)

    def _rollbackUndoSnapshot(self, snapshot: dict[str, Any] | None) -> bool:
        if snapshot is None:
            return False
        try:
            self._restoreUndoSnapshot(snapshot)
        except Exception:
            LOGGER.exception("Failed to roll back an edit from its undo snapshot.")
            return False
        self.undo_store.discard(snapshot)
        self.updateActionState()
        return True

    def undo(self):
        if not self.undo_stack:
            return

        try:
            self._status_bar.showMessage("Restoring previous document state...")
            snapshot = self.undo_stack[-1]
            self._restoreUndoSnapshot(snapshot)
            self.undo_store.discard(snapshot)
            self.updateActionState()
            self.pending_status_message = "Undo complete."
            self.reloadImages()
        except Exception as error:
            LOGGER.exception("Failed to restore an undo snapshot.")
            self.setUIProcessing(False)
            QMessageBox.critical(self, "Error", f"Failed to undo: {error!s}")

    @staticmethod
    def _selection_with_size(rect, existing_rect):
        if existing_rect:
            return QRectF(existing_rect.topLeft(), rect.size())
        return QRectF(rect)

    def _per_page_crop_override_enabled(self):
        return self.preview_page_num is not None and self.crop_page_override_checkbox.isChecked()

    def _per_page_cover_override_enabled(self):
        return self.preview_page_num is not None and self.cover_page_override_checkbox.isChecked()

    def _cover_target_pages(self):
        if self.pdf_doc is None:
            return []
        if self._per_page_cover_override_enabled():
            return [self.preview_page_num]
        scope = self.cover_scope_combo.currentData()
        if scope == "odd":
            return list(range(0, len(self.pdf_doc), 2))
        if scope == "even":
            return list(range(1, len(self.pdf_doc), 2))
        return list(range(len(self.pdf_doc)))

    def _cover_target_description(self, target_pages):
        target_pages = tuple(sorted({int(page_num) for page_num in target_pages}))
        if not target_pages:
            return "no pages"
        if len(target_pages) == 1:
            return f"page {target_pages[0] + 1}"
        if self.pdf_doc is not None:
            if target_pages == tuple(range(len(self.pdf_doc))):
                return f"all {len(target_pages)} pages"
            if target_pages == tuple(range(0, len(self.pdf_doc), 2)):
                return f"{len(target_pages)} odd pages"
            if target_pages == tuple(range(1, len(self.pdf_doc), 2)):
                return f"{len(target_pages)} even pages"
        return f"{len(target_pages)} pages"

    def _showCoverScopeStatus(self):
        if self.active_tool != "cover":
            return
        target_pages = self._cover_target_pages()
        if not target_pages:
            self._status_bar.showMessage("The selected Cover scope contains no pages.", 6000)
            return
        target = self._cover_target_description(target_pages)
        message = f"Cover target: {target}. Draw a rectangle; existing covers remain."
        if self.active_crop_info:
            message += " The active crop remains applied."
        self._status_bar.showMessage(message, 6000)

    def _per_page_rotation_override_enabled(self):
        return (
            self.preview_page_num is not None and self.rotation_page_override_checkbox.isChecked()
        )

    def onCropPageOverrideToggled(self, enabled):
        page_num = self.preview_page_num
        if enabled and page_num is None:
            with QSignalBlocker(self.crop_page_override_checkbox):
                self.crop_page_override_checkbox.setChecked(False)
            return

        if page_num is not None:
            if enabled:
                selection = self.single_view.getSelectionRect()
                if selection:
                    with suppress(IndexError, ValueError):
                        self.page_crop_overrides[page_num] = rect_to_tuple(
                            self._scene_rect_to_pdf_rect(
                                selection,
                                page_num,
                                self._page_canvas_dimensions(page_num),
                            )
                        )
                self._status_bar.showMessage(f"Custom crop enabled for page {page_num + 1}.", 6000)
            else:
                self.page_crop_overrides.pop(page_num, None)
                self._set_preview_crop_selection(page_num)
                self._status_bar.showMessage(
                    f"Page {page_num + 1} now follows its stack settings.", 6000
                )
        self.updateActionState()

    def onCoverPageOverrideToggled(self, enabled):
        if enabled and self.preview_page_num is None:
            with QSignalBlocker(self.cover_page_override_checkbox):
                self.cover_page_override_checkbox.setChecked(False)
            return

        self.updateActionState()
        self._showCoverScopeStatus()

    def onCoverScopeChanged(self, *_args):
        self.updateActionState()
        self._showCoverScopeStatus()

    def _stack_selection_for_page(self, page_num):
        if self.view_mode == "all":
            if self.preview_page_num is not None:
                return (
                    QRectF(self._selection_before_preview)
                    if self._selection_before_preview
                    else None
                )
            return self._selection_copy(self.single_view)
        view = self.odd_view if page_num % 2 == 0 else self.even_view
        return self._selection_copy(view)

    def _set_stack_selection_for_page(self, page_num, rect):
        rect = QRectF(rect)
        if self.view_mode == "all":
            if self.preview_page_num is not None:
                self._selection_before_preview = rect
            else:
                self.single_view.setSelection(rect, notify=False)
            for view in (self.odd_view, self.even_view):
                view.setSelection(
                    self._selection_with_size(rect, view.getSelectionRect()), notify=False
                )
            return

        primary_view = self.odd_view if page_num % 2 == 0 else self.even_view
        secondary_view = self.even_view if primary_view is self.odd_view else self.odd_view
        primary_view.setSelection(rect, notify=False)
        secondary_view.setSelection(
            self._selection_with_size(rect, secondary_view.getSelectionRect()), notify=False
        )

    def _preview_selection_for_page(self, page_num):
        if self.pdf_doc is None or not (0 <= page_num < len(self.images)):
            return None
        pdf_rect = self.page_crop_overrides.get(page_num)
        if pdf_rect is None:
            stack_rect = self._stack_selection_for_page(page_num)
            if not stack_rect:
                return None
            pdf_rect = self._scene_rect_to_pdf_rect(
                stack_rect,
                page_num,
                self._stack_canvas_dimensions(),
            )
        return self._pdf_rect_to_scene_rect(
            pdf_rect,
            page_num,
            self._page_canvas_dimensions(page_num),
        )

    def _set_preview_crop_selection(self, page_num):
        try:
            selection = self._preview_selection_for_page(page_num)
        except (IndexError, ValueError):
            selection = None
        if selection:
            self.single_view.setSelection(selection, notify=False)
        else:
            self.single_view.clearSelection(notify=False)

    def sync_selection_from_single(self, rect):
        if self._is_syncing_selection:
            return

        self._is_syncing_selection = True
        try:
            if not rect or rect.isNull() or not rect.isValid():
                if self.preview_page_num is None:
                    self.odd_view.clearSelection(notify=False)
                    self.even_view.clearSelection(notify=False)
                return

            if self.preview_page_num is not None:
                page_num = self.preview_page_num
                pdf_rect = self._scene_rect_to_pdf_rect(
                    rect,
                    page_num,
                    self._page_canvas_dimensions(page_num),
                )
                if self._per_page_crop_override_enabled():
                    self.page_crop_overrides[page_num] = rect_to_tuple(pdf_rect)
                else:
                    stack_rect = self._pdf_rect_to_scene_rect(
                        pdf_rect,
                        page_num,
                        self._stack_canvas_dimensions(),
                    )
                    self._set_stack_selection_for_page(page_num, stack_rect)
                return

            for view in (self.odd_view, self.even_view):
                view.setSelection(
                    self._selection_with_size(rect, view.getSelectionRect()),
                    notify=False,
                )
        finally:
            self._is_syncing_selection = False

    def sync_selection_to_even(self, rect):
        if self._is_syncing_selection:
            return

        self._is_syncing_selection = True
        try:
            if not rect or rect.isNull() or not rect.isValid():
                self.even_view.clearSelection(notify=False)
                self.single_view.clearSelection(notify=False)
                return
            self.even_view.setSelection(
                self._selection_with_size(rect, self.even_view.getSelectionRect()),
                notify=False,
            )
            self.single_view.setSelection(QRectF(rect), notify=False)
        finally:
            self._is_syncing_selection = False

    def sync_selection_to_odd(self, rect):
        if self._is_syncing_selection:
            return

        self._is_syncing_selection = True
        try:
            if not rect or rect.isNull() or not rect.isValid():
                self.odd_view.clearSelection(notify=False)
                self.single_view.clearSelection(notify=False)
                return
            self.odd_view.setSelection(
                self._selection_with_size(rect, self.odd_view.getSelectionRect()),
                notify=False,
            )
            self.single_view.setSelection(QRectF(rect), notify=False)
        finally:
            self._is_syncing_selection = False

    def setViewMode(self, mode):
        if self.preview_page_num is not None:
            self.showStackView()
        if self.view_mode == mode:
            return

        self.view_mode = mode
        if mode == "all":
            self.all_pages_action.setChecked(True)
        else:
            self.odd_even_action.setChecked(True)

        self.updateOverlay()

    def showHelp(self):
        help_text = """<b>Basic Usage:</b>
<ol>
<li>Open a PDF using <b>File > Open PDF...</b> or by dragging it into the window.</li>
<li>Click <b>Crop</b> to open its controls. Draw crop boxes in the stack view. Odd/even positions stay independent while their sizes stay uniform. In a page preview, enable <b>This page only</b> to make that page differ.</li>
<li>Click <b>Cover</b>, choose <b>All</b>, <b>Odd</b>, or <b>Even</b>, then draw a visual cover. In a page preview, <b>This page only</b> overrides that scope. Cover works within an active crop and before or after applied rotation. New covers are added without replacing existing ones, and they do not remove the underlying PDF content.</li>
<li>Open <b>Rotate</b>, enter a fine angle, and click <b>Preview</b> when you want to inspect it. <b>Discard</b> clears the pending preview; <b>Apply</b> changes the PDF. The rotation toolbar's <b>This page only</b> option limits rotation to the previewed page. An active crop follows rotated pages and remains editable afterward.</li>
<li>Click a thumbnail image to preview it; click it again or use <b>Stack</b> to return. Thumbnail checkboxes select pages for deletion. Ctrl toggles pages and Shift selects a range.</li>
<li>Crop applies to all pages; explicit crop overrides replace the stack crop only on their pages. Cover uses its explicit page scope and remains additive.</li>
<li>Use <b>Undo</b> to restore the previous edit, or <b>Reload</b> to discard all edits and reopen the original PDF.</li>
<li>Use <b>Save</b> to export the edited PDF, or <b>File &gt; Print...</b> to print the applied changes directly.</li>
</ol>"""
        QMessageBox.information(self, "About PyCropPDF", help_text)

    def togglePagePreview(self, page_num):
        if self.is_processing and self._processing_kind != "render":
            return

        page_num = int(page_num)
        if not self._page_preview_ready(page_num):
            return
        if self.preview_page_num == page_num:
            self.showStackView()
            return

        if self.preview_page_num is None:
            self._selection_before_preview = (
                self._selection_copy(self.single_view) if self.view_mode == "all" else None
            )

        self.preview_page_num = page_num
        with QSignalBlocker(self.crop_page_override_checkbox):
            self.crop_page_override_checkbox.setChecked(page_num in self.page_crop_overrides)
        self.updateOverlay()
        if not self.is_processing:
            self._set_preview_crop_selection(page_num)
        self._sync_thumbnail_selection()
        self.rotationPreviewInputsChanged()

    def showStackView(self):
        if self.preview_page_num is None:
            return

        self.preview_page_num = None
        with QSignalBlocker(self.crop_page_override_checkbox):
            self.crop_page_override_checkbox.setChecked(False)
        with QSignalBlocker(self.cover_page_override_checkbox):
            self.cover_page_override_checkbox.setChecked(False)
        with QSignalBlocker(self.rotation_page_override_checkbox):
            self.rotation_page_override_checkbox.setChecked(False)
        self.updateOverlay()
        if self.view_mode == "all" and self._selection_before_preview:
            self.single_view.setSelection(self._selection_before_preview, notify=False)
        self._selection_before_preview = None
        self._sync_thumbnail_selection()
        self.rotationPreviewInputsChanged()

    def _rotation_target_pages(self) -> list[int]:
        if self.pdf_doc is None:
            return []
        if self._per_page_rotation_override_enabled() and self.preview_page_num is not None:
            return [self.preview_page_num]
        scope = self.rotation_scope_combo.currentData()
        page_count = len(self.images) if self.is_processing else len(self.pdf_doc)
        if scope == "odd":
            return list(range(0, page_count, 2))
        if scope == "even":
            return list(range(1, page_count, 2))
        return list(range(page_count))

    def rotationPreviewInputsChanged(self, *_args):
        if self.is_processing:
            self.updateActionState()
            return
        if abs(self._rotation_preview_angle) >= 0.01:
            self._rotation_preview_angle = 0.0
            if self.images and not self.is_processing:
                self.updateOverlay()
            self._status_bar.showMessage(
                "Rotation preview cleared because its angle or target changed. "
                "Click Preview to refresh it.",
                6000,
            )
        elif abs(self.rotation_angle_spin.value()) >= 0.01:
            self._status_bar.showMessage(
                f"Angle set to {self.rotation_angle_spin.value():g}°. "
                "Click Preview to inspect it or Apply to change the PDF.",
                6000,
            )
        self.updateActionState()

    def previewRotation(self, *_args):
        if self.is_processing or self.pdf_doc is None:
            return
        angle = normalize_angle(self.rotation_angle_spin.value())
        targets = self._rotation_target_pages()
        if abs(angle) < 0.01 or not targets:
            self._status_bar.showMessage("Enter a non-zero angle and choose a target.", 5000)
            return

        self._rotation_preview_angle = angle
        if self.images:
            self.updateOverlay()
        self._status_bar.showMessage(
            f"Previewing {angle:g}° on {len(targets)} page"
            f"{'s' if len(targets) != 1 else ''}. Apply or Discard when ready.",
            8000,
        )
        self.updateActionState()

    def discardRotationPreview(self, *_args):
        had_preview = abs(self._rotation_preview_angle) >= 0.01
        had_angle = abs(self.rotation_angle_spin.value()) >= 0.01
        self._rotation_preview_angle = 0.0
        with QSignalBlocker(self.rotation_angle_spin):
            self.rotation_angle_spin.setValue(0.0)
        if had_preview and self.images and not self.is_processing:
            self.updateOverlay()
        if had_preview or had_angle:
            self._status_bar.showMessage("Rotation preview discarded.", 5000)
        self.updateActionState()

    def _confirm_arbitrary_rotation(self, target_pages):
        affected = pages_with_interactive_objects(self.pdf_doc, target_pages)
        if not affected:
            return True
        page_labels = ", ".join(str(page_num + 1) for page_num in affected[:8])
        if len(affected) > 8:
            page_labels += ", ..."
        response = QMessageBox.warning(
            self,
            "Interactive PDF Objects",
            "Arbitrary-angle rotation will reposition links, annotations, and form fields, "
            "but some annotation appearances and link destinations cannot be rotated "
            "exactly.\n\n"
            f"Affected pages: {page_labels}\n\nContinue?",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        return response == QMessageBox.StandardButton.Ok

    def _start_rotation_worker(self, worker, status_message):
        snapshot = self.pushUndo(defer=True)
        if snapshot is None:
            return
        # A failed/cancelled job must not evict an older Undo entry at either limit.
        self._rotation_pending_snapshot = snapshot
        token = getattr(worker, "cancel_token", None)
        self._operation_cancel_token = token if isinstance(token, CancellationToken) else None
        self._processing_kind = "deskew" if self._operation_cancel_token is not None else "rotate"
        self.operation_progress.setRange(0, 0)
        self.setUIProcessing(True)
        self._operation_id += 1
        operation_id = self._operation_id
        self._status_bar.showMessage(status_message)
        worker.signals.result.connect(
            lambda result, operation_id=operation_id: self.rotationFinished(operation_id, result)
        )
        worker.signals.error.connect(
            lambda error, operation_id=operation_id: self.rotationError(operation_id, error)
        )
        worker.signals.finished.connect(
            lambda operation_id=operation_id: self.processingFinished(operation_id)
        )
        self._connect_worker_progress(worker, operation_id)
        self.threadpool.start(worker)

    def applyRotation(self, clockwise_degrees):
        if self.is_processing or self.pdf_doc is None:
            return

        clockwise_degrees = normalize_angle(clockwise_degrees)
        if abs(clockwise_degrees) < 0.01:
            self._status_bar.showMessage("Enter a non-zero rotation angle.", 5000)
            return
        target_pages = self._rotation_target_pages()
        if not target_pages:
            QMessageBox.information(
                self,
                "No Rotation Target",
                "Choose a page stack, or preview a page and enable This page only.",
            )
            return

        quarter_turn = round(clockwise_degrees / 90.0) * 90.0
        if abs(clockwise_degrees - quarter_turn) >= 0.01 and not self._confirm_arbitrary_rotation(
            target_pages
        ):
            return

        rotations = dict.fromkeys(target_pages, clockwise_degrees)
        crop_rects = self.active_crop_info.get("rects", {}) if self.active_crop_info else {}
        worker = RotatePagesWorker(self.pdf_doc.tobytes(no_new_id=True), rotations, crop_rects)
        self._start_rotation_worker(
            worker,
            f"Rotating {len(target_pages)} page{'s' if len(target_pages) != 1 else ''}...",
        )

    def autoDeskew(self):
        if self.is_processing or self.pdf_doc is None:
            return
        if not deskew_available():
            QMessageBox.information(
                self,
                "Auto Deskew Not Installed",
                "Install pycroppdf[deskew] to enable automatic skew detection.",
            )
            return

        target_pages = self._rotation_target_pages()
        if not target_pages:
            QMessageBox.information(
                self,
                "No Deskew Target",
                "Choose a page stack, or preview a page and enable This page only.",
            )
            return
        if not self._confirm_arbitrary_rotation(target_pages):
            return

        worker_count = recommended_deskew_workers(len(target_pages))
        worker = AutoDeskewWorker(
            self.pdf_doc.tobytes(no_new_id=True),
            target_pages,
            max_workers=worker_count,
            crop_rects=(self.active_crop_info.get("rects", {}) if self.active_crop_info else {}),
        )
        worker_suffix = f" using {worker_count} workers" if worker_count > 1 else ""
        self._start_rotation_worker(
            worker,
            f"Detecting skew on {len(target_pages)} page"
            f"{'s' if len(target_pages) != 1 else ''}{worker_suffix}...",
        )

    def rotationFinished(self, operation_id, result):
        if (
            operation_id != self._operation_id
            or not self.is_processing
            or self._cancelled_operation_id == operation_id
        ):
            return
        if self._cancellation_requested():
            self.processingCancelled(operation_id)
            return
        # This result is now being committed. A late Cancel must not undo it.
        self._operation_cancel_token = None
        self.updateActionState()
        rotations = {
            int(page_num): float(angle)
            for page_num, angle in result.get("rotation_deltas", {}).items()
            if abs(float(angle)) >= 0.01
        }
        undetected = list(result.get("undetected_pages", []))
        if not rotations:
            self._release_rotation_snapshot()
            self.pending_status_message = "No usable skew angle was detected."
            self.updateActionState()
            return

        new_document = None
        try:
            new_document = fitz.open("pdf", result["pdf_bytes"])
            new_crop_info = clone_crop_info(self.active_crop_info)
            transformed_crop_rects = result.get("crop_rects", {})
            if new_crop_info and transformed_crop_rects:
                for raw_page_num, raw_rect in transformed_crop_rects.items():
                    page_num = int(raw_page_num)
                    if page_num not in rotations or not 0 <= page_num < len(new_document):
                        raise ValueError("Rotation returned crop data for an unexpected page.")
                    crop_rect = fitz.Rect(raw_rect)
                    crop_rect.intersect(new_document[page_num].cropbox)
                    if crop_rect.is_empty:
                        raise ValueError(
                            f"Rotation moved the crop for page {page_num + 1} outside the page."
                        )
                    new_crop_info["rects"][page_num] = rect_to_tuple(crop_rect)

            new_rotation_operations = list(self.rotation_operations)
            for page_num, angle in rotations.items():
                original_page = (
                    self.page_map[page_num] if page_num < len(self.page_map) else page_num
                )
                new_rotation_operations.append(
                    {
                        "original_page": original_page + 1,
                        "angle": round(float(angle), 3),
                    }
                )

            if self._rotation_pending_snapshot is not None:
                self.undo_store.append(self._rotation_pending_snapshot)
                self._rotation_pending_snapshot = None

            old_document = self.pdf_doc
            self.pdf_doc = new_document
            new_document = None
            self.active_crop_info = new_crop_info
            self.rotation_operations = new_rotation_operations
            if old_document is not None:
                old_document.close()

            self._refresh_dirty_state()
            with QSignalBlocker(self.rotation_angle_spin):
                self.rotation_angle_spin.setValue(0.0)
            self._rotation_preview_angle = 0.0
            self.page_crop_overrides.clear()
            with QSignalBlocker(self.crop_page_override_checkbox):
                self.crop_page_override_checkbox.setChecked(False)
            self._selection_before_preview = None
            self.clearAllSelections()
            self._reload_after_processing = True
            self._reload_render_pages = set(rotations)
            message = f"Rotated {len(rotations)} page{'s' if len(rotations) != 1 else ''}."
            if transformed_crop_rects:
                message += " Active crop preserved."
            if undetected:
                message += (
                    f" No angle was detected on {len(undetected)} page"
                    f"{'s' if len(undetected) != 1 else ''}."
                )
            self.pending_status_message = message
        except Exception as error:
            if new_document is not None:
                new_document.close()
            self.rotationError(operation_id, str(error))

    def rotationError(self, operation_id, error_str):
        if operation_id != self._operation_id:
            return
        self._release_rotation_snapshot()
        self.processingError(operation_id, error_str)

    def clearAllSelections(self):
        self._is_syncing_selection = True
        try:
            self.single_view.clearSelection(notify=False)
            self.odd_view.clearSelection(notify=False)
            self.even_view.clearSelection(notify=False)
            self._selection_before_preview = None
        finally:
            self._is_syncing_selection = False

    def openPDF(self):
        fileName, _ = QFileDialog.getOpenFileName(self, "Open PDF", "", "PDF Files (*.pdf)")
        if fileName:
            self.loadPDF(fileName)

    def reloadOriginal(self):
        if self.is_processing:
            return False
        if self.pdf_doc is None or not self.original_pdf_path:
            QMessageBox.information(self, "No PDF", "Open a PDF before reloading the original.")
            return False

        if self._has_document_edits():
            response = QMessageBox.question(
                self,
                "Reload original PDF?",
                "Discard all edits and reload the originally opened PDF from disk?",
                QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if response != QMessageBox.StandardButton.Discard:
                return False

        return self.loadPDF(self.original_pdf_path, confirm_discard=False)

    def loadPDF(self, pdf_path, confirm_discard=True):
        if self.is_processing:
            self._status_bar.showMessage(
                "Wait for the current operation to finish before opening another PDF.",
                6000,
            )
            return False

        new_document = None
        try:
            with open(pdf_path, "rb") as source_file:
                source_bytes = source_file.read()
            new_document = fitz.open("pdf", source_bytes)
            if new_document.needs_pass:
                raise ValueError("Password-protected PDFs are not supported yet.")
            if len(new_document) == 0:
                raise ValueError("The PDF contains no pages.")
        except Exception as error:
            LOGGER.info("Failed to load PDF %s", pdf_path, exc_info=True)
            if new_document is not None:
                new_document.close()
            QMessageBox.critical(self, "Error", f"Failed to load PDF: {error}")
            return False

        if confirm_discard and not self._confirm_discard_changes():
            new_document.close()
            return False

        old_document = self.pdf_doc
        self.pdf_doc = new_document
        self.pdf_path = os.path.abspath(pdf_path)
        self.original_pdf_path = self.pdf_path
        self.source_sha256 = sha256_bytes(source_bytes)
        self.active_crop_info = None
        self.preview_page_num = None
        self._selection_before_preview = None
        with QSignalBlocker(self.cover_scope_combo):
            self.cover_scope_combo.setCurrentIndex(0)
        self.rotation_scope_combo.setCurrentIndex(0)
        self.pending_status_message = ""
        self.undo_store.clear()
        self.page_map = list(range(len(self.pdf_doc)))
        self.original_page_count = len(self.pdf_doc)
        self.cover_operations = []
        self.rotation_operations = []
        self.page_crop_overrides = {}
        self.selected_pages = set()
        self.selection_anchor = None
        self.is_dirty = False
        with QSignalBlocker(self.crop_page_override_checkbox):
            self.crop_page_override_checkbox.setChecked(False)
        with QSignalBlocker(self.cover_page_override_checkbox):
            self.cover_page_override_checkbox.setChecked(False)
        with QSignalBlocker(self.rotation_page_override_checkbox):
            self.rotation_page_override_checkbox.setChecked(False)
        with QSignalBlocker(self.rotation_angle_spin):
            self.rotation_angle_spin.setValue(0.0)
        self._rotation_preview_angle = 0.0

        for view in [self.single_view, self.odd_view, self.even_view]:
            view.clearScene()

        if old_document is not None:
            old_document.close()
        self.setActiveTool("crop")
        self.reloadImages()
        return True

    def retryPreviews(self, *_args):
        pages = None
        if isinstance(self.images, CachedImages):
            pages = set(range(len(self.images))) - self.images.ready_pages
        self.reloadImages(pages)

    def reloadImages(self, page_numbers=None):
        if self.pdf_doc is None or self.is_processing:
            return
        num_pages = len(self.pdf_doc)
        if num_pages == 0:
            return
        requested_pages = (
            set(range(num_pages))
            if page_numbers is None
            else {int(page_num) for page_num in page_numbers}
        )
        if any(page_num < 0 or page_num >= num_pages for page_num in requested_pages):
            raise ValueError("A requested preview page is outside the document.")
        try:
            pdf_bytes = self.pdf_doc.tobytes(no_new_id=True)
        except Exception as error:
            self.renderingError(self._operation_id, str(error))
            return

        preserve = None
        dimensions = [(0, 0)] * num_pages
        if isinstance(self.images, CachedImages) and len(self.images) == num_pages:
            dimensions = list(self.images.dimensions)
            if page_numbers is not None:
                preserve = {page: page for page in range(num_pages) if page not in requested_pages}
        generation = self.preview_cache.begin_generation(num_pages, preserve=preserve)
        self.images = CachedImages(
            self.preview_cache, generation, dimensions, self._queue_cache_error
        )
        self._preview_frame = None
        self._rotation_preview_angle = 0.0
        self._previews_incomplete = True
        self._processing_kind = "render"
        self._operation_cancel_token = CancellationToken()
        self.operation_progress.setRange(0, num_pages)
        self.operation_progress.setValue(0)
        self.invalidate_pixmap_cache()
        self._operation_id += 1
        operation_id = self._operation_id
        self.pages_rendered = 0
        self._pending_render_pages = set(range(num_pages))
        self.setUIProcessing(True)
        self.updateThumbnails()
        for view in (self.single_view, self.odd_view, self.even_view):
            selection = self._selection_copy(view)
            view.clearScene()
            if selection is not None:
                view.setSelection(selection, notify=False)
        self._status_bar.showMessage(f"Rendering page previews: 0/{num_pages}...")

        worker = RenderAllPagesWorker(
            pdf_bytes,
            num_pages,
            self.active_crop_info,
            page_numbers=requested_pages,
            cancel_token=self._operation_cancel_token,
            cache=self.preview_cache,
            generation=generation,
        )
        worker.signals.prepared.connect(
            lambda layout, operation_id=operation_id: self.previewLayoutPrepared(
                operation_id, layout
            )
        )
        worker.signals.preview_ready.connect(
            lambda frame, operation_id=operation_id: self.previewReady(operation_id, frame)
        )
        worker.signals.result.connect(
            lambda result, operation_id=operation_id: self.pageRendered(operation_id, result)
        )
        worker.signals.error.connect(
            lambda error, operation_id=operation_id: self.renderingError(operation_id, error)
        )
        worker.signals.finished.connect(
            lambda operation_id=operation_id: self.processingFinished(operation_id)
        )
        self._connect_worker_progress(worker, operation_id)
        self.threadpool.start(worker)

    def _accept_render_event(self, operation_id, generation):
        return (
            operation_id == self._operation_id
            and self.is_processing
            and self._processing_kind == "render"
            and not self._cancellation_requested()
            and generation == self.preview_cache.generation
        )

    def previewLayoutPrepared(self, operation_id, layout):
        if not isinstance(layout, PreviewLayout) or not self._accept_render_event(
            operation_id, layout.generation
        ):
            return
        self.images = CachedImages(
            self.preview_cache, layout.generation, layout.dimensions, self._queue_cache_error
        )
        self.updateThumbnails()

    def pageRendered(self, operation_id, result):
        page_num, info = result
        if (
            not isinstance(info, RasterInfo)
            or not self._accept_render_event(operation_id, info.generation)
            or page_num not in self._pending_render_pages
        ):
            return
        self._pending_render_pages.remove(page_num)
        self.pages_rendered += 1
        self.updateThumbnails([page_num])
        self._status_bar.showMessage(
            f"Rendering page previews: {self.pages_rendered}/{len(self.images)}..."
        )

    def previewReady(self, operation_id, frame):
        if not isinstance(frame, PreviewFrame) or not self._accept_render_event(
            operation_id, frame.generation
        ):
            return
        try:
            data = self.preview_cache.read_asset(frame.generation, OVERLAY_ASSET)
            if data is None:
                return
            all_pages, odd_pages, even_pages = decode_overlay(data)
        except RasterCacheError as error:
            self._queue_cache_error(frame.generation, -1, str(error))
            return
        self._preview_frame = frame
        self.single_view_pixmap_cache = QPixmap.fromImage(all_pages)
        self.odd_view_pixmap_cache = QPixmap.fromImage(odd_pages)
        self.even_view_pixmap_cache = (
            QPixmap.fromImage(even_pages) if frame.has_even_pages else None
        )
        if self.preview_page_num is None:
            self.updateOverlay()

    def _queue_cache_error(self, generation, page_num, message):
        if generation != self.preview_cache.generation or self.preview_cache.closed:
            return
        if self._cache_error_pending:
            return
        self._cache_error_pending = True
        if self.is_processing:
            self._failed_operation_id = self._operation_id

        def report():
            self._cache_error_pending = False
            if generation != self.preview_cache.generation or self.preview_cache.closed:
                return
            LOGGER.warning("Temporary preview unavailable: %s", message)
            self._previews_incomplete = True
            if page_num >= 0:
                self.updateThumbnails([page_num])
            self.updateActionState()
            self._status_bar.showMessage(
                "A temporary preview is unavailable. Retry previews to restore it."
            )

        QTimer.singleShot(0, report)

    def _page_preview_ready(self, page_num):
        if not 0 <= page_num < len(self.images):
            return False
        if isinstance(self.images, CachedImages):
            return self.images.has_page(page_num)
        return self.images[page_num] is not None

    @staticmethod
    def _selection_copy(view):
        selection = view.getSelectionRect()
        return QRectF(selection) if selection else None

    @staticmethod
    def _fit_view(view):
        scene_rect = view.sceneRect()
        if not scene_rect.isEmpty():
            view.fitInView(scene_rect, Qt.AspectRatioMode.KeepAspectRatio)

    def _set_view_pixmap(self, view, pixmap, selection=None, logical_dimensions=None):
        view.clearScene()
        if pixmap is None or pixmap.isNull():
            return
        item = view.scene.addPixmap(pixmap)
        width, height = logical_dimensions or (pixmap.width(), pixmap.height())
        item.setTransform(QTransform.fromScale(width / pixmap.width(), height / pixmap.height()))
        view.setSceneRect(QRectF(0, 0, width, height))
        self.view_stack_layout.activate()
        self._fit_view(view)
        if selection:
            view.setSelection(selection, notify=False)

    def _rotation_preview_targets(self):
        if abs(self._rotation_preview_angle) < 0.01:
            return set()
        return set(self._rotation_target_pages())

    def _preview_image(self, page_num, image):
        if page_num not in self._rotation_preview_targets():
            return image
        image = image.transformed(
            QTransform().rotate(self._rotation_preview_angle),
            Qt.TransformationMode.SmoothTransformation,
        )
        if max(image.width(), image.height()) > DEFAULT_MAX_RASTER_SIDE:
            image = image.scaled(
                DEFAULT_MAX_RASTER_SIDE,
                DEFAULT_MAX_RASTER_SIDE,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        return image

    def _cached_overlay_pixmaps(self):
        assert isinstance(self.images, CachedImages)
        targets = self._rotation_preview_targets()
        if not targets:
            dimensions = self._preview_frame.logical_dimensions if self._preview_frame else None
            return (
                self.single_view_pixmap_cache,
                self.odd_view_pixmap_cache,
                self.even_view_pixmap_cache,
                dimensions,
            )
        dimensions = [
            rotated_dimensions(size, self._rotation_preview_angle) if page in targets else size
            for page, size in enumerate(self.images.dimensions)
        ]
        overlay = StreamingOverlay(dimensions)
        for page_num in range(len(self.images)):
            image = self.images[page_num]
            if image is not None:
                overlay.add(page_num, self._preview_image(page_num, image))
        return (
            QPixmap.fromImage(overlay.all_pages),
            QPixmap.fromImage(overlay.odd_pages),
            QPixmap.fromImage(overlay.even_pages) if len(self.images) > 1 else None,
            overlay.logical_dimensions,
        )

    @staticmethod
    def _compose_images(images, canvas_dims=None):
        images = [image for image in images if image is not None and not image.isNull()]
        if not images:
            return None
        if canvas_dims is None:
            canvas_dims = (
                max(image.width() for image in images),
                max(image.height() for image in images),
            )
        width, height = canvas_dims
        base = QImage(width, height, QImage.Format.Format_ARGB32)
        base.fill(Qt.GlobalColor.transparent)
        painter = QPainter(base)
        # White page backgrounds must not erase marks from earlier pages. Darken
        # preserves the ink from every page and makes the result order independent.
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Darken)
        for image in images:
            painter.drawImage((width - image.width()) // 2, (height - image.height()) // 2, image)
        painter.end()
        return QPixmap.fromImage(base)

    def showSinglePagePreview(self, page_num):
        self.single_view.show()
        self.odd_view.hide()
        self.even_view.hide()

        if 0 <= page_num < len(self.images):
            image = self.images[page_num]
            if image is None or image.isNull():
                return
            selection = self._selection_copy(self.single_view)
            pixmap = QPixmap.fromImage(self._preview_image(page_num, image))
            dimensions = None
            if isinstance(self.images, CachedImages):
                dimensions = self.images.dimensions[page_num]
                if page_num in self._rotation_preview_targets():
                    dimensions = rotated_dimensions(dimensions, self._rotation_preview_angle)
            self._set_view_pixmap(self.single_view, pixmap, selection, dimensions)

    def updateOverlay(self):
        if not self.images:
            return

        if self.preview_page_num is not None:
            self.showSinglePagePreview(self.preview_page_num)
            return

        if self.view_mode == "all":
            self.single_view.show()
            self.odd_view.hide()
            self.even_view.hide()
            self.updateSingleViewOverlay()
        else:
            self.single_view.hide()
            self.odd_view.show()
            self.even_view.show()
            self.updateSplitViewOverlay()

    def _restore_active_crop_selections(self):
        """Restore the applied crop outline after refreshed page geometry is rendered."""
        if self.pdf_doc is None or not self.active_crop_info or not self.images:
            return

        crop_rects = self.active_crop_info.get("rects", {})
        if not crop_rects:
            return

        def scene_rect(page_num, canvas_dims):
            if not self._page_preview_ready(page_num):
                return None
            crop_rect = crop_rects.get(page_num)
            if crop_rect is None:
                return None
            return self._pdf_rect_to_scene_rect(crop_rect, page_num, canvas_dims)

        try:
            if self.preview_page_num is not None:
                selection = scene_rect(
                    self.preview_page_num,
                    self._page_canvas_dimensions(self.preview_page_num),
                )
                if selection:
                    self.single_view.setSelection(selection, notify=False)
                return

            stack_canvas = self._stack_canvas_dimensions()
            if self.view_mode == "all":
                for page_num in sorted(crop_rects):
                    selection = scene_rect(int(page_num), stack_canvas)
                    if selection:
                        self.single_view.setSelection(selection, notify=False)
                        break
                return

            for parity, view in ((0, self.odd_view), (1, self.even_view)):
                for page_num in range(parity, len(self.images), 2):
                    selection = scene_rect(page_num, stack_canvas)
                    if selection:
                        view.setSelection(selection, notify=False)
                        break
        except (IndexError, ValueError):
            LOGGER.warning("Could not restore the active crop outline.", exc_info=True)

    def updateSingleViewOverlay(self):
        if not self.images:
            return

        selection = self._selection_copy(self.single_view)

        if isinstance(self.images, CachedImages):
            all_pages, _odd, _even, dimensions = self._cached_overlay_pixmaps()
            self._set_view_pixmap(self.single_view, all_pages, selection, dimensions)
            return

        if self._rotation_preview_targets():
            preview_images = [
                self._preview_image(page_num, image)
                for page_num, image in enumerate(self.images)
                if image is not None
            ]
            self._set_view_pixmap(
                self.single_view,
                self._compose_images(preview_images),
                selection,
            )
            return

        if self.single_view_pixmap_cache is None:
            self.single_view_pixmap_cache = self._compose_images(self.images)

        self._set_view_pixmap(self.single_view, self.single_view_pixmap_cache, selection)

    def updateSplitViewOverlay(self):
        if not self.images:
            return

        odd_selection = self._selection_copy(self.odd_view)
        even_selection = self._selection_copy(self.even_view)

        if isinstance(self.images, CachedImages):
            _all, odd_pages, even_pages, dimensions = self._cached_overlay_pixmaps()
            self._set_view_pixmap(self.odd_view, odd_pages, odd_selection, dimensions)
            self._set_view_pixmap(self.even_view, even_pages, even_selection, dimensions)
            return

        if self._rotation_preview_targets():
            preview_images = {
                page_num: self._preview_image(page_num, image)
                for page_num, image in enumerate(self.images)
                if image is not None
            }
            canvas_dims = (
                max(image.width() for image in preview_images.values()),
                max(image.height() for image in preview_images.values()),
            )
            self._set_view_pixmap(
                self.odd_view,
                self._compose_images(
                    [preview_images[page_num] for page_num in preview_images if page_num % 2 == 0],
                    canvas_dims,
                ),
                odd_selection,
            )
            even_images = [
                preview_images[page_num] for page_num in preview_images if page_num % 2 == 1
            ]
            if even_images:
                self._set_view_pixmap(
                    self.even_view,
                    self._compose_images(even_images, canvas_dims),
                    even_selection,
                )
            else:
                self.even_view.clearScene()
            return

        # Find maximum dimensions across ALL pages to ensure consistent canvas size
        valid_images = [img for img in self.images if img]
        if not valid_images:
            return
        max_width = max(img.width() for img in valid_images)
        max_height = max(img.height() for img in valid_images)

        # Process odd pages
        odd_pages = [img for img in self.images[::2] if img]
        if odd_pages:
            if self.odd_view_pixmap_cache is None:
                self.odd_view_pixmap_cache = self._compose_images(
                    odd_pages, (max_width, max_height)
                )

            self._set_view_pixmap(self.odd_view, self.odd_view_pixmap_cache, odd_selection)
        else:
            self.odd_view.clearScene()

        # Process even pages
        even_pages = [img for img in self.images[1::2] if img]
        if even_pages:
            if self.even_view_pixmap_cache is None:
                self.even_view_pixmap_cache = self._compose_images(
                    even_pages, (max_width, max_height)
                )

            self._set_view_pixmap(self.even_view, self.even_view_pixmap_cache, even_selection)
        else:
            self.even_view.clearScene()

    def _thumbnail_image(self, page_num):
        if isinstance(self.images, CachedImages):
            return self.images.thumbnail(page_num)
        return self.images[page_num]

    def updateThumbnails(self, page_numbers=None):
        if page_numbers is None or self.scroll_area.pages.rowCount() != len(self.images):
            self.scroll_area.pages.set_source(
                len(self.images), self._thumbnail_image, self._page_preview_ready
            )
        else:
            self.scroll_area.pages.update_pages(page_numbers)
        self._sync_thumbnail_selection()

    def getSelectedPages(self):
        return sorted(self.selected_pages)

    def _sync_thumbnail_selection(self):
        self.scroll_area.pages.set_state(
            self.selected_pages,
            self.preview_page_num,
            self.pdf_doc is not None and not self.is_processing and not self._previews_incomplete,
        )

    def handleThumbnailSelection(self, page_num, modifiers, toggle=False):
        if self.is_processing:
            return

        page_num = int(page_num)
        modifiers = modifiers or Qt.KeyboardModifier.NoModifier
        control = bool(
            modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier)
        )
        shift = bool(modifiers & Qt.KeyboardModifier.ShiftModifier)

        if shift and self.selection_anchor is not None:
            start, end = sorted((self.selection_anchor, page_num))
            range_selection = set(range(start, end + 1))
            if control:
                self.selected_pages.update(range_selection)
            else:
                self.selected_pages = range_selection
        elif control or toggle:
            if page_num in self.selected_pages:
                self.selected_pages.remove(page_num)
            else:
                self.selected_pages.add(page_num)
            self.selection_anchor = page_num
        else:
            self.selected_pages = {page_num}
            self.selection_anchor = page_num

        self._sync_thumbnail_selection()
        self.updateActionState()
        count = len(self.selected_pages)
        self._status_bar.showMessage(
            f"{count} page{'s' if count != 1 else ''} selected. "
            "Use the checkboxes or Ctrl to toggle pages; Shift selects a range.",
            6000,
        )

    def dragEnterEvent(self, event):
        if self.is_processing:
            event.ignore()
            return
        try:
            mime_data = event.mimeData()
            if mime_data.hasUrls():
                for url in mime_data.urls():
                    file_path = url.toLocalFile()
                    if file_path.lower().endswith(".pdf"):
                        event.accept()
                        return
            event.ignore()
        except Exception:
            LOGGER.exception("Failed to inspect a drag-enter event.")
            event.ignore()

    def dragMoveEvent(self, event):
        if self.is_processing:
            event.ignore()
            return
        try:
            mime_data = event.mimeData()
            if mime_data.hasUrls():
                for url in mime_data.urls():
                    if url.toLocalFile().lower().endswith(".pdf"):
                        event.accept()
                        return
            event.ignore()
        except Exception:
            LOGGER.exception("Failed to inspect a drag-move event.")
            event.ignore()

    def dropEvent(self, event):
        if self.is_processing:
            event.ignore()
            self._status_bar.showMessage(
                "Wait for the current operation to finish before opening another PDF.",
                6000,
            )
            return
        try:
            mime_data = event.mimeData()
            if mime_data.hasUrls():
                for url in mime_data.urls():
                    file_path = url.toLocalFile()
                    if file_path.lower().endswith(".pdf"):
                        if self.loadPDF(file_path):
                            event.accept()
                        else:
                            event.ignore()
                        return
            event.ignore()
        except Exception:
            LOGGER.exception("Failed to process a PDF drop event.")
            event.ignore()

    def _current_image_dimensions(self):
        if isinstance(self.images, CachedImages):
            return list(self.images.dimensions)
        return [(image.width(), image.height()) if image else (0, 0) for image in self.images]

    def _page_canvas_dimensions(self, page_num):
        dimensions = self._current_image_dimensions()[int(page_num)]
        if not all(dimensions):
            raise ValueError("The selected page has no renderable preview.")
        return dimensions

    def _stack_canvas_dimensions(self):
        valid_dims = [
            dimensions for dimensions in self._current_image_dimensions() if all(dimensions)
        ]
        if not valid_dims:
            raise ValueError("No page previews are available.")
        return max(width for width, _ in valid_dims), max(height for _, height in valid_dims)

    def _canvas_dimensions(self, page_num):
        if self.preview_page_num is not None:
            return self._page_canvas_dimensions(page_num)
        return self._stack_canvas_dimensions()

    def _visible_pdf_rect_for_page(self, page_num):
        if self.active_crop_info:
            crop_rect = self.active_crop_info.get("rects", {}).get(page_num)
            if crop_rect:
                return crop_rect
        return self.pdf_doc[page_num].cropbox

    def _scene_rect_to_pdf_rect(self, scene_rect, page_num, canvas_dims=None):
        image_dims = self._current_image_dimensions()
        return scene_rect_to_pdf_coords(
            scene_rect,
            image_dims[page_num],
            canvas_dims or self._canvas_dimensions(page_num),
            self.pdf_doc[page_num],
            self._visible_pdf_rect_for_page(page_num),
        )

    def _pdf_rect_to_scene_rect(self, pdf_rect, page_num, canvas_dims=None):
        image_dims = self._current_image_dimensions()
        return pdf_rect_to_scene_coords(
            pdf_rect,
            image_dims[page_num],
            canvas_dims or self._canvas_dimensions(page_num),
            self.pdf_doc[page_num],
            self._visible_pdf_rect_for_page(page_num),
        )

    def cropSelection(self):
        if self.is_processing or self.pdf_doc is None:
            return
        if abs(self._rotation_preview_angle) >= 0.01:
            QMessageBox.information(
                self,
                "Apply Rotation First",
                "Apply or clear the rotation preview before applying a crop.",
            )
            return

        scene_rects_by_page = {}
        if self.view_mode == "all":
            scene_rect = (
                self._selection_before_preview
                if self.preview_page_num is not None
                else self.single_view.getSelectionRect()
            )
            if not scene_rect:
                QMessageBox.warning(self, "Warning", "Please draw a crop box first.")
                return
            for page_num in range(len(self.pdf_doc)):
                scene_rects_by_page[page_num] = scene_rect
        else:
            odd_rect = self.odd_view.getSelectionRect()
            even_rect = self.even_view.getSelectionRect()
            if not (odd_rect or even_rect):
                QMessageBox.warning(self, "Warning", "Please draw at least one crop box.")
                return
            fallback_rect = odd_rect or even_rect
            odd_rect = odd_rect or fallback_rect
            even_rect = even_rect or fallback_rect
            if odd_rect:
                for i in range(0, len(self.pdf_doc), 2):
                    scene_rects_by_page[i] = odd_rect
            if even_rect:
                for i in range(1, len(self.pdf_doc), 2):
                    scene_rects_by_page[i] = even_rect

        if not scene_rects_by_page:
            QMessageBox.warning(
                self,
                "Warning",
                "No pages in the current view have a crop box.",
            )
            return

        try:
            stack_canvas = self._stack_canvas_dimensions()
            crop_rects = {
                int(page_num): rect_to_tuple(
                    self._scene_rect_to_pdf_rect(scene_rect, page_num, stack_canvas)
                )
                for page_num, scene_rect in scene_rects_by_page.items()
            }
            crop_rects.update(
                {
                    int(page_num): rect_to_tuple(rect)
                    for page_num, rect in self.page_crop_overrides.items()
                    if 0 <= int(page_num) < len(self.pdf_doc)
                }
            )
        except (IndexError, ValueError) as error:
            QMessageBox.warning(self, "Invalid Crop", f"{error!s}")
            return

        self.pushUndo(include_pdf=False)
        retained_rects = (
            dict(self.active_crop_info.get("rects", {})) if self.active_crop_info else {}
        )
        retained_rects.update(crop_rects)
        missing_pages = set(range(len(self.pdf_doc))) - set(retained_rects)
        if missing_pages:
            if self.undo_stack:
                self._discardLastUndoSnapshot()
            QMessageBox.warning(
                self,
                "Incomplete Crop",
                "Draw a crop box for the stack before adding per-page overrides. "
                "A crop must resolve to every page.",
            )
            return
        self.active_crop_info = {
            "rects": retained_rects,
            "view_mode": self.view_mode,
            "image_dims": (
                list(self.active_crop_info.get("image_dims", []))
                if self.active_crop_info
                else self._current_image_dimensions()
            ),
        }
        self._refresh_dirty_state()

        self.pending_status_message = (
            f"Crop preview applied to {len(crop_rects)} page{'s' if len(crop_rects) != 1 else ''}."
        )
        self.page_crop_overrides.clear()
        with QSignalBlocker(self.crop_page_override_checkbox):
            self.crop_page_override_checkbox.setChecked(False)
        self.clearAllSelections()
        self.reloadImages(set(crop_rects))

    def _target_pages_for_rectangle_request(self):
        return self._cover_target_pages()

    def handleCoverRequest(self, rect):
        if self.is_processing or self.pdf_doc is None:
            return

        target_pages = self._target_pages_for_rectangle_request()
        if not target_pages:
            self._status_bar.showMessage("The selected Cover scope contains no pages.", 6000)
            return
        target = self._cover_target_description(target_pages)
        self._status_bar.showMessage(f"Adding cover to {target}; existing covers remain.")
        self.applyCover(rect, target_pages)

    def handleWhiteoutRequest(self, rect):
        """Compatibility alias for integrations using the former tool name."""
        self.handleCoverRequest(rect)

    def applyCover(self, rect, target_pages):
        """Draw a non-destructive visual cover on the requested pages."""
        self._apply_cover_operation(rect, target_pages)

    def applyWhiteout(self, rect, target_pages):
        """Compatibility alias for integrations using the former tool name."""
        self.applyCover(rect, target_pages)

    def _apply_cover_operation(self, rect, target_pages):
        target_pages = tuple(sorted({int(page_num) for page_num in target_pages}))
        if not target_pages:
            return
        try:
            pdf_rects = {
                page_num: self._scene_rect_to_pdf_rect(rect, page_num) for page_num in target_pages
            }
        except (IndexError, ValueError) as error:
            QMessageBox.warning(self, "Invalid Selection", f"{error!s}")
            return

        snapshot = self.pushUndo()
        if snapshot is None:
            return
        try:
            target = self._cover_target_description(target_pages)
            self._status_bar.showMessage(f"Adding cover to {target}; existing covers remain.")

            for page_num in target_pages:
                page = self.pdf_doc[page_num]
                pdf_rect = pdf_rects[page_num]
                original_page = (
                    self.page_map[page_num] if page_num < len(self.page_map) else page_num
                )
                operation = {
                    "output_page": page_num + 1,
                    "original_page": original_page + 1,
                    "rect": [round(float(value), 3) for value in pdf_rect],
                }
                # Our crop rectangles include the CropBox offset; drawing APIs
                # use unrotated coordinates relative to the existing CropBox.
                position = page.cropbox_position
                drawing_rect = fitz.Rect(
                    pdf_rect.x0 - position.x,
                    pdf_rect.y0 - position.y,
                    pdf_rect.x1 - position.x,
                    pdf_rect.y1 - position.y,
                )
                # PyMuPDF's drawing transform differs for rotated, offset
                # CropBoxes. Draw with rotation cleared, then restore metadata.
                rotation = page.rotation
                try:
                    if rotation:
                        page.set_rotation(0)
                    page.draw_rect(
                        drawing_rect,
                        color=self.cover_color,
                        fill=self.cover_color,
                        width=0,
                    )
                finally:
                    if rotation:
                        page.set_rotation(rotation)
                operation["color"] = [round(float(value), 4) for value in self.cover_color]
                self.cover_operations.append(operation)

            self.pending_status_message = f"Cover added to {target}; existing covers remain."
            self._refresh_dirty_state()
            self.reloadImages(target_pages)
        except Exception as error:
            LOGGER.exception("Failed to apply a Cover operation.")
            restored = self._rollbackUndoSnapshot(snapshot)
            if restored and not self.is_processing:
                self.reloadImages()
            recovery = (
                "The previous document state was restored."
                if restored
                else "Automatic recovery failed; use Undo to restore the previous state."
            )
            QMessageBox.critical(
                self,
                "Error",
                f"Failed to apply cover: {error!s}\n\n{recovery}",
            )

    def deleteSelectedPages(self):
        if self.pdf_doc is None:
            QMessageBox.warning(self, "Warning", "No PDF is open.")
            return

        selected_pages = sorted(self.getSelectedPages(), reverse=True)
        if not selected_pages:
            QMessageBox.warning(self, "Warning", "Please select pages to delete.")
            return
        if len(selected_pages) >= len(self.pdf_doc):
            QMessageBox.warning(self, "Warning", "A PDF must retain at least one page.")
            return

        snapshot = self.pushUndo()
        if snapshot is None:
            return
        try:
            self.invalidate_pixmap_cache()
            old_canvas = self._stack_canvas_dimensions()

            deleted_set = set(selected_pages)
            self.active_crop_info = remap_crop_info_after_deletions(
                self.active_crop_info,
                deleted_set,
            )
            self.page_crop_overrides = remap_page_mapping_after_deletions(
                self.page_crop_overrides,
                deleted_set,
            )
            if self.preview_page_num is not None:
                remapped_preview = remap_page_indices_after_deletions(
                    {self.preview_page_num},
                    deleted_set,
                )
                self.preview_page_num = next(iter(remapped_preview), None)
                if self.preview_page_num is None:
                    with QSignalBlocker(self.crop_page_override_checkbox):
                        self.crop_page_override_checkbox.setChecked(False)
                    with QSignalBlocker(self.cover_page_override_checkbox):
                        self.cover_page_override_checkbox.setChecked(False)
                    with QSignalBlocker(self.rotation_page_override_checkbox):
                        self.rotation_page_override_checkbox.setChecked(False)

            for page_num in selected_pages:
                self.pdf_doc.delete_page(page_num)
                if isinstance(self.images, list):
                    self.images.pop(page_num)
                self.page_map.pop(page_num)
            if isinstance(self.images, CachedImages):
                self.images = self.images.without_pages(deleted_set)
                self._preview_frame = None

            new_canvas = self._stack_canvas_dimensions()
            offset_x = (new_canvas[0] - old_canvas[0]) / 2
            offset_y = (new_canvas[1] - old_canvas[1]) / 2
            if offset_x or offset_y:
                for view in (self.odd_view, self.even_view):
                    selection = view.getSelectionRect()
                    if selection:
                        view.setSelection(selection.translated(offset_x, offset_y), notify=False)
                if self._selection_before_preview:
                    self._selection_before_preview.translate(offset_x, offset_y)
                elif self.preview_page_num is None and self.view_mode == "all":
                    selection = self.single_view.getSelectionRect()
                    if selection:
                        self.single_view.setSelection(
                            selection.translated(offset_x, offset_y), notify=False
                        )

            if (
                self.preview_page_num is None
                and self.view_mode == "all"
                and self._selection_before_preview
            ):
                self.single_view.setSelection(self._selection_before_preview, notify=False)
                self._selection_before_preview = None

            self.selected_pages = set()
            self.selection_anchor = None
            self._refresh_dirty_state()
            self.updateThumbnails()
            self.updateOverlay()
            if self.preview_page_num is not None:
                self._set_preview_crop_selection(self.preview_page_num)
            self.updateActionState()
            message = (
                f"Deleted {len(selected_pages)} page{'s' if len(selected_pages) != 1 else ''}."
            )
            if isinstance(self.images, CachedImages):
                self.pending_status_message = message
                self.reloadImages(set())
            else:
                self._status_bar.showMessage(message, 6000)
        except Exception as error:
            LOGGER.exception("Failed to delete selected pages.")
            restored = self._rollbackUndoSnapshot(snapshot)
            if restored and not self.is_processing:
                self.reloadImages()
            recovery = (
                "The previous document state was restored."
                if restored
                else "Automatic recovery failed; use Undo to restore the previous state."
            )
            QMessageBox.critical(
                self,
                "Error",
                f"Failed to delete pages: {error!s}\n\n{recovery}",
            )

    def savePDF(self):
        if self.is_processing or self.pdf_doc is None:
            return
        if len(self.pdf_doc) == 0:
            QMessageBox.warning(self, "Cannot Save", "A PDF must contain at least one page.")
            return

        if self.save_directory:
            if self.save_filename:
                save_path = os.path.join(self.save_directory, self.save_filename)
            else:
                original_name = os.path.basename(self.original_pdf_path or self.pdf_path)
                base_name = os.path.splitext(original_name)[0]
                save_path = os.path.join(self.save_directory, f"{base_name}_modified.pdf")
        else:
            save_path, _ = QFileDialog.getSaveFileName(self, "Save PDF", "", "PDF Files (*.pdf)")

        if not save_path:
            return
        if not save_path.lower().endswith(".pdf"):
            save_path = f"{save_path}.pdf"

        try:
            pdf_bytes = self.pdf_doc.tobytes(no_new_id=True)
        except Exception as error:
            QMessageBox.critical(self, "Error", f"Failed to prepare PDF for saving: {error}")
            return

        self._processing_kind = "save"
        self._operation_cancel_token = None
        self.operation_progress.setRange(0, 0)
        self.setUIProcessing(True)
        self._operation_id += 1
        operation_id = self._operation_id
        self._status_bar.showMessage("Saving PDF and provenance manifest...")
        fast_save_enabled = self.fast_save_action.isChecked()
        deflate_enabled = not fast_save_enabled
        garbage_level = 1 if fast_save_enabled else 2
        manifest_path = self.manifest_path or f"{save_path}.pycroppdf.json"
        worker = SaveWorker(
            pdf_bytes,
            save_path,
            self.active_crop_info,
            deflate=deflate_enabled,
            garbage=garbage_level,
            source_path=self.original_pdf_path or self.pdf_path,
            manifest_path=manifest_path,
            page_map=self.page_map,
            original_page_count=self.original_page_count,
            rotations=self.rotation_operations,
            whiteouts=self.cover_operations,
            source_sha256=self.source_sha256,
        )
        worker.signals.result.connect(
            lambda result, operation_id=operation_id: self.saveFinished(operation_id, result)
        )
        worker.signals.error.connect(
            lambda error, operation_id=operation_id: self.processingError(operation_id, error)
        )
        worker.signals.finished.connect(
            lambda operation_id=operation_id: self.processingFinished(operation_id)
        )
        self.threadpool.start(worker)

    def printPDF(self):
        source = self.pdf_doc
        if self.is_processing or source is None or not len(source):
            return
        if not QPrinterInfo.availablePrinterNames():
            QMessageBox.information(
                self, "No Printers", "Add a printer in your system settings and try again."
            )
            return

        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        printer.setDocName(os.path.basename(self.original_pdf_path or self.pdf_path or "PyCropPDF"))
        dialog = QPrintDialog(printer, self)
        dialog.setMinMax(1, len(source))
        dialog.setOption(QPrintDialog.PrintDialogOption.PrintPageRange, len(source) > 1)
        dialog.setOption(QPrintDialog.PrintDialogOption.PrintToFile, False)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        dialog.deleteLater()
        if not accepted:
            return

        crop_info = clone_crop_info(self.active_crop_info)

        def render_job():
            with fitz.open("pdf", source.tobytes(no_new_id=True)) as snapshot:
                apply_pending_crops(snapshot, crop_info)
                yield from iter_print_pages(printer, snapshot)

        job = render_job()
        self._operation_id += 1
        operation_id = self._operation_id
        self._processing_kind = "print"
        self._operation_cancel_token = CancellationToken()
        self.operation_progress.setRange(0, 0)
        self.setUIProcessing(True)
        self._status_bar.showMessage("Preparing print job...")

        timer = QTimer(self)
        timer.setSingleShot(True)

        def print_next_page():
            try:
                if not self._cancellation_requested():
                    completed, total = next(job)
                    self.processingProgress(operation_id, completed, total)
                    if completed < total:
                        timer.start(0)
                        return
                    self.pending_status_message = "Print job sent."
                job.close()
            except Exception as error:
                with suppress(Exception):
                    job.close()
                self.processingError(operation_id, str(error))
            timer.deleteLater()
            self.processingFinished(operation_id)

        # Qt paints to the printer on the GUI thread. Yield to the event loop
        # between pages so progress and cancellation can be handled.
        timer.timeout.connect(print_next_page)
        timer.start(0)

    def updateActionState(self):
        has_document = self.pdf_doc is not None and (
            len(self.images) > 0 if self.is_processing else len(self.pdf_doc) > 0
        )
        available = has_document and not self.is_processing
        previews_available = available and not self._previews_incomplete
        coordinate_tools_available = previews_available and abs(self._rotation_preview_angle) < 0.01
        for view in (self.single_view, self.odd_view, self.even_view):
            view.setEnabled(previews_available)
        self.scroll_area.setEnabled(
            has_document and (not self.is_processing or self._processing_kind == "render")
        )
        self._sync_thumbnail_selection()
        self.crop_tool_btn.setEnabled(coordinate_tools_available)
        self._updateCropToolIndicator(coordinate_tools_available)
        cover_available = coordinate_tools_available
        self.cover_tool_btn.setEnabled(cover_available)
        self.cover_color_btn.setEnabled(cover_available)
        self.pick_cover_color_btn.setEnabled(cover_available)
        self.cover_scope_combo.setEnabled(
            cover_available and not self._per_page_cover_override_enabled()
        )
        self.cover_page_override_checkbox.setEnabled(
            cover_available and self.preview_page_num is not None
        )
        self.crop_btn.setEnabled(coordinate_tools_available and self.active_tool == "crop")
        self.reset_crop_btn.setEnabled(available and bool(self.active_crop_info))
        rotation_available = available
        self.crop_page_override_checkbox.setEnabled(
            coordinate_tools_available and self.preview_page_num is not None
        )
        self.rotation_page_override_checkbox.setEnabled(
            rotation_available and self.preview_page_num is not None
        )
        self.rotation_scope_combo.setEnabled(
            rotation_available and not self._per_page_rotation_override_enabled()
        )
        self.rotate_left_btn.setEnabled(rotation_available and bool(self._rotation_target_pages()))
        self.rotate_right_btn.setEnabled(rotation_available and bool(self._rotation_target_pages()))
        self.rotation_angle_spin.setEnabled(rotation_available)
        rotation_angle_ready = (
            rotation_available
            and bool(self._rotation_target_pages())
            and abs(self.rotation_angle_spin.value()) >= 0.01
        )
        self.preview_rotation_btn.setEnabled(rotation_angle_ready and previews_available)
        self.discard_rotation_preview_btn.setEnabled(
            available
            and (
                abs(self._rotation_preview_angle) >= 0.01
                or abs(self.rotation_angle_spin.value()) >= 0.01
            )
        )
        self.apply_rotation_btn.setEnabled(rotation_angle_ready)
        self.auto_deskew_btn.setEnabled(
            rotation_available and bool(self._rotation_target_pages()) and deskew_available()
        )
        self.delete_btn.setEnabled(available and bool(self.selected_pages))
        self.view_stack_btn.setEnabled(
            has_document
            and (not self.is_processing or self._processing_kind == "render")
            and self.preview_page_num is not None
        )
        self.rotation_options_toggle_btn.setEnabled(rotation_available)
        self.undo_btn.setEnabled(available and bool(self.undo_stack))
        self.undo_action.setEnabled(available and bool(self.undo_stack))
        self.reload_original_btn.setEnabled(available)
        self.reload_original_action.setEnabled(available)
        self.save_btn.setEnabled(available)
        self.save_action.setEnabled(available)
        self.print_action.setEnabled(available)
        cancellable = self.is_processing and self._operation_cancel_token is not None
        cancelling = cancellable and self._cancellation_requested()
        self.cancel_operation_btn.setVisible(cancellable)
        self.cancel_operation_btn.setEnabled(cancellable and not cancelling)
        self.cancel_operation_btn.setText("Stopping..." if cancelling else "Cancel")
        self.cancel_operation_action.setEnabled(cancellable and not cancelling)
        self.operation_progress.setVisible(self.is_processing)
        self.retry_previews_btn.setVisible(available and self._previews_incomplete)
        self.retry_previews_btn.setEnabled(available and self._previews_incomplete)
        self.retry_previews_action.setEnabled(available and self._previews_incomplete)

    def _connect_worker_progress(self, worker, operation_id):
        worker.signals.progress.connect(
            lambda completed, total, operation_id=operation_id: self.processingProgress(
                operation_id, completed, total
            )
        )
        worker.signals.cancelled.connect(
            lambda operation_id=operation_id: self.processingCancelled(operation_id)
        )

    def _cancellation_requested(self) -> bool:
        token = self._operation_cancel_token
        return token is not None and token.is_cancelled

    def cancelOperation(self):
        token = self._operation_cancel_token
        if not self.is_processing or token is None or token.is_cancelled:
            return False
        token.cancel()
        self._status_bar.showMessage("Cancelling; waiting for work already in progress...")
        self.updateActionState()
        return True

    def processingProgress(self, operation_id, completed, total):
        if (
            operation_id != self._operation_id
            or not self.is_processing
            or self._cancellation_requested()
        ):
            return
        self.operation_progress.setRange(0, max(0, int(total)))
        self.operation_progress.setValue(max(0, min(int(completed), int(total))))
        if self._processing_kind == "deskew":
            if total > 0 and completed >= total:
                self.operation_progress.setRange(0, 0)
                self._status_bar.showMessage("Applying deskew corrections...")
            else:
                self._status_bar.showMessage(f"Analyzing skew: {completed}/{total} pages...")
        elif self._processing_kind == "print":
            self._status_bar.showMessage(f"Sending pages to printer: {completed}/{total}...")

    def processingCancelled(self, operation_id):
        if (
            operation_id != self._operation_id
            or not self.is_processing
            or self._cancelled_operation_id == operation_id
            or self._processing_kind not in {"render", "deskew", "print"}
        ):
            return
        self._cancelled_operation_id = operation_id
        self._reload_after_processing = False
        self._reload_render_pages = None
        if self._processing_kind == "deskew":
            self._release_rotation_snapshot()
            self.pending_status_message = "Auto deskew cancelled. The document was not changed."
        elif self._processing_kind == "print":
            self.pending_status_message = "Print job cancelled. Pages already sent may still print."
        else:
            self._previews_incomplete = True
            self.pending_status_message = (
                "Preview rendering cancelled. Edits remain applied; retry previews to continue."
            )

    def setUIProcessing(self, is_processing):
        was_processing = self.is_processing
        self.is_processing = is_processing
        menu_bar = self.menuBar()
        if menu_bar is not None:
            menu_bar.setEnabled(not is_processing)
        self.updateActionState()

        if is_processing and not was_processing:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        elif not is_processing and was_processing:
            QApplication.restoreOverrideCursor()

    def saveFinished(self, operation_id, result):
        if operation_id != self._operation_id:
            return
        if result.get("manifest_error"):
            self._status_bar.showMessage(
                "PDF saved, but the provenance manifest could not be finalized.", 10000
            )
            QMessageBox.warning(
                self,
                "Manifest Not Saved",
                f"The PDF was saved to:\n{result['pdf_path']}\n\n"
                f"The manifest could not be finalized:\n{result['manifest_error']}",
            )
        else:
            self.is_dirty = False
        if result.get("manifest_written"):
            self._status_bar.showMessage("PDF and provenance manifest saved successfully.", 8000)
        elif not result.get("manifest_error"):
            self._status_bar.showMessage("PDF saved successfully.", 8000)

    def processingError(self, operation_id, error_str):
        if operation_id != self._operation_id:
            return
        self._failed_operation_id = operation_id
        self.pending_status_message = ""
        self._status_bar.showMessage("The operation failed.", 8000)
        QMessageBox.critical(self, "Error", f"An error occurred:\n{error_str}")
        LOGGER.error("Background operation failed:\n%s", error_str)

    def renderingError(self, operation_id, error_str):
        if operation_id != self._operation_id:
            return
        self._failed_operation_id = operation_id
        self._previews_incomplete = True
        self.pending_status_message = ""
        self._status_bar.showMessage(
            "Preview rendering failed; document edits remain applied.", 8000
        )
        QMessageBox.critical(
            self,
            "Preview Error",
            "One or more page previews could not be refreshed. "
            "The document remains loaded and its edits remain applied.",
        )
        LOGGER.error("Preview rendering failed:\n%s", error_str)
        self.updateActionState()

    def processingFinished(self, operation_id):
        if operation_id != self._operation_id:
            return
        kind = self._processing_kind
        if self._cancellation_requested() and self._failed_operation_id != operation_id:
            self.processingCancelled(operation_id)
        if kind in {"rotate", "deskew"}:
            self._release_rotation_snapshot()
        if (
            kind == "render"
            and self._failed_operation_id != operation_id
            and self._cancelled_operation_id != operation_id
            and not self._pending_render_pages
            and isinstance(self.images, CachedImages)
            and len(self.images.ready_pages) == len(self.images)
            and self._preview_frame is not None
            and self._preview_frame.generation == self.preview_cache.generation
        ):
            self._previews_incomplete = False
            self.updateOverlay()
            self._restore_active_crop_selections()
        self._operation_cancel_token = None
        self._processing_kind = None
        self.setUIProcessing(False)
        if self._close_after_processing:
            self._close_after_processing = False
            if self.pending_status_message:
                self._status_bar.showMessage(self.pending_status_message, 8000)
                self.pending_status_message = ""
            QTimer.singleShot(0, self.close)
            return
        if self._reload_after_processing:
            self._reload_after_processing = False
            pages = self._reload_render_pages
            self._reload_render_pages = None
            self.reloadImages(pages)
            return
        if self.pending_status_message:
            self._status_bar.showMessage(self.pending_status_message, 8000)
            self.pending_status_message = ""
        elif kind == "render" and not self._previews_incomplete:
            self._status_bar.showMessage(f"Ready. {len(self.images)} page previews available.")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.pdf_doc is not None and not self.is_processing:
            if self.preview_page_num is not None or self.view_mode == "all":
                self._fit_view(self.single_view)
            else:
                self._fit_view(self.odd_view)
                self._fit_view(self.even_view)

    def closeEvent(self, event):
        if self.is_processing:
            if self._processing_kind in {"render", "deskew", "print"}:
                self._close_after_processing = True
                self.cancelOperation()
                event.ignore()
                return
            QMessageBox.information(
                self,
                "Operation in Progress",
                "Wait for the current operation to finish before closing.",
            )
            event.ignore()
            return
        if self.isVisible() and not self._confirm_discard_changes():
            event.ignore()
            return
        if self.pdf_doc is not None:
            self.pdf_doc.close()
        self.undo_store.close()
        self.preview_cache.close()
        QApplication.instance().removeEventFilter(self)
        super().closeEvent(event)
