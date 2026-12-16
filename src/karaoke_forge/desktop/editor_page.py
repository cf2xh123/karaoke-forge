"""Native Qt lyric editing, playback, history and project export."""

from __future__ import annotations

import copy
import json
import math
import time
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QKeySequence, QShortcut
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSplitter,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ..editor import (
    align_editor_to_playhead,
    apply_editor_rows,
    apply_pronunciation_rows,
    apply_token_timing,
    document_pronunciation_to_editor_rows,
    document_to_editor_rows,
    nudge_editor_line_timing,
    ripple_following_line_timing,
    shift_editor_timeline,
    token_timing_to_json,
)
from ..editor_history import history_stacks, record_history, travel_history
from ..formats import export_formats, read_lyrics
from ..models import KaraokeToken, LyricLine, LyricsDocument, PronunciationSpan
from ..preferences import load_preferences, save_preferences
from ..projects import (
    PROJECT_FILENAME,
    load_workspace_project,
    read_workspace_lyrics,
    safe_lyrics_export_stem,
    save_workspace_project,
    validate_project_assets,
)
from ..web import _default_output_root, _safe_stem
from .common import PathPicker
from .icons import icon
from .timeline import LyricPreviewWidget, TimelineWidget, TokenTimelineWidget

_EDITOR_STYLE = """
QSplitter::handle { background: transparent; }
QSplitter::handle:hover { background: #d4e8e3; }
QPushButton { padding: 4px 8px; min-height: 18px; }
QComboBox, QDoubleSpinBox { padding: 4px 6px; }
QTabBar::tab { padding: 5px 12px; }
QStackedWidget { background: white; }
QFrame#lyricsPanel { background: white; border: 1px solid #dce6e5; border-radius: 8px; }
QLabel#lyricsTitle { font-size: 16px; font-weight: 700; color: #173536; }
QLabel#lyricsCount, QLabel#selectedWord { color: #526d6b; }
QFrame#lyricsPanel QTableWidget { border: none; padding: 0; }
QFrame#lyricsPanel QHeaderView::section { padding: 7px 2px; }
QFrame#alignmentReview { background: #fff6e4; border-radius: 8px; }
QFrame#alignmentReview QLabel { color: #92510f; font-weight: 600; }
QFrame#alignmentReview QLabel#reviewCoverage { font-size: 11px; font-weight: 400; }
QFrame#alignmentReview QPushButton { border: 1px solid #ecd6af; color: #805016; }
QFrame#alignmentReview QPushButton:hover { background: #ffefd0; }
QFrame#alignmentReview QPushButton:disabled { background: #fff9ec; color: #ae9d80; }
QFrame#playerPanel { background: white; border-radius: 8px; }
QLabel#playbackClock { color: #173536; font-weight: 600; }
QPushButton#alignWord { background: #e6f6f1; border-color: #b8e4d8; color: #096658; }
QPushButton#alignWord:hover { background: #d3f0e7; }
QPushButton#alignWord:disabled { background: #f2f5f5; color: #869897; border-color: #dde8e6; }
QSlider::groove:horizontal { height: 5px; border-radius: 2px; background: #e0eae8; }
QSlider::sub-page:horizontal { background: #108574; border-radius: 2px; }
QSlider::handle:horizontal {
    background: white; border: 2px solid #108574; width: 9px; margin: -4px 0; border-radius: 6px;
}
"""


def _copy_document(document: LyricsDocument) -> LyricsDocument:
    return copy.deepcopy(document)


def _review_lines(document: LyricsDocument) -> dict[int, list[str]]:
    """Read persisted quality findings without making a low-quality edit look approved."""
    metadata = document.metadata
    explicit = "alignment_review_lines" in metadata
    value = metadata.get("alignment_review_lines" if explicit else "unmatched_lyric_lines", "")
    indexes = set()
    for item in str(value).split(","):
        try:
            index = int(item.strip()) - 1
        except ValueError:
            continue
        if 0 <= index < len(document.lines):
            indexes.add(index)
    if not explicit and not indexes and metadata.get("alignment_status") == "low_coverage_recovery":
        indexes = set(range(len(document.lines)))
    try:
        reasons = json.loads(metadata.get("alignment_review_reasons", "{}"))
    except (ValueError, TypeError):
        reasons = {}
    if not isinstance(reasons, dict):
        reasons = {}
    result = {}
    for index in sorted(indexes):
        values = reasons.get(str(index + 1), [])
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, list):
            values = []
        result[index] = [str(reason) for reason in values if isinstance(reason, str) and reason.strip()]
        if not result[index]:
            result[index] = ["未匹配或对齐可信度不足，请结合原音频核对"]
    return result


def _store_review_lines(document: LyricsDocument, findings: dict[int, list[str]]) -> None:
    document.metadata["alignment_review_lines"] = ",".join(str(item + 1) for item in sorted(findings))
    document.metadata["alignment_review_reasons"] = json.dumps(
        {str(item + 1): reasons for item, reasons in sorted(findings.items())}, ensure_ascii=False
    )


def _move_review_lines(document: LyricsDocument, index: int, *, inserted: bool) -> None:
    """Keep findings attached to their lyric when an editor inserts or deletes a row."""
    findings = _review_lines(document)
    if not findings and "alignment_review_lines" not in document.metadata:
        return
    moved = {}
    for original, reasons in findings.items():
        if not inserted and original == index:
            continue
        target = original + int(original >= index) if inserted else original - int(original > index)
        moved[target] = reasons
    _store_review_lines(document, moved)
    if "unmatched_lyric_lines" in document.metadata:
        unmatched = []
        for item in str(document.metadata["unmatched_lyric_lines"]).split(","):
            try:
                original = int(item.strip()) - 1
            except ValueError:
                continue
            if not inserted and original == index:
                continue
            target = original + int(original >= index) if inserted else original - int(original > index)
            if target >= 0:
                unmatched.append(target + 1)
        document.metadata["unmatched_lyric_lines"] = ",".join(map(str, sorted(set(unmatched))))


def _history_document(snapshot: dict) -> LyricsDocument:
    """Restore without JSON reader hydration, retaining intentional empty tokens."""
    payload = snapshot["document"]
    return LyricsDocument(
        lines=[
            LyricLine(
                **{
                    **line,
                    "tokens": [KaraokeToken(**token) for token in line.get("tokens", [])],
                    "pronunciation_units": [
                        PronunciationSpan(**unit) for unit in line.get("pronunciation_units", [])
                    ],
                }
            )
            for line in payload["lines"]
        ],
        metadata=copy.deepcopy(payload.get("metadata", {})),
        source_format=snapshot.get("source_format", "json"),
    )


def _write_exports(
    document: LyricsDocument, directory: str, name: str, audio: str
) -> tuple[LyricsDocument, list[str]]:
    """Export a frozen revision, preserving its associated project assets/settings."""
    document = _copy_document(document)
    previous = None
    manifest = document.metadata.get("workspace_manifest")
    if manifest:
        try:
            previous = load_workspace_project(manifest)
        except (OSError, ValueError, TypeError):
            pass
    saved_audio = audio or (previous.audio if previous else None)
    if (
        previous
        and previous.video
        and saved_audio
        and Path(saved_audio).resolve() == previous.video.resolve()
    ):
        # A video can serve as the calibration audio without being copied
        # into the project twice. Its video field retains the sound track.
        saved_audio = None
    validate_project_assets(
        audio=saved_audio, video=previous.video if previous else None,
        cover=previous.cover if previous else None,
        font_files=previous.font_files if previous else (),
    )
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=True)
    document.metadata["workspace_manifest"] = str(root / PROJECT_FILENAME)
    stem = safe_lyrics_export_stem(root, _safe_stem(name, fallback="edited-lyrics"))
    formats = ["lrc", "elrc", "srt", "vtt", "ass", "json"] if document.is_timed else ["json"]
    exports = export_formats(document, root, stem, formats)
    workspace = save_workspace_project(
        root,
        name=name.strip() or (previous.name if previous else "编辑后的歌词"),
        lyrics_project=exports["json"],
        audio=saved_audio,
        video=previous.video if previous else None,
        cover=previous.cover if previous else None,
        font_files=previous.font_files if previous else (),
        settings=previous.settings if previous else {},
        recent_root=_default_output_root(),
    )
    return document, [str(path) for path in exports.values()] + [str(workspace.manifest)]


class _DraftDelegate(QStyledItemDelegate):
    """Expose live cell edits before Qt commits its editor back into the table."""

    def __init__(self, page, table, time_columns):
        super().__init__(table)
        self.page = page
        self.time_columns = time_columns
        self.closeEditor.connect(lambda *_: page._finish_cell_edit())

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if index.column() in self.time_columns:
            # Keep full precision in the model and editor, even for fractional LRC timing.
            try:
                option.text = f"{float(option.text):.3f}"
            except ValueError:
                pass
            option.displayAlignment = Qt.AlignmentFlag.AlignCenter

    def createEditor(self, parent, option, index):
        editor = super().createEditor(parent, option, index)
        if isinstance(editor, QLineEdit):
            editor.textEdited.connect(lambda _text: self.page._active_cell_changed())
        return editor


class EditorPage(QWidget):
    """A native editor whose form drafts are validated before any data transfer."""

    handoff = Signal(object)
    changed = Signal(bool)
    review_changed = Signal(str)

    def __init__(self, runner, parent=None):
        super().__init__(parent)
        self.runner = runner
        self._document = LyricsDocument(lines=[])
        self._saved_document = self._document.to_dict()
        self._saved_audio = ""
        self._saved_name = ""
        self._history: dict = {}
        self._selected = 0
        self._selected_token = 0
        self._token_selection_line = -1
        self._rendering = False
        self._dirty = False
        self._cell_draft = False
        self._flushing_cell = False
        self._line_baseline: list = []
        self._token_baseline: list = []
        self._pronunciation_baseline: list = []
        self._whole_baseline = ""
        self._loop_index = 0
        self._last_export_dir = ""
        self._review_summary = ""
        self._review_indexes: list[int] = []
        self._shortcut_scope = self
        self._shortcut_excluded: tuple[QWidget, ...] = ()
        self._shortcut_guard: Callable[[], bool] | None = None
        self._space_held = False
        self._display_position_ms = 0
        self._media_anchor_ms = 0
        self._media_anchor_at = time.monotonic()
        self._seek_target_ms: int | None = None
        self._seek_deadline = 0.0
        self.audio_output = QAudioOutput(self)
        self.player = QMediaPlayer(self)
        self.player.setAudioOutput(self.audio_output)
        self.audio_output.setVolume(0.8)
        self._build_ui()
        self._playhead_timer = QTimer(self)
        self._playhead_timer.setInterval(33)
        self._playhead_timer.timeout.connect(self._advance_playhead)
        self._configure_preferences()
        self.player.positionChanged.connect(self._position_changed)
        self.player.durationChanged.connect(lambda value: self.seek_slider.setRange(0, value))
        self.player.playbackStateChanged.connect(self._playback_state_changed)
        self.player.errorOccurred.connect(lambda _error, message: self._report(message))
        if hasattr(runner, "busy_changed"):
            runner.busy_changed.connect(lambda busy: self.setEnabled(not busy))
        self._shortcuts = []
        for sequence, action in (
            ("Ctrl+Z", self.undo),
            ("Ctrl+Y", self.redo),
            ("Ctrl+Shift+Z", self.redo),
        ):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(action)
            self._shortcuts.append(shortcut)
        self._render()
        QApplication.instance().installEventFilter(self)

    def set_playback_shortcut_scope(
        self, scope: QWidget, *, excluded: tuple[QWidget, ...] = (),
        guard: Callable[[], bool] | None = None,
    ) -> None:
        """Let a workspace own Space while leaving text and other players alone."""
        self._shortcut_scope = scope
        self._shortcut_excluded = excluded
        self._shortcut_guard = guard

    def _can_handle_space(self) -> bool:
        focused = QApplication.focusWidget()
        scope = self._shortcut_scope
        if (
            focused is None or not self.isVisible() or not self.isEnabled()
            or not scope.isVisible() or not scope.isEnabled()
            or QApplication.activeModalWidget() is not None
            or QApplication.activePopupWidget() is not None
            or focused.window() is not self.window()
            or not (focused is scope or scope.isAncestorOf(focused))
        ):
            return False
        if self._shortcut_guard is not None and not self._shortcut_guard():
            return False
        if any(focused is widget or widget.isAncestorOf(focused) for widget in self._shortcut_excluded):
            return False
        widget = focused
        while widget is not None and widget is not scope.parentWidget():
            if isinstance(widget, (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox)):
                return False
            if isinstance(widget, QComboBox) and widget.isEditable():
                return False
            widget = widget.parentWidget()
        return not any(
            table.state() == QAbstractItemView.State.EditingState
            for table in (self.lines_table, self.tokens_table, self.pronunciation_table)
        )

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Resize and watched is self.lines_table.viewport():
            self._fit_lyric_column()
        if event.type() in (
            QEvent.Type.FocusOut, QEvent.Type.WindowDeactivate, QEvent.Type.ApplicationDeactivate,
        ):
            # A release delivered to another application must not leave Space latched.
            self._space_held = False
        if (
            event.type() in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease, QEvent.Type.ShortcutOverride)
            and event.key() == Qt.Key.Key_Space
            and event.modifiers() == Qt.KeyboardModifier.NoModifier
        ):
            if event.type() == QEvent.Type.KeyRelease and self._space_held:
                if not event.isAutoRepeat():
                    self._space_held = False
                event.accept()
                return True
            if self._can_handle_space():
                if event.type() == QEvent.Type.ShortcutOverride:
                    event.accept()
                    return True
                if event.type() == QEvent.Type.KeyPress:
                    if not event.isAutoRepeat() and not self._space_held:
                        self._space_held = True
                        self.toggle_playback()
                    event.accept()
                    return True
        return super().eventFilter(watched, event)

    def _button(self, text: str, callback: Callable, layout) -> QPushButton:
        button = QPushButton(text)
        button.clicked.connect(lambda _checked=False: callback())
        layout.addWidget(button)
        return button

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        self.heading_bar = QWidget()
        heading = QHBoxLayout(self.heading_bar)
        heading.setContentsMargins(0, 0, 0, 0)
        self.title = QLabel("歌词编辑器")
        self.title.setObjectName("pageTitle")
        heading.addWidget(self.title)
        heading.addStretch()
        self.dirty_label = QLabel("尚未载入工程")
        heading.addWidget(self.dirty_label)
        layout.addWidget(self.heading_bar)

        self.sources_bar = QWidget()
        sources = QHBoxLayout(self.sources_bar)
        sources.setContentsMargins(0, 0, 0, 0)
        self.source_picker = PathPicker(
            filter="歌词与工程 (*.json *.lrc *.yrc *.ass *.srt *.vtt *.txt)"
        )
        self.audio_picker = PathPicker(
            filter="音频或有声视频 (*.wav *.mp3 *.flac *.m4a *.ogg *.mp4 *.mkv);;所有文件 (*)"
        )
        sources.addWidget(QLabel("歌词 / 工程"))
        sources.addWidget(self.source_picker, 2)
        self._button("载入", lambda: self.load_source(self.source_picker.value()), sources)
        sources.addWidget(QLabel("校准音频"))
        sources.addWidget(self.audio_picker, 2)
        self.audio_picker.changed.connect(self._audio_changed)
        layout.addWidget(self.sources_bar)

        self.actions_bar = QWidget()
        actions = QHBoxLayout(self.actions_bar)
        actions.setContentsMargins(0, 0, 0, 0)
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("工程名称")
        self.name_edit.textChanged.connect(self._draft_changed)
        actions.addWidget(self.name_edit, 1)
        self.undo_button = self._button("撤销", self.undo, actions)
        self.redo_button = self._button("重做", self.redo, actions)
        self._button("保存并导出全部格式", self._export, actions)
        self._button("交给制作页", self._handoff, actions).setProperty("primary", True)
        self._button("打开导出目录", self._open_export_directory, actions)
        layout.addWidget(self.actions_bar)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(9)
        splitter.setStyleSheet(_EDITOR_STYLE)
        left = QFrame()
        left.setObjectName("lyricsPanel")
        left.setMinimumWidth(330)
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(7, 8, 7, 6)
        left_layout.setSpacing(8)
        row_actions = QHBoxLayout()
        row_actions.setSpacing(5)
        title = QLabel("歌词")
        title.setObjectName("lyricsTitle")
        row_actions.addWidget(title)
        self.lyric_count = QLabel()
        self.lyric_count.setObjectName("lyricsCount")
        self.lyric_count.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row_actions.addWidget(self.lyric_count, 1)
        self.apply_rows_button = self._button("应用", self.apply_pending, row_actions)
        self.apply_rows_button.setToolTip("应用表格中的修改")
        self.apply_rows_button.setProperty("primary", True)
        self._button("上一句", lambda: self.select_line(self._selected - 1), row_actions)
        self._button("下一句", lambda: self.select_line(self._selected + 1), row_actions)
        self.edit_line_button = QPushButton("编辑")
        self.edit_line_button.setToolTip("插入、隐藏、显示或删除当前句")
        edit_menu = QMenu(self.edit_line_button)
        edit_menu.addAction("上方插入").triggered.connect(lambda: self.insert_line(False))
        edit_menu.addAction("下方插入").triggered.connect(lambda: self.insert_line(True))
        edit_menu.addSeparator()
        edit_menu.addAction("隐藏 / 显示").triggered.connect(self.toggle_hidden)
        edit_menu.addAction("删除当前句").triggered.connect(self.delete_line)
        self.edit_line_button.setMenu(edit_menu)
        row_actions.addWidget(self.edit_line_button)
        left_layout.addLayout(row_actions)
        self.review_bar = QFrame()
        self.review_bar.setObjectName("alignmentReview")
        review_actions = QHBoxLayout(self.review_bar)
        review_actions.setContentsMargins(8, 6, 6, 6)
        review_actions.setSpacing(4)
        review_layout = QVBoxLayout()
        review_layout.setSpacing(1)
        self.review_label = QLabel()
        review_layout.addWidget(self.review_label)
        self.review_coverage = QLabel()
        self.review_coverage.setObjectName("reviewCoverage")
        review_layout.addWidget(self.review_coverage)
        review_actions.addLayout(review_layout, 1)
        self._button("上一条", lambda: self.select_review_line(-1), review_actions).setToolTip(
            "跳到上一句待核对歌词"
        )
        self._button("下一条", lambda: self.select_review_line(1), review_actions).setToolTip(
            "跳到下一句待核对歌词"
        )
        self.review_confirm_button = self._button(
            "已核对", self.confirm_review_line, review_actions
        )
        self.review_confirm_button.setToolTip(
            "确认当前句已核对，保留歌词和时间。可通过撤销恢复标记。"
        )
        left_layout.addWidget(self.review_bar)
        self.lines_table = self._table(
            ["行", "状态", "开始", "结束", "原文", "翻译"], time_columns=(2, 3),
        )
        self.lines_table.setShowGrid(False)
        self.lines_table.verticalHeader().setDefaultSectionSize(34)
        for column in (4, 5):
            self.lines_table.horizontalHeaderItem(column).setTextAlignment(
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
            )
        for column, width in enumerate((32, 48, 60, 60, 140, 96)):
            self.lines_table.setColumnWidth(column, width)
        lyric_header = self.lines_table.horizontalHeader()
        # Keep model indexes stable for editing/export, but identify the lyric
        # before its timing fields when the user works in a narrow window.
        lyric_header.setStretchLastSection(False)
        lyric_header.moveSection(lyric_header.visualIndex(4), 1)
        lyric_header.moveSection(lyric_header.visualIndex(1), 5)
        self.lines_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.lines_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.lines_table.currentCellChanged.connect(self._table_selection_changed)
        left_layout.addWidget(self.lines_table)
        splitter.addWidget(left)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        self.editing_splitter = QSplitter(Qt.Orientation.Vertical)
        self.editing_splitter.setChildrenCollapsible(False)
        self.editing_splitter.setHandleWidth(6)
        preview_panel = QFrame()
        preview_panel.setObjectName("playerPanel")
        preview_layout = QVBoxLayout(preview_panel)
        preview_layout.setContentsMargins(0, 0, 0, 5)
        preview_layout.setSpacing(5)
        self.preview = LyricPreviewWidget()
        # A splitter lets small windows trade preview space for calibration
        # without putting the editing controls below a page scrollbar.
        self.preview.setMinimumSize(200, 100)
        preview_layout.addWidget(self.preview, 1)
        player_row = QHBoxLayout()
        player_row.setContentsMargins(8, 0, 8, 0)
        player_row.setSpacing(8)
        self.play_button = self._button("播放", self.toggle_playback, player_row)
        self.play_button.setProperty("primary", True)
        self.play_button.setIcon(icon("play", "white"))
        self.play_button.setToolTip("按空格播放或暂停")
        self._button("停止", self.stop_playback, player_row)
        self.position_label = QLabel("00:00.00")
        self.position_label.setObjectName("playbackClock")
        player_row.addWidget(self.position_label)
        self.seek_slider = QSlider(Qt.Orientation.Horizontal)
        self.seek_slider.setRange(0, 0)
        self.seek_slider.sliderMoved.connect(lambda value: self.seek(value / 1000))
        player_row.addWidget(self.seek_slider, 1)
        self.speed = QComboBox()
        for value in (0.5, 0.75, 1.0, 1.25, 1.5, 2.0):
            self.speed.addItem(f"{value:g}×", value)
        self.speed.setCurrentIndex(2)
        self.speed.currentIndexChanged.connect(
            lambda: self.player.setPlaybackRate(float(self.speed.currentData()))
        )
        player_row.addWidget(self.speed)
        self.loop = QCheckBox("循环本句")
        self.loop.toggled.connect(lambda _: setattr(self, "_loop_index", self._selected))
        preview_layout.addLayout(player_row)

        follow_row = QHBoxLayout()
        follow_row.setContentsMargins(8, 0, 8, 0)
        follow_row.setSpacing(10)
        self.follow_playback = QCheckBox("跟随播放头")
        self.follow_playback.setToolTip("关闭后，播放时保持选中当前句，方便听音定位首词。")
        self.follow_playback.setChecked(True)
        follow_row.addWidget(self.follow_playback)
        self.snap = QCheckBox("吸附句界")
        self.snap.setChecked(True)
        self.snap.toggled.connect(self._set_snap)
        follow_row.addWidget(self.snap)
        follow_row.addWidget(self.loop)
        follow_row.addStretch()
        self.return_playhead_button = self._button(
            "回到播放头", self.return_to_playhead, follow_row
        )
        preview_layout.addLayout(follow_row)
        self.editing_splitter.addWidget(preview_panel)

        self.time_tabs = QTabWidget()
        self.time_tabs.setAccessibleName("校准工具")

        self.timeline = TimelineWidget()
        self.timeline.lineSelected.connect(lambda index: self.select_line(index, seek=False))
        self.timeline.seekRequested.connect(self.seek)
        self.timeline.boundaryChanged.connect(self._boundary_changed)
        self.timeline.interactionStarted.connect(
            lambda kind: self._timeline_interaction_started(self.timeline, kind)
        )

        self.token_panel = QWidget()
        token_panel_layout = QVBoxLayout(self.token_panel)
        token_panel_layout.setContentsMargins(8, 6, 8, 6)
        token_panel_layout.setSpacing(5)
        token_heading = QHBoxLayout()
        self.token_boundary_mode = QComboBox()
        self.token_boundary_mode.addItem("独立调整", False)
        self.token_boundary_mode.addItem("联动相邻边界", True)
        token_heading.addWidget(self.token_boundary_mode)
        self.token_zoom = QComboBox()
        for value in (1, 2, 4, 8):
            self.token_zoom.addItem(f"逐词 {value:g}×", value)
        token_heading.addWidget(self.token_zoom)
        token_heading.addStretch()
        self.align_playhead_button = QPushButton("首词对齐播放头")
        self.align_playhead_button.setObjectName("alignWord")
        self.align_playhead_button.setToolTip(
            "选中歌词，在听到首词时点击，选择要一起平移的范围。\n"
            "关闭“跟随播放头”可锁定选句。平移保留词间停顿，可撤销。"
        )
        align_menu = QMenu(self.align_playhead_button)
        align_menu.aboutToShow.connect(self._prepare_playhead_menu)
        self.align_playhead_button.setMenu(align_menu)
        token_heading.addWidget(self.align_playhead_button)
        token_panel_layout.addLayout(token_heading)
        self.token_timeline = TokenTimelineWidget()
        # The canvas needs room for the ruler, 62 px words and its zoom scrollbar.
        # Larger spare space belongs to the resizable preview, not a fixed minimum.
        self.token_timeline.setMinimumHeight(126)
        self.token_timeline.timingChanged.connect(self._tokens_changed)
        self.token_timeline.seekRequested.connect(self.seek)
        self.token_timeline.tokenSelected.connect(self.select_token)
        self.token_timeline.interactionStarted.connect(
            lambda kind: self._timeline_interaction_started(self.token_timeline, kind)
        )
        self.token_boundary_mode.currentIndexChanged.connect(
            lambda: self.token_timeline.set_linked_boundaries(bool(self.token_boundary_mode.currentData()))
        )
        self.token_zoom.currentIndexChanged.connect(
            lambda: self.token_timeline.set_zoom(float(self.token_zoom.currentData()))
        )
        token_panel_layout.addWidget(self.token_timeline, 1)
        self.token_selection_label = QLabel()
        self.token_selection_label.setObjectName("selectedWord")
        # Long lyric fragments stay available in the tooltip and word table;
        # they must not take vertical space away from the draggable word blocks.
        self.token_selection_label.setWordWrap(False)
        self.token_selection_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        token_panel_layout.addWidget(self.token_selection_label)
        token_nudges = QHBoxLayout()
        self.token_adjust_edge = QComboBox()
        for label, edge in (("词首", "start"), ("词尾", "end"), ("整词移动", "move")):
            self.token_adjust_edge.addItem(label, edge)
        token_nudges.addWidget(self.token_adjust_edge)
        self.token_adjust_step = QDoubleSpinBox()
        self.token_adjust_step.setRange(.001, 1.0)
        self.token_adjust_step.setDecimals(3)
        self.token_adjust_step.setSingleStep(.01)
        self.token_adjust_step.setValue(.05)
        self.token_adjust_step.setSuffix(" 秒")
        token_nudges.addWidget(self.token_adjust_step)
        token_nudges.addStretch()
        self._button("提前", lambda: self.adjust_selected_token(-1), token_nudges)
        self._button("延后", lambda: self.adjust_selected_token(1), token_nudges)
        token_panel_layout.addLayout(token_nudges)
        self.time_tabs.addTab(self.token_panel, "当前句逐词")

        self.song_panel = QWidget()
        song_layout = QVBoxLayout(self.song_panel)
        song_layout.setContentsMargins(6, 6, 6, 6)
        timing_row = QHBoxLayout()
        self.ripple = QCheckBox("句尾延长时联动后续歌词")
        self.ripple.setChecked(True)
        timing_row.addWidget(self.ripple)
        self.zoom = QComboBox()
        for value in (1, 2, 4, 8):
            self.zoom.addItem(f"时间轴 {value:g}×", value)
        self.zoom.setCurrentIndex(0)
        self.zoom.currentIndexChanged.connect(
            lambda: self.timeline.set_zoom(float(self.zoom.currentData()))
        )
        timing_row.addWidget(self.zoom)
        song_layout.addLayout(timing_row)
        timeline_scroll = QScrollArea()
        timeline_scroll.setWidgetResizable(True)
        timeline_scroll.setWidget(self.timeline)
        song_layout.addWidget(timeline_scroll, 1)
        self.time_tabs.addTab(self.song_panel, "整曲时间轴")

        self.details_panel = QWidget()
        details_layout = QVBoxLayout(self.details_panel)
        details_layout.setContentsMargins(6, 6, 6, 6)
        shift_row = QHBoxLayout()
        self.shift_scope = QComboBox()
        self.shift_scope.addItems(["整首平移", "当前句及之后"])
        shift_row.addWidget(self.shift_scope)
        self.shift_seconds = QDoubleSpinBox()
        self.shift_seconds.setRange(-3600, 3600)
        self.shift_seconds.setDecimals(3)
        self.shift_seconds.setSingleStep(0.1)
        self.shift_seconds.setValue(0.1)
        self.shift_seconds.setSuffix(" 秒")
        shift_row.addWidget(self.shift_seconds)
        self._button("平移", self.shift_timing, shift_row)
        details_layout.addLayout(shift_row)
        nudge_row = QHBoxLayout()
        for label, edge, delta in (
            ("句首 −0.1", "start", -0.1),
            ("句首 +0.1", "start", 0.1),
            ("句尾 −0.1", "end", -0.1),
            ("句尾 +0.1", "end", 0.1),
        ):
            self._button(label, lambda e=edge, d=delta: self.nudge(e, d), nudge_row)
        details_layout.addLayout(nudge_row)
        tabs = QTabWidget()
        token_page = QWidget()
        token_layout = QVBoxLayout(token_page)
        self.tokens_table = self._table(["文本", "开始秒", "结束秒"], time_columns=(1, 2))
        self.tokens_table.currentCellChanged.connect(self._token_table_selection_changed)
        token_layout.addWidget(self.tokens_table)
        token_actions = QHBoxLayout()
        self._button("增加词块", self.add_token, token_actions)
        self._button("删除选中词块", self.delete_token, token_actions)
        self._button("应用逐词修改", self.apply_pending, token_actions)
        token_layout.addLayout(token_actions)
        tabs.addTab(token_page, "逐词时间与文本")
        pronunciation_page = QWidget()
        pronunciation_layout = QVBoxLayout(pronunciation_page)
        whole = QFormLayout()
        self.whole_pronunciation = QLineEdit()
        self.whole_pronunciation.textChanged.connect(self._draft_changed)
        whole.addRow("整行注音", self.whole_pronunciation)
        pronunciation_layout.addLayout(whole)
        self.pronunciation_table = self._table(["原文片段", "读音", "起始字符", "结束字符"])
        pronunciation_layout.addWidget(self.pronunciation_table)
        pronunciation_actions = QHBoxLayout()
        self._button("增加注音", self.add_pronunciation, pronunciation_actions)
        self._button("删除选中注音", self.delete_pronunciation, pronunciation_actions)
        self._button("应用注音修改", self.apply_pending, pronunciation_actions)
        pronunciation_layout.addLayout(pronunciation_actions)
        tabs.addTab(pronunciation_page, "逐词与整行注音")
        details_layout.addWidget(tabs, 1)
        details_scroll = QScrollArea()
        details_scroll.setWidgetResizable(True)
        details_scroll.setWidget(self.details_panel)
        self.time_tabs.addTab(details_scroll, "更多调整")
        self.editing_splitter.addWidget(self.time_tabs)
        self.editing_splitter.setStretchFactor(0, 4)
        self.editing_splitter.setStretchFactor(1, 1)
        self.editing_splitter.setSizes([420, 260])
        right_layout.addWidget(self.editing_splitter, 1)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 7)
        splitter.setSizes([480, 720])
        layout.addWidget(splitter, 1)
        self.status = QLabel("载入歌词或已保存工程，使用原生时间轴校准。")
        self.status.setWordWrap(True)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.status)

    def set_workspace_mode(self, enabled: bool = True) -> None:
        """Let a containing workspace own import, save and export controls."""
        for bar in (self.heading_bar, self.sources_bar, self.actions_bar, self.status):
            bar.setVisible(not enabled)
        margin = 0 if enabled else 9
        self.layout().setContentsMargins(margin, margin, margin, margin)
        self.layout().activate()

    def _fit_lyric_column(self) -> None:
        """Give spare table width to lyrics without squeezing them out of view."""
        fixed_width = sum(self.lines_table.columnWidth(column) for column in (0, 2, 3))
        width = max(140, self.lines_table.viewport().width() - fixed_width)
        # If translation or status won't fit, scroll to it instead of clipping its header.
        for column in (5, 1):
            if width - self.lines_table.columnWidth(column) < 140:
                break
            width -= self.lines_table.columnWidth(column)
        if self.lines_table.columnWidth(4) != width:
            self.lines_table.setColumnWidth(4, width)

    def _table(self, headers: list[str], *, time_columns: tuple[int, ...] = ()) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setItemDelegate(_DraftDelegate(self, table, time_columns))
        table.setHorizontalHeaderLabels(headers)
        table.setAlternatingRowColors(True)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        table.horizontalHeader().setStretchLastSection(True)
        table.cellChanged.connect(self._draft_changed)
        return table

    @staticmethod
    def _values(table: QTableWidget) -> list[list[str]]:
        return [
            [
                table.item(row, column).text() if table.item(row, column) else ""
                for column in range(table.columnCount())
            ]
            for row in range(table.rowCount())
        ]

    def _fill(self, table: QTableWidget, rows: list, *, readonly_id=False) -> None:
        blocked = table.blockSignals(True)
        table.setRowCount(len(rows))
        for row_index, row in enumerate(rows):
            for column, value in enumerate(row):
                item = QTableWidgetItem("" if value is None else str(value))
                item.setToolTip(item.text())
                if table is self.lines_table and column in (0, 1):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if readonly_id and column == 0:
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                table.setItem(row_index, column, item)
        table.blockSignals(blocked)

    def _render(self) -> None:
        self._rendering = True
        self.lyric_count.setText(f"{len(self._document.lines)} 句")
        self._fill(self.lines_table, document_to_editor_rows(self._document), readonly_id=True)
        self._update_review_status()
        self._line_baseline = self._values(self.lines_table)
        if self._document.lines:
            self._selected = min(max(0, self._selected), len(self._document.lines) - 1)
            self.lines_table.setCurrentCell(self._selected, 0)
        self.preview.set_document(self._document)
        self.timeline.set_document(self._document, self._selected)
        self._render_line()
        self._rendering = False
        self._sync_dirty()

    def _render_line(self) -> None:
        previous_rendering = self._rendering
        self._rendering = True
        line = self._document.lines[self._selected] if self._document.lines else LyricLine("")
        tokens = json.loads(token_timing_to_json(line))
        self._fill(
            self.tokens_table, [[entry["text"], entry["start"], entry["end"]] for entry in tokens]
        )
        self._token_baseline = self._values(self.tokens_table)
        if self._token_selection_line != self._selected:
            self._selected_token = 0
            self._token_selection_line = self._selected
        self._selected_token = min(max(0, self._selected_token), max(0, len(tokens) - 1))
        if tokens:
            self.tokens_table.setCurrentCell(self._selected_token, 0)
        readings = document_pronunciation_to_editor_rows(self._document, line)
        self._fill(self.pronunciation_table, readings)
        self._pronunciation_baseline = self._values(self.pronunciation_table)
        self.whole_pronunciation.setText(line.pronunciation or "")
        self._whole_baseline = self.whole_pronunciation.text()
        self.token_timeline.set_line(line)
        self.token_timeline.set_selected_token(self._selected_token)
        self._update_token_selection_label()
        self.align_playhead_button.setEnabled(bool(tokens))
        self.preview.set_current_line(self._selected)
        self.review_confirm_button.setEnabled(self._selected in self._review_indexes)
        self._rendering = previous_rendering

    def _update_token_selection_label(self) -> None:
        row = self._selected_token
        if 0 <= row < self.tokens_table.rowCount():
            text, start, end = self._values(self.tokens_table)[row]
            self.token_selection_label.setText(
                f"第 {row + 1} 词  {text}   ·   {float(start):.3f} – {float(end):.3f} 秒"
            )
        else:
            self.token_selection_label.setText("当前句没有逐词时间，可在“更多调整”中增加词块。")
        self.token_selection_label.setToolTip(self.token_selection_label.text())

    def select_token(self, index: int) -> None:
        if self._rendering:
            return
        if not self._guard(self._commit_pending):
            blocked = self.tokens_table.blockSignals(True)
            self.tokens_table.setCurrentCell(self._selected_token, 0)
            self.tokens_table.blockSignals(blocked)
            self.token_timeline.set_selected_token(self._selected_token)
            return
        if not 0 <= index < self.tokens_table.rowCount():
            return
        self._selected_token = index
        blocked = self.tokens_table.blockSignals(True)
        self.tokens_table.setCurrentCell(index, 0)
        self.tokens_table.blockSignals(blocked)
        self.token_timeline.set_selected_token(index)
        self._update_token_selection_label()

    def _token_table_selection_changed(self, row, _column, _old_row, _old_column) -> None:
        if not self._rendering and row >= 0 and row != self._selected_token:
            self.select_token(row)

    def adjust_selected_token(self, direction: int) -> None:
        self.token_timeline.adjust_selected(
            str(self.token_adjust_edge.currentData()), direction * self.token_adjust_step.value()
        )

    def _timeline_interaction_started(self, timeline, kind: str) -> None:
        if kind == "edit":
            self.player.pause()
        if not self._guard(self._commit_pending):
            timeline.cancel_interaction()

    def _timeline_interacting(self) -> bool:
        return self.timeline.is_interacting or self.token_timeline.is_interacting

    def _has_pending(self) -> bool:
        return (
            self._values(self.lines_table) != self._line_baseline
            or self._values(self.tokens_table) != self._token_baseline
            or self._values(self.pronunciation_table) != self._pronunciation_baseline
            or self.whole_pronunciation.text() != self._whole_baseline
        )

    @property
    def review_summary(self) -> str:
        return self._review_summary

    @property
    def review_count(self) -> int:
        return len(self._review_indexes)

    def _update_review_status(self) -> None:
        findings = {
            index: reasons for index, reasons in _review_lines(self._document).items()
            if not self._document.lines[index].hidden and self._document.lines[index].text.strip()
        }
        self._review_indexes = list(findings)
        coverage = ""
        try:
            value = float(self._document.metadata.get("alignment_coverage", ""))
            if math.isfinite(value) and 0 <= value <= 1:
                coverage = f"匹配覆盖率 {value:.0%}"
        except (TypeError, ValueError):
            pass
        count = f"待核对 {len(findings)} 句"
        summary = " · ".join(filter(None, (count, coverage))) if findings else ""
        self.review_label.setText(count)
        self.review_coverage.setText(coverage)
        self.review_coverage.setVisible(bool(coverage))
        self.review_bar.setVisible(bool(findings))
        for index, reasons in findings.items():
            detail = f"第 {index + 1} 句需要核对：" + "；".join(reasons)
            for column in (0, 1):
                item = self.lines_table.item(index, column)
                if item is not None:
                    item.setBackground(QColor("#fff0d4"))
                    item.setForeground(QColor("#985610"))
                    item.setToolTip(detail)
        if summary != self._review_summary:
            self._review_summary = summary
            self.review_changed.emit(summary)

    def select_review_line(self, direction: int = 1) -> None:
        if not self._review_indexes:
            return
        if direction < 0:
            earlier = [index for index in self._review_indexes if index < self._selected]
            target = earlier[-1] if earlier else self._review_indexes[-1]
        else:
            later = [index for index in self._review_indexes if index > self._selected]
            target = later[0] if later else self._review_indexes[0]
        self.select_line(target)
        self.lines_table.scrollToItem(self.lines_table.item(self._selected, 0))
        if self._selected == target:
            self._report(self.lines_table.item(target, 0).toolTip())

    def confirm_review_line(self) -> None:
        def confirm(document):
            findings = _review_lines(document)
            if self._selected not in findings:
                return document
            findings.pop(self._selected)
            _store_review_lines(document, findings)
            # Keep the legacy fallback consistent with the explicit review list.
            if "unmatched_lyric_lines" in document.metadata:
                document.metadata["unmatched_lyric_lines"] = ",".join(
                    value for value in str(document.metadata["unmatched_lyric_lines"]).split(",")
                    if value.strip() != str(self._selected + 1)
                )
            return document

        self._mutate(confirm)

    @property
    def is_dirty(self) -> bool:
        # Status notifications must never commit or steal focus from a live
        # delegate editor. Transfer operations explicitly flush their drafts.
        return self._dirty

    def _flush_active_cell(self) -> None:
        if self._flushing_cell:
            return
        focused = QApplication.focusWidget()
        for table in (self.lines_table, self.tokens_table, self.pronunciation_table):
            if focused is not None and focused is not table and table.isAncestorOf(focused):
                self._flushing_cell = True
                try:
                    table.setFocus(Qt.FocusReason.OtherFocusReason)
                finally:
                    self._flushing_cell = False
                break

    def _active_cell_changed(self) -> None:
        self._cell_draft = True
        self._draft_changed()

    def _finish_cell_edit(self) -> None:
        self._cell_draft = False
        self._sync_dirty()

    def _sync_dirty(self) -> None:
        pending = self._cell_draft or self._has_pending()
        self.apply_rows_button.setVisible(pending)
        dirty = bool(self._document.lines) and (
            pending
            or self._document.to_dict() != self._saved_document
            or self.audio_picker.value() != self._saved_audio
            or self.name_edit.text() != self._saved_name
        )
        self.dirty_label.setText(
            "● 未保存修改" if dirty else "已保存" if self._document.lines else "尚未载入工程"
        )
        past, future = history_stacks(self._history)
        self.undo_button.setEnabled(bool(past) or pending)
        self.redo_button.setEnabled(bool(future))
        if dirty != self._dirty:
            self._dirty = dirty
            self.changed.emit(dirty)

    def _draft_changed(self, *_args) -> None:
        if not self._rendering:
            self.player.pause()
            self._sync_dirty()

    @staticmethod
    def _number(value: str, label: str) -> float:
        try:
            number = float(value)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{label}需要填写有效秒数。") from exc
        if not math.isfinite(number) or number < 0:
            raise ValueError(f"{label}必须是大于或等于 0 的有限秒数。")
        return number

    def current_document(self) -> LyricsDocument:
        self._flush_active_cell()
        if not self._document.lines:
            raise ValueError("请先载入歌词工程。")
        document = _copy_document(self._document)
        rows = self._values(self.lines_table)
        tokens = self._values(self.tokens_table)
        readings = self._values(self.pronunciation_table)
        pronunciation_changed = (
            readings != self._pronunciation_baseline
            or self.whole_pronunciation.text() != self._whole_baseline
        )
        if pronunciation_changed:
            document = apply_pronunciation_rows(
                document, self._selected + 1, readings, self.whole_pronunciation.text()
            )
        if rows != self._line_baseline:
            for index, row in enumerate(rows):
                if row[1] not in {"显示", "隐藏"}:
                    raise ValueError(
                        f"第 {index + 1} 行状态应为“显示”或“隐藏”；删除请使用删除按钮。"
                    )
                if row[2] or row[3]:
                    self._number(row[2], f"第 {index + 1} 行开始")
                    self._number(row[3], f"第 {index + 1} 行结束")
            edited = apply_editor_rows(document, rows)
            for index, row in enumerate(rows):
                if row == self._line_baseline[index]:
                    edited.lines[index] = copy.deepcopy(document.lines[index])
            document = edited
        if tokens != self._token_baseline:
            if rows[self._selected][4] != self._line_baseline[self._selected][4]:
                raise ValueError("原文和逐词文本都有修改，请先应用其中一处，再编辑另一处。")
            if not tokens:
                raise ValueError("请保留至少一个词块；删除整句请使用歌词行删除按钮。")
            entries = [
                {
                    "text": row[0],
                    "start": self._number(row[1], f"词块 {index + 1} 开始"),
                    "end": self._number(row[2], f"词块 {index + 1} 结束"),
                }
                for index, row in enumerate(tokens)
            ]
            edited = apply_token_timing(
                document,
                document_to_editor_rows(document),
                self._selected + 1,
                json.dumps(entries, ensure_ascii=False),
            )
            for index, line in enumerate(document.lines):
                if index != self._selected:
                    edited.lines[index] = copy.deepcopy(line)
            for token in edited.lines[self._selected].tokens:
                source = next(
                    (
                        item
                        for item in document.lines[self._selected].tokens
                        if (item.text, item.start, item.end) == (token.text, token.start, token.end)
                    ),
                    None,
                )
                if source is not None:
                    token.confidence = source.confidence
            document = edited
        if self.ripple.isChecked():
            # Account for each earlier extension before applying another edited row.
            shifts = [0.0] * len(document.lines)
            for index, (before, after) in enumerate(zip(self._document.lines, document.lines)):
                if before.end is None or after.end is None:
                    continue
                previous_end = before.end + shifts[index]
                if after.end > previous_end + 1e-9:
                    old_starts = [line.start for line in document.lines]
                    ripple_following_line_timing(document, index + 1, previous_end=previous_end)
                    for later in range(index + 1, len(document.lines)):
                        old, new = old_starts[later], document.lines[later].start
                        if old is not None and new is not None:
                            shifts[later] += new - old
        return document

    def _snapshot(self) -> dict:
        return {
            "document": copy.deepcopy(self._document.to_dict()),
            "source_format": self._document.source_format,
            "selected": self._selected,
        }

    def _replace(self, document: LyricsDocument, selected: int | None = None) -> None:
        if document.to_dict() != self._document.to_dict():
            self._history = record_history(self._history, self._snapshot())
        self._document = _copy_document(document)
        if selected is not None:
            self._selected = selected
        self._render()

    def _commit_pending(self) -> None:
        self._flush_active_cell()
        if self._has_pending():
            self._replace(self.current_document())

    def _guard(self, callback: Callable) -> bool:
        try:
            callback()
            return True
        except (ValueError, TypeError, OSError, IndexError) as exc:
            self._report(str(exc))
            return False

    def _report(self, message: str) -> None:
        self.status.setText(message)
        if hasattr(self.runner, "message"):
            self.runner.message.emit(message)

    def apply_pending(self) -> bool:
        if self._guard(self._commit_pending):
            self._report("已应用修改；保存导出后写入工程。")
            return True
        return False

    def clear_project(self) -> None:
        """Discard the current project after the containing window has confirmed it."""
        self.timeline.cancel_interaction()
        self.token_timeline.cancel_interaction()
        self.stop_playback()
        self._rendering = True
        self.player.setSource(QUrl())
        self._document = LyricsDocument(lines=[])
        self._saved_document = self._document.to_dict()
        self._saved_audio = self._saved_name = ""
        self._history = {}
        self._selected = self._selected_token = self._loop_index = 0
        self._token_selection_line = -1
        self._cell_draft = False
        self._last_export_dir = ""
        self.name_edit.clear()
        self.source_picker.set_value("")
        self.audio_picker.set_value("")
        self.preview.set_background(None)
        self.seek_slider.setRange(0, 0)
        self._render()
        self._display_playhead(0, follow=False)
        self._report("新工程 · 请选择歌曲与歌词。")

    def load_document(
        self, document: LyricsDocument, audio: str | None = None, name: str = ""
    ) -> None:
        if not document.lines:
            raise ValueError("歌词工程为空。")
        self.stop_playback()
        self._document = _copy_document(document)
        self._selected = 0
        self._selected_token = 0
        self._token_selection_line = -1
        self._history = {}
        self._rendering = True
        self.name_edit.setText(
            name or document.metadata.get("ti") or document.metadata.get("title") or "歌词工程"
        )
        self.audio_picker.set_value(audio or "")
        self._rendering = False
        self.player.setSource(QUrl.fromLocalFile(str(Path(audio).resolve())) if audio else QUrl())
        self._saved_document = copy.deepcopy(self._document.to_dict())
        self._saved_audio = self.audio_picker.value()
        self._saved_name = self.name_edit.text()
        self._render()
        self._report(f"已载入 {self.name_edit.text()}，共 {len(document.lines)} 行。")

    def load_source(self, path: str, *, confirm_replace: bool = True) -> None:
        if not path:
            self._report("请选择歌词或工程文件。")
            return
        if confirm_replace and self.is_dirty:
            choice = QMessageBox.question(
                self,
                "保留当前修改",
                "当前工程有未保存修改。是否先保存再载入？",
                QMessageBox.StandardButton.Save
                | QMessageBox.StandardButton.Discard
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if choice == QMessageBox.StandardButton.Cancel:
                return
            if choice == QMessageBox.StandardButton.Save:
                self._export(after_saved=lambda: self.load_source(path, confirm_replace=False))
                return

        def load():
            source = Path(path)
            workspace = None
            if source.suffix.lower() == ".json":
                candidate = json.loads(source.read_text(encoding="utf-8-sig"))
                if (
                    isinstance(candidate, dict)
                    and candidate.get("schema_version") == 1
                    and candidate.get("lyrics_project")
                ):
                    workspace = load_workspace_project(source)
                    source = workspace.lyrics_project
            document = read_workspace_lyrics(workspace) if workspace else read_lyrics(source)
            if workspace is None and (manifest := document.metadata.get("workspace_manifest")):
                manifest_path = Path(manifest)
                if not manifest_path.is_absolute():
                    manifest_path = source.parent / manifest_path
                try:
                    workspace = load_workspace_project(manifest_path)
                except (OSError, TypeError, ValueError):
                    pass
                else:
                    if source.resolve() == workspace.lyrics_project.resolve():
                        document = read_workspace_lyrics(workspace)
            audio = self.audio_picker.value()
            name = source.stem
            if workspace:
                document.metadata["workspace_manifest"] = str(workspace.manifest)
                audio = str(workspace.audio or workspace.video or "")
                name = workspace.name
            self.load_document(document, audio or None, name)
            self.source_picker.set_value(path)
            if warning := document.metadata.get("legacy_timing_warning"):
                self._report(warning)

        self._guard(load)

    def adopt_saved_revision(self, document: LyricsDocument) -> bool:
        """Accept a saved manifest location without clearing selection or undo history."""
        self._commit_pending()
        current = copy.deepcopy(self.current_document().to_dict())
        saved = copy.deepcopy(document.to_dict())
        for payload in (current, saved):
            payload.get("metadata", {}).pop("workspace_manifest", None)
        if current != saved:
            return False
        self._document.metadata = copy.deepcopy(document.metadata)
        self.mark_saved()
        return True

    def mark_saved(self) -> None:
        self._commit_pending()
        self._saved_document = copy.deepcopy(self._document.to_dict())
        self._saved_audio = self.audio_picker.value()
        self._saved_name = self.name_edit.text()
        self._sync_dirty()

    def select_line(self, index: int, *, seek: bool = True) -> None:
        if self._rendering or not self._document.lines:
            return
        index = min(max(0, index), len(self._document.lines) - 1)
        if not self._guard(self._commit_pending):
            self.lines_table.blockSignals(True)
            self.lines_table.setCurrentCell(self._selected, 0)
            self.lines_table.blockSignals(False)
            return
        self._selected = index
        self._loop_index = index
        self._rendering = True
        self.lines_table.setCurrentCell(index, 0)
        self._rendering = False
        self._render_line()
        self.timeline.set_document(self._document, index)
        if seek and self._document.lines[index].start is not None:
            self.seek(self._document.lines[index].start)

    def _table_selection_changed(self, row, _column, _old_row, _old_column) -> None:
        if row >= 0 and not self._rendering and row != self._selected:
            self.select_line(row)

    def undo(self) -> None:
        self._flush_active_cell()
        if self._has_pending():
            try:
                self._commit_pending()
            except (ValueError, TypeError):
                self._render()
                self._report("已撤销尚未应用的表格草稿。")
                return
        restored, history = travel_history(self._history, self._snapshot())
        if restored is not None:
            self.player.pause()
            self._history = history
            self._document = _history_document(restored)
            self._selected = restored["selected"]
            self._render()

    def redo(self) -> None:
        if not self._guard(self._commit_pending):
            return
        restored, history = travel_history(self._history, self._snapshot(), redo=True)
        if restored is not None:
            self.player.pause()
            self._history = history
            self._document = _history_document(restored)
            self._selected = restored["selected"]
            self._render()

    def _mutate(self, operation: Callable[[LyricsDocument], LyricsDocument], selected=None) -> None:
        def apply():
            self._commit_pending()
            self.player.pause()
            document = self.current_document()
            self._replace(operation(document), selected)

        self._guard(apply)

    def toggle_hidden(self) -> None:
        def toggle(document):
            document.lines[self._selected].hidden = not document.lines[self._selected].hidden
            return document

        self._mutate(toggle)

    def delete_line(self) -> None:
        def delete(document):
            if len(document.lines) <= 1:
                raise ValueError("至少保留一行歌词；可使用隐藏功能。")
            _move_review_lines(document, self._selected, inserted=False)
            document.lines.pop(self._selected)
            return document

        self._mutate(delete)

    def insert_line(self, after: bool = True) -> None:
        selected = self._selected + int(after)

        def insert(document):
            current = document.lines[self._selected]
            if after:
                start = current.end or current.start or 0.0
                following = (
                    document.lines[selected].start if selected < len(document.lines) else None
                )
                end = following if following is not None and following > start else start + 2.0
            else:
                end = current.start or 0.0
                previous = document.lines[self._selected - 1].end if self._selected else 0.0
                start = max(0.0, previous or end - 2.0)
                if end <= start:
                    start, end = max(0.0, end - 0.5), max(0.5, end)
            _move_review_lines(document, selected, inserted=True)
            document.lines.insert(selected, LyricLine("新歌词", start, end))
            return document

        self._mutate(insert, selected)

    def nudge(self, edge: str, delta: float) -> None:
        def change(document):
            original = document.lines[self._selected]
            previous_end = original.end
            validated = nudge_editor_line_timing(
                document,
                document_to_editor_rows(document),
                self._selected + 1,
                start_delta=delta if edge == "start" else 0,
                end_delta=delta if edge == "end" else 0,
                ripple_following=False,
            )
            updated = validated.lines[self._selected]
            original.start, original.end = updated.start, updated.end
            if original.tokens:
                original.tokens[0].start = updated.start
                original.tokens[-1].end = updated.end
            document.metadata["word_timing"] = "manual"
            if self.ripple.isChecked() and previous_end is not None:
                ripple_following_line_timing(
                    document, self._selected + 1, previous_end=previous_end
                )
            return document

        self._mutate(change)

    def _prepare_playhead_menu(self) -> None:
        # Capture the displayed instant before pausing. The media backend can
        # still deliver a queued position while the user chooses the range.
        position = self._display_position_ms / 1000
        line_number = self._selected + 1
        self.player.pause()
        menu = self.align_playhead_button.menu()
        menu.clear()
        menu.addAction(f"第 {line_number} 句首词 → {position:.3f} 秒").setEnabled(False)
        menu.addSeparator()
        for label, scope in (("仅当前句", "line"), ("当前句及之后", "following"), ("整首", "song")):
            menu.addAction(label).triggered.connect(
                lambda _checked=False, key=scope: self._align_to_playhead(line_number, position, key)
            )

    def _align_to_playhead(self, line_number: int, position: float, scope: str) -> None:
        def apply():
            document = self.current_document()
            offset = align_editor_to_playhead(document, line_number, position, scope=scope)
            if not offset:
                self._report("首词已对齐播放头。")
                return
            # Keep valid drafts as a separate undo step only after validation.
            self._commit_pending()
            self._replace(document, selected=line_number - 1)
            self._report(f"第 {line_number} 句首词已对齐到 {position:.3f} 秒，平移 {offset:+.3f} 秒。")

        self._guard(apply)

    def shift_timing(self) -> None:
        def shift(document):
            start_line = self._selected + 1 if self.shift_scope.currentIndex() else 1
            _validated, applied = shift_editor_timeline(
                document,
                document_to_editor_rows(document),
                self.shift_seconds.value(),
                start_line=start_line,
            )
            for line in document.lines[start_line - 1 :]:
                if line.start is not None and line.end is not None:
                    line.start += applied
                    line.end += applied
                    for token in line.tokens:
                        token.start += applied
                        token.end += applied
            if applied:
                document.metadata["word_timing"] = "manual"
            return document

        self._mutate(shift)

    def _boundary_changed(self, index: int, edge: str, seconds: float) -> None:
        if not self._guard(self._commit_pending):
            return
        self.select_line(index, seek=False)
        current = getattr(self._document.lines[self._selected], edge, None)
        if current is not None:
            self.nudge(edge, seconds - current)

    def _tokens_changed(self, entries: list[dict]) -> None:
        self._fill(
            self.tokens_table, [[item["text"], item["start"], item["end"]] for item in entries]
        )
        self._draft_changed()
        if not self.apply_pending():
            self.token_timeline.set_line(self._document.lines[self._selected])

    def add_token(self) -> None:
        rows = self._values(self.tokens_table)
        try:
            start = float(rows[-1][2]) if rows else 0.0
        except ValueError:
            self._report("请先修正现有词块时间。")
            return
        rows.append(["新词", start, start + 0.5])
        self._fill(self.tokens_table, rows)
        self._draft_changed()

    def delete_token(self) -> None:
        row = self.tokens_table.currentRow()
        if self.tokens_table.rowCount() <= 1:
            self._report("至少保留一个词块；删除整句请使用歌词行删除按钮。")
        elif row >= 0:
            self.tokens_table.removeRow(row)
            self._draft_changed()

    def add_pronunciation(self) -> None:
        rows = self._values(self.pronunciation_table)
        rows.append(["", "", "0", "1"])
        self._fill(self.pronunciation_table, rows)
        self._draft_changed()

    def delete_pronunciation(self) -> None:
        row = self.pronunciation_table.currentRow()
        if row >= 0:
            self.pronunciation_table.removeRow(row)
            self._draft_changed()

    def _set_snap(self, enabled: bool) -> None:
        if hasattr(self.timeline, "set_snap_enabled"):
            self.timeline.set_snap_enabled(enabled)
        if hasattr(self.token_timeline, "set_snap_enabled"):
            self.token_timeline.set_snap_enabled(enabled)

    def _configure_preferences(self) -> None:
        """Restore first, then attach writes so opening a page never rewrites settings."""
        preferences = load_preferences()
        rate = float(preferences.get("playback_rate", 1.0))
        rate_index = self.speed.findData(rate)
        if rate_index < 0:
            self.speed.addItem(f"{rate:g}×", rate)
            rate_index = self.speed.count() - 1
        self.speed.setCurrentIndex(rate_index)
        self.ripple.setChecked(bool(preferences.get("ripple_following", True)))
        self.snap.setChecked(bool(preferences.get("snap_enabled", True)))
        self.follow_playback.setChecked(bool(preferences.get("follow_playback", True)))
        zoom = max(1.0, float(preferences.get("global_zoom", 1.0)))
        zoom_index = self.zoom.findData(zoom)
        if zoom_index < 0:
            self.zoom.addItem(f"时间轴 {zoom:g}×", zoom)
            zoom_index = self.zoom.count() - 1
        self.zoom.setCurrentIndex(zoom_index)
        token_zoom = max(1.0, float(preferences.get("token_zoom", 1.0)))
        token_zoom_index = self.token_zoom.findData(token_zoom)
        if token_zoom_index < 0:
            self.token_zoom.addItem(f"逐词 {token_zoom:g}×", token_zoom)
            token_zoom_index = self.token_zoom.count() - 1
        self.token_zoom.setCurrentIndex(token_zoom_index)
        self.token_boundary_mode.setCurrentIndex(
            self.token_boundary_mode.findData(bool(preferences.get("linked_token_boundaries", False)))
        )
        self.speed.currentIndexChanged.connect(
            lambda _: self._persist_preference("playback_rate", float(self.speed.currentData()))
        )
        self.ripple.toggled.connect(
            lambda value: self._persist_preference("ripple_following", value)
        )
        self.snap.toggled.connect(lambda value: self._persist_preference("snap_enabled", value))
        self.follow_playback.toggled.connect(
            lambda value: self._persist_preference("follow_playback", value)
        )
        self.zoom.currentIndexChanged.connect(
            lambda _: self._persist_preference("global_zoom", float(self.zoom.currentData()))
        )
        self.token_zoom.currentIndexChanged.connect(
            lambda _: self._persist_preference("token_zoom", float(self.token_zoom.currentData()))
        )
        self.token_boundary_mode.currentIndexChanged.connect(
            lambda _: self._persist_preference(
                "linked_token_boundaries", bool(self.token_boundary_mode.currentData())
            )
        )

    def _persist_preference(self, key: str, value: object) -> None:
        try:
            save_preferences({key: value})
        except OSError as exc:
            self._report(f"设置已生效，但暂时无法保存到本机：{exc}")

    def return_to_playhead(self) -> None:
        seconds = self.player.position() / 1000
        self.timeline.reveal_position(seconds, center=True)
        self.token_timeline.reveal_position(seconds, center=True)

    def _audio_changed(self, value: str) -> None:
        if self._rendering:
            return
        self.stop_playback()
        self.player.setSource(QUrl.fromLocalFile(str(Path(value).resolve())) if value else QUrl())
        self._sync_dirty()

    def seek(self, seconds: float) -> None:
        target = round(max(0, seconds) * 1000)
        if self.player.duration() > 0:
            target = min(target, self.player.duration())
        self._seek_target_ms = target
        self._seek_deadline = time.monotonic() + 1.0
        self._media_anchor_ms = target
        self._media_anchor_at = time.monotonic()
        self._display_playhead(target, follow=False)
        self.player.setPosition(target)

    def toggle_playback(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
            return
        if not self._guard(self._commit_pending):
            return
        if self.player.source().isEmpty():
            self._report("请先选择校准音频或有声视频。")
            return
        self._loop_index = self._selected
        if self.loop.isChecked() and self._document.lines:
            line = self._document.lines[self._selected]
            if line.start is not None and line.end is not None:
                current = self.player.position() / 1000
                if not line.start <= current < line.end:
                    self.seek(line.start)
        self.player.play()

    def stop_playback(self) -> None:
        self._playhead_timer.stop()
        self._seek_target_ms = None
        self.player.stop()
        self._media_anchor_ms = 0
        self._media_anchor_at = time.monotonic()
        self._display_playhead(0, follow=False)

    def _playback_state_changed(self, state) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        if playing:
            self._media_anchor_ms = (
                self._seek_target_ms if self._seek_target_ms is not None else self.player.position()
            )
            self._media_anchor_at = time.monotonic()
            self._playhead_timer.start()
        else:
            self._playhead_timer.stop()
        self.play_button.setText("暂停" if playing else "播放")
        self.play_button.setIcon(icon("pause" if playing else "play", "white"))

    def _position_changed(self, milliseconds: int) -> None:
        now = time.monotonic()
        if self._seek_target_ms is not None:
            # Backends can emit an old sample while an asynchronous seek is queued.
            # Keep immediate scrub feedback until a nearby position acknowledges it.
            if abs(milliseconds - self._seek_target_ms) > 250 and now < self._seek_deadline:
                return
            self._seek_target_ms = None
        self._media_anchor_ms = milliseconds
        self._media_anchor_at = now
        playing = self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        if playing:
            milliseconds = max(milliseconds, self._display_position_ms)
        self._display_playhead(milliseconds, follow=playing)

    def _advance_playhead(self) -> None:
        if self.player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            return
        if self._seek_target_ms is not None or self._timeline_interacting():
            return
        elapsed = min(.25, max(0.0, time.monotonic() - self._media_anchor_at))
        position = self._media_anchor_ms + round(elapsed * self.player.playbackRate() * 1000)
        if self.player.duration() > 0:
            position = min(position, self.player.duration())
        self._display_playhead(max(position, self._display_position_ms), follow=True)

    def _display_playhead(self, milliseconds: int, *, follow: bool) -> None:
        self._display_position_ms = milliseconds
        seconds = milliseconds / 1000
        self.position_label.setText(f"{int(seconds // 60):02}:{seconds % 60:05.2f}")
        if not self.seek_slider.isSliderDown():
            self.seek_slider.setValue(milliseconds)
        playing = self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        interacting = self._timeline_interacting()
        if playing and not interacting and self.loop.isChecked() and self._document.lines:
            line = self._document.lines[min(self._loop_index, len(self._document.lines) - 1)]
            if line.end is not None and line.start is not None and seconds >= line.end:
                self.seek(line.start)
                return
        if (
            playing and self.follow_playback.isChecked() and not interacting
            and not self.loop.isChecked() and not self._has_pending()
        ):
            active = next(
                (
                    index
                    for index, line in enumerate(self._document.lines)
                    if not line.hidden
                    and line.start is not None
                    and line.end is not None
                    and line.start <= seconds < line.end
                ),
                None,
            )
            if active is not None and active != self._selected:
                self.select_line(active, seek=False)
        self.preview.set_position(seconds)
        self.timeline.set_position(seconds)
        self.token_timeline.set_position(seconds)
        if follow and playing and not interacting and self.follow_playback.isChecked():
            self.timeline.reveal_position(seconds)
            self.token_timeline.reveal_position(seconds)

    def export_to(self, directory: str) -> list[str]:
        """Synchronous export for tests/automation; the interactive UI uses a worker."""
        self._commit_pending()
        document, files = _write_exports(
            self.current_document(), directory, self.name_edit.text(), self.audio_picker.value()
        )
        self._document = document
        self._last_export_dir = directory
        self._render()
        self.mark_saved()
        return files

    def export_dialog(self) -> bool:
        """Choose a destination and submit a background save, returning acceptance."""
        return self._export()

    def _export(self, *, after_saved: Callable | None = None) -> bool:
        if not self._guard(self._commit_pending) or not self._document.lines:
            return False
        directory = QFileDialog.getExistingDirectory(
            self, "选择保存工程和导出歌词的目录", self._last_export_dir
        )
        if not directory:
            return False
        self.stop_playback()
        source = self.current_document()
        audio, name = self.audio_picker.value(), self.name_edit.text()

        def task(log):
            log("正在保存工程与歌词格式……")
            return _write_exports(source, directory, name, audio)

        def saved(result):
            document, files = result
            matches_export = False
            try:
                matches_export = (
                    self.name_edit.text() == name
                    and self.audio_picker.value() == audio
                    and self.current_document().to_dict() == source.to_dict()
                )
            except (ValueError, TypeError, IndexError):
                # A new, invalid form draft still belongs to the user. The
                # background job saved its earlier snapshot, not this draft.
                pass
            if matches_export:
                self._document = document
                self._render()
                self.mark_saved()
            self._last_export_dir = directory
            message = f"已保存 {len(files)} 个文件至 {directory}"
            if not matches_export:
                self._sync_dirty()
                message += "；已导出开始保存时的版本，之后的修改仍保留在编辑器中，尚未保存。"
            self._report(message)
            if after_saved and matches_export and not self.is_dirty:
                after_saved()

        return self.runner.submit("保存歌词工程", task, saved)

    def _handoff(self) -> None:
        def send():
            self._commit_pending()
            self.stop_playback()
            self.handoff.emit(self.current_document())
            self._report("已将当前歌词交给制作页，修改仍保留在编辑器中。")

        self._guard(send)

    def _open_export_directory(self) -> None:
        if self._last_export_dir:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._last_export_dir))
        else:
            self._report("保存导出后可打开输出目录。")
