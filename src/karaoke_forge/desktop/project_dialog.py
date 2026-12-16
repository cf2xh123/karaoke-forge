"""One-page project setup with optional processing, style and output settings."""

from __future__ import annotations

import copy
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..web import _default_output_root, _link_source_ids, _safe_stem
from .common import PathPicker
from .make_page import MakePage
from .quick_start import AUDIO, COVER, LYRICS, VIDEO, ProjectInputs, file_filter, matching_lyrics

SOURCE_CHOICES = (
    ("本地歌词文件", "local"),
    ("粘贴歌词", "paste"),
    ("网易云音乐", "netease"),
    ("QQ 音乐", "qqmusic"),
    ("UtaTen 日语歌词", "utaten"),
    ("自动识别音频（无歌词）", "recognize"),
)
_LINKS = {"netease": "netease_link", "qqmusic": "qqmusic_link", "utaten": "utaten_link"}
_SUPPLEMENT_SOURCES = {"local", "paste"}
_PRIVATE_FIELDS = {"music_u", "cookie_browser_profile", "cookie_browser"}
_MATERIAL_FIELDS = {
    "audio_file", "video_file", "lyrics_file", "cover_file", "pasted_lyrics", "font_files",
    "output_name", "netease_link", "qqmusic_link", "utaten_link", "rights_confirmed",
    "source_refs", "utaten_pronunciation_only", "lyrics_source_asset", "pending_lyrics_source",
    "preserve_lyrics_source", "lyrics_timebase",
    "prefer_netease_audio",
}


class _SettingsRunner(QObject):
    """A project draft cannot enqueue production or account tasks."""

    busy_changed = Signal(bool)
    message = Signal(str)
    is_busy = False

    def submit(self, *_args, **_kwargs) -> bool:
        return False


def lyrics_source_summary(settings: dict) -> str:
    """Describe the source that the existing production pipeline would use."""
    if settings.get("lyrics_file"):
        return "本地歌词文件"
    if str(settings.get("pasted_lyrics") or "").strip():
        return "粘贴歌词"
    names = [label for label, source in SOURCE_CHOICES if settings.get(_LINKS.get(source, ""))]
    return " / ".join(names) if names else "自动识别音频"


class ProjectDialog(QDialog):
    """Collect a complete project draft without changing the running workspace."""

    def __init__(
        self, parent=None, *, settings: dict | None = None,
        default_settings: dict | None = None, directory: str | Path | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("projectDialog")
        editing = settings is not None
        self.editing = editing
        inherited = settings if editing else default_settings or {}
        self._settings = copy.deepcopy({
            key: value for key, value in (inherited or {}).items()
            if key not in _PRIVATE_FIELDS and (editing or key not in _MATERIAL_FIELDS)
        })
        if not editing:
            self._settings["audio_offset"] = 0.0
        self._suggested_name = ""
        self._suggested_directory = ""
        self._suggested_lyrics = ""
        settings = self._settings
        self._video_was_audio = bool(
            settings.get("video_file") and not settings.get("audio_file")
            and not settings.get("prefer_netease_audio")
        )
        self.setWindowTitle("项目设置" if editing else "新建项目")
        self.resize(720, 710)
        self.setMinimumSize(420, 480)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 10, 18, 14)
        self.step_label = QLabel()
        self.step_label.setWordWrap(True)
        self.step_label.setObjectName("pageTitle")
        root.addWidget(self.step_label)
        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)
        self.settings_page = MakePage(_SettingsRunner(self), embedded=True, settings_only=True)
        self.settings_page.apply_material_settings(settings)
        self.stack.addWidget(self._setup_page(directory))
        self.stack.addWidget(self.settings_page)
        self.stack.addWidget(self._confirmation_page())
        self._add_footer(root)
        self._bind_sources()
        self.set_step(0)
        self.source.setFocus()

    def _setup_page(self, directory: str | Path | None) -> QScrollArea:
        settings = self._settings
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        body = QWidget()
        body.setObjectName("setupBody")
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 8, 0)
        form = MakePage._group(layout, "歌曲与歌词")
        self.name_edit = QLineEdit(str(settings.get("output_name") or ""))
        self.directory_picker = PathPicker(directory=True)
        self.directory_picker.set_value(str(directory or ""))
        self.directory_picker.edit.setReadOnly(self.editing)
        if self.editing and not directory:
            self.directory_picker.edit.setPlaceholderText("保存时选择工程文件夹")
        self.directory_picker.button.setVisible(not self.editing)
        self.directory_picker.setAcceptDrops(not self.editing)
        self.source = QComboBox()
        for label, value in SOURCE_CHOICES:
            self.source.addItem(label, value)
        form.addRow("歌词来源", self.source)

        self.file_label = QLabel("歌词文件")
        self.lyrics_picker = PathPicker(file_filter("歌词与字幕", (*LYRICS, ".json")))
        self.lyrics_picker.set_value(str(settings.get("lyrics_file") or ""))
        self.paste_label = QLabel("歌词正文")
        self.pasted_lyrics = QPlainTextEdit(str(settings.get("pasted_lyrics") or ""))
        self.pasted_lyrics.setPlaceholderText("在这里粘贴整首歌词，支持纯文本、LRC 和 YRC")
        self.pasted_lyrics.setFixedHeight(94)
        self.link_label = QLabel("歌曲链接")
        self.link_edit = QLineEdit()
        self.source_note = QLabel()
        self.source_note.setWordWrap(True)
        self.source_note.setObjectName("setupHint")
        form.addRow(self.link_label, self.link_edit)

        self.audio_mode_label = QLabel("歌曲音频")
        self.audio_mode = QComboBox()
        self.audio_mode.addItem("使用本地音频 / 有声 MV", "local")
        self.audio_mode.addItem("从网易云获取在线音频", "online")
        form.addRow(self.audio_mode_label, self.audio_mode)
        self.audio_label = QLabel("音频或 MV")
        self.audio_picker = PathPicker(file_filter("歌曲与视频", AUDIO + VIDEO))
        self.audio_picker.set_value(str(
            settings.get("audio_file") or (settings.get("video_file") if self._video_was_audio else "") or ""
        ))
        form.addRow(self.audio_label, self.audio_picker)
        form.addRow(self.file_label, self.lyrics_picker)
        form.addRow(self.paste_label, self.pasted_lyrics)
        form.addRow(self.source_note)
        self.other_sources = QWidget()
        alternatives = QHBoxLayout(self.other_sources)
        alternatives.setContentsMargins(0, 0, 0, 0)
        self.paste_button = QPushButton("粘贴歌词")
        self.paste_button.clicked.connect(self._select_paste)
        alternatives.addWidget(self.paste_button)
        recognize = QPushButton("没有歌词，自动识别")
        recognize.clicked.connect(lambda: self.source.setCurrentIndex(self.source.findData("recognize")))
        alternatives.addWidget(recognize)
        alternatives.addStretch()
        form.addRow(self.other_sources)
        self.audio_note = QLabel()
        self.audio_note.setWordWrap(True)
        self.audio_note.setObjectName("setupHint")
        form.addRow(self.audio_note)
        self.rights = QCheckBox("我确认拥有歌曲及歌词使用权")
        self.rights.setChecked(bool(settings.get("rights_confirmed")))
        form.addRow(self.rights)

        self.visual_toggle = QCheckBox("自选 MV 画面或封面（没有画面时使用内置封面）")
        form.addRow(self.visual_toggle)
        self.visuals = QWidget()
        visual_form = QFormLayout(self.visuals)
        visual_form.setContentsMargins(0, 0, 0, 0)
        visual_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.video_picker = PathPicker(file_filter("视频", VIDEO))
        self.video_picker.set_value(
            str(settings.get("video_file") or "") if not self._video_was_audio else ""
        )
        self.cover_picker = PathPicker(file_filter("图像", COVER))
        self.cover_picker.set_value(str(settings.get("cover_file") or ""))
        visual_form.addRow("独立画面 MV（可选）", self.video_picker)
        visual_form.addRow("专辑封面（可选）", self.cover_picker)
        form.addRow(self.visuals)
        self.visuals.hide()
        self.visual_toggle.toggled.connect(self.visuals.setVisible)
        self.visual_toggle.setChecked(bool(self.video_picker.value() or self.cover_picker.value()))
        self.video_picker.changed.connect(self._show_visuals)
        self.cover_picker.changed.connect(self._show_visuals)

        alignment = MakePage._group(layout, "歌词对齐")
        for key, label in (
            ("language", "歌曲语言"), ("model", "识别档位"), ("timing_refinement", "已有时间"),
        ):
            control = self.settings_page.controls[key]
            # Reuse the actual settings widgets so there is only one draft.
            old_form = control.parentWidget().layout()
            old_form.takeRow(control).labelItem.widget().deleteLater()
            alignment.addRow(label, control)
        hint = QLabel("自动模式保留已有逐字时间。高亮不准时可选“强制检查”，首次识别可能下载模型。")
        hint.setObjectName("setupHint")
        hint.setWordWrap(True)
        alignment.addRow(hint)
        destination = MakePage._group(layout, "工程保存位置")
        destination.addRow("项目名称", self.name_edit)
        destination.addRow("项目文件夹", self.directory_picker)
        for section in (form, alignment, destination):
            section.setVerticalSpacing(6)
            for row in range(section.rowCount()):
                item = section.itemAt(row, QFormLayout.ItemRole.LabelRole)
                if item and item.widget():
                    item.widget().setMinimumWidth(74)
        layout.addStretch()
        scroll.setWidget(body)
        return scroll

    def _confirmation_page(self) -> QWidget:
        confirmation = QWidget()
        summary_layout = QVBoxLayout(confirmation)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        summary_layout.addWidget(self.summary)
        note = QLabel(
            "保存后保留当前歌词与编辑，修改歌词来源后可在编辑器中重新生成时间轴。"
            if self.editing else
            "确认后先保存工程，素材齐备时自动载入歌词 / 生成时间轴，完成后进入编辑。"
            "在线来源会按所选设置获取歌曲与歌词，首次 AI 识别可能下载模型；缺少音频时先保存配置。"
        )
        note.setWordWrap(True)
        summary_layout.addWidget(note)
        summary_layout.addStretch()
        return confirmation

    def _add_footer(self, root: QVBoxLayout) -> None:
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.hide()
        self.error.setStyleSheet("color: #a33320;")
        root.addWidget(self.error)
        footer = QHBoxLayout()
        self.back_button = QPushButton("上一步")
        self.next_button = QPushButton("下一步")
        self.back_button.clicked.connect(lambda: self.set_step(self.stack.currentIndex() - 1))
        self.next_button.clicked.connect(self.next_step)
        footer.addWidget(self.back_button)
        footer.addWidget(self.next_button)
        footer.addStretch()
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.save_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.save_button.setText("保存项目设置" if self.editing else "保存并生成时间轴")
        self.save_button.setProperty("primary", True)
        self.save_button.setDefault(True)
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        footer.addWidget(self.buttons)
        root.addLayout(footer)

    def _bind_sources(self) -> None:
        settings = self._settings
        self._links = {source: str(settings.get(key) or "") for source, key in _LINKS.items()}
        selected = "local"
        if not settings.get("lyrics_file"):
            if settings.get("pasted_lyrics"):
                selected = "paste"
            else:
                selected = next(
                    (source for source, link in self._links.items() if link),
                    "recognize" if self.editing else "local",
                )
        self.source.setCurrentIndex(self.source.findData(selected))
        self._previous_source = selected
        self.link_edit.setText(self._links.get(selected, ""))
        if selected == "netease" and (settings.get("prefer_netease_audio") or not self.audio_picker.value()):
            self.audio_mode.setCurrentIndex(1)
        self.source.currentIndexChanged.connect(self._source_changed)
        self.audio_mode.currentIndexChanged.connect(self._refresh)
        self.audio_picker.changed.connect(self._refresh_local_hint)
        self.lyrics_picker.changed.connect(self._refresh_local_hint)
        if not self.editing:
            self.audio_picker.changed.connect(self._song_selected)
            self.lyrics_picker.changed.connect(self._suggest_destination)
            self.name_edit.textChanged.connect(self._suggest_directory)
            self.link_edit.textChanged.connect(self._suggest_destination)
            self.settings_page.controls["output_root"].changed.connect(self._suggest_directory)
        self._refresh()

    def prefill(self, inputs: ProjectInputs) -> None:
        """Populate an unsubmitted draft. Never infer consent to online access."""
        self.source.setCurrentIndex(self.source.findData(inputs.source))
        if inputs.source == "netease" and not inputs.song:
            self.audio_mode.setCurrentIndex(self.audio_mode.findData("online"))
        self.link_edit.setText(inputs.link)
        self.lyrics_picker.set_value(inputs.lyrics)
        self.audio_picker.set_value(inputs.song)
        self.video_picker.set_value(inputs.video)
        self.cover_picker.set_value(inputs.cover)
        if inputs.link:
            self.link_edit.setFocus()
        elif inputs.lyrics or self.lyrics_picker.value():
            self.save_button.setFocus()
        else:
            self.lyrics_picker.edit.setFocus()

    def _show_visuals(self, value: str) -> None:
        if value:
            self.visual_toggle.setChecked(True)

    def _select_paste(self) -> None:
        self.source.setCurrentIndex(self.source.findData("paste"))
        self.pasted_lyrics.setFocus()

    def _refresh_local_hint(self) -> None:
        local = self.source.currentData() == "local"
        song = bool(self.audio_picker.value())
        lyrics = self.lyrics_picker.value()
        self.other_sources.setVisible(local and song and not lyrics)
        if local:
            if not song:
                hint = "可拖入音频或有声 MV，自动查找同名歌词。没有音频时可先保存工程。"
            elif not lyrics:
                hint = "请选择配套歌词文件，也可以粘贴歌词或直接识别歌曲。"
            elif lyrics == self._suggested_lyrics:
                hint = "已找到同名歌词。可直接保存，或点“浏览”更换歌词。"
            else:
                hint = "将使用所选歌词文件。"
            self.source_note.setText(hint)

    def _song_selected(self, path: str) -> None:
        song = Path(path)
        # Only replace our own suggestion. Explicitly selected lyrics take priority.
        if self.lyrics_picker.value() == self._suggested_lyrics:
            self._suggested_lyrics = matching_lyrics(song) if song.is_file() else ""
            self.lyrics_picker.set_value(self._suggested_lyrics)
        self._suggest_destination()

    def _suggest_destination(self) -> None:
        if self.editing:
            return
        source = self.source.currentData()
        path = self.audio_picker.value() or (self.lyrics_picker.value() if source == "local" else "")
        if self.name_edit.text() == self._suggested_name:
            # An empty online name lets preparation supply the official song title.
            self._suggested_name = "" if source in _LINKS else Path(path).stem
            self.name_edit.setText(self._suggested_name)
        self._suggest_directory()

    def _suggest_directory(self) -> None:
        if self.directory_picker.value() != self._suggested_directory:
            return
        source = self.source.currentData()
        name = self.name_edit.text().strip()
        if source in _LINKS and self.link_edit.text().strip():
            link = self.link_edit.text().strip()
            ids = _link_source_ids(
                link if source == "netease" else None,
                link if source == "qqmusic" else None,
                link if source == "utaten" else None,
            )
            name = name or f"{source}-{ids.get(source, 'song')}"
        elif not (self.audio_picker.value() or source == "paste"
                  or (source == "local" and Path(self.lyrics_picker.value()).is_file())):
            name = ""
        root = self.settings_page.controls["output_root"].value()
        try:
            directory = Path(root).expanduser() if root else _default_output_root()
        except RuntimeError:
            # The user may still be typing a home-directory shortcut.
            directory = None
        if not name or directory is None:
            self._suggested_directory = ""
            self.directory_picker.set_value("")
            return
        base = directory / _safe_stem(name)
        candidate = base
        suffix = 2
        while candidate.exists():
            candidate = base.with_name(f"{base.name}-{suffix}")
            suffix += 1
        self._suggested_directory = str(candidate)
        self.directory_picker.set_value(str(candidate))

    def set_step(self, index: int) -> None:
        index = max(0, min(2, index))
        self.stack.setCurrentIndex(index)
        self.step_label.setText((
            "项目设置" if self.editing else "新建工程", "外观与高级设置", "工程摘要",
        )[index])
        self.back_button.setVisible(index > 0)
        self.back_button.setText("返回素材" if index == 1 else "上一步")
        self.next_button.setText("更多设置…" if index == 0 else "查看摘要")
        self.next_button.setVisible(index < 2)
        self.error.clear()
        self.error.hide()
        if index == 2:
            values = self.project_settings()
            model = self.settings_page.controls["model"].currentText()
            language = self.settings_page.controls["language"].currentText()
            audio = values['audio_file'] or values.get('video_file') or '稍后补充'
            if self.source.currentData() == "netease" and self.audio_mode.currentData() == "online":
                audio = "网易云在线音频（载入时获取）"
            self.summary.setText(
                f"项目：{values['output_name'] or '使用在线歌名'}\n\n文件夹：{self.project_directory() or '保存时选择工程文件夹'}\n\n"
                f"歌词：{lyrics_source_summary(values)}\n"
                f"音频：{audio}\n\n"
                f"对齐：{language} · {model}\n字幕：{values['font']} · {values['font_size']}\n"
                f"输出：{values['quality']} · {'原声' if values['export_original'] else ''}"
                f"{' / 伴奏' if values['export_instrumental'] else ''}\n"
                f"视频输出目录：{values['output_root']}"
            )

    def next_step(self) -> None:
        if message := self._validation_error(check_processing=self.stack.currentIndex() > 0):
            self.error.setText(message)
            self.error.show()
            return
        self.set_step(self.stack.currentIndex() + 1)

    def _source_changed(self) -> None:
        if self._previous_source in _LINKS:
            self._links[self._previous_source] = self.link_edit.text()
        self._previous_source = self.source.currentData()
        self.link_edit.setText(self._links.get(self._previous_source, ""))
        self.error.clear()
        self.error.hide()
        self._refresh()
        self._suggest_destination()

    def _refresh(self) -> None:
        source = self.source.currentData()
        online = source in _LINKS
        for widget in (self.file_label, self.lyrics_picker):
            widget.setVisible(source == "local")
        for widget in (self.paste_label, self.pasted_lyrics):
            widget.setVisible(source == "paste")
        for widget in (self.link_label, self.link_edit, self.rights):
            widget.setVisible(online)
        for widget in (self.audio_mode_label, self.audio_mode):
            widget.setVisible(source == "netease")
        local_audio = source != "netease" or self.audio_mode.currentData() == "local"
        self.audio_label.setVisible(local_audio)
        self.audio_picker.setVisible(local_audio)
        self.link_label.setText("歌词页链接" if source == "utaten" else "歌曲链接")
        self.link_edit.setPlaceholderText({
            "netease": "https://music.163.com/song?id=… 或分享链接",
            "qqmusic": "QQ 音乐单曲链接",
            "utaten": "https://utaten.com/lyric/…",
        }.get(source, ""))
        self.source_note.setText({
            "paste": "一行一句。带时间的歌词会保留时间标记，纯文本按演唱对齐。",
            "netease": "导入该歌曲的公开歌词、翻译及可用的逐字时间轴。",
            "qqmusic": "导入公开歌词与翻译；QQ 音乐音频请使用本地文件。",
            "utaten": "导入日语歌词和官方假名；歌曲音频请使用本地文件。",
            "recognize": "按本地音频自动识别歌词。已有准确歌词时，选择文件或粘贴通常更可靠。",
        }.get(source, ""))
        self._refresh_local_hint()
        self.audio_note.setVisible(not local_audio)
        self.audio_note.setText("保存后按账号权限获取音频。如需登录，请使用“网易云账号”菜单。")
        self.name_edit.setPlaceholderText(
            "请填写项目名称" if self._settings.get("output_name")
            else "留空自动使用在线歌名" if online else "默认使用歌曲文件名"
        )
        self.settings_page.tabs.setTabVisible(1, source in _SUPPLEMENT_SOURCES)

    def project_directory(self) -> str:
        """Keep the project folder independent of the production output directory."""
        return self.directory_picker.value()

    def project_settings(self) -> dict:
        """Return the entire draft, excluding credentials held by the real session."""
        processing = self.settings_page.get_settings()
        materials = self.material_settings()
        video = self.video_picker.value() if self.visual_toggle.isChecked() else ""
        cover = self.cover_picker.value() if self.visual_toggle.isChecked() else ""
        result = {**self._settings, **processing, **materials, "cover_file": cover}
        if video and materials.get("video_file"):
            # A voiced MV can supply the song while another video supplies only
            # the picture. Keep the selected song when replacing its visuals.
            result["audio_file"] = materials["video_file"]
        if video or not materials.get("video_file"):
            result["video_file"] = video
        if self.source.currentData() in _SUPPLEMENT_SOURCES and processing["utaten_pronunciation_only"]:
            result.update(
                utaten_link=processing["utaten_link"], use_utaten_lyrics=False,
                utaten_pronunciation_only=True, rights_confirmed=processing["rights_confirmed"],
            )
        return {key: copy.deepcopy(value) for key, value in result.items() if key not in _PRIVATE_FIELDS}

    def material_settings(self) -> dict:
        """Return explicit, exclusive sources, including clears for inactive fields."""
        source = self.source.currentData()
        audio = self.audio_picker.value()
        online_audio = source == "netease" and self.audio_mode.currentData() == "online"
        if online_audio:
            # After preparation this is the archived download. Reuse it for
            # unrelated project setting changes, but never for a different song.
            audio = str(self._settings.get("audio_file") or "") if (
                self._settings.get("prefer_netease_audio")
                and self.link_edit.text().strip() == str(self._settings.get("netease_link") or "").strip()
            ) else ""
        result = {
            "output_name": self.name_edit.text().strip(),
            "audio_file": audio,
            "lyrics_file": "",
            "pasted_lyrics": "",
            "netease_link": "",
            "qqmusic_link": "",
            "utaten_link": "",
            "use_netease_lyrics": source == "netease",
            "use_qqmusic_lyrics": source == "qqmusic",
            "use_utaten_lyrics": source == "utaten",
            "utaten_pronunciation_only": False,
            "rights_confirmed": source in _LINKS and self.rights.isChecked(),
            "prefer_netease_audio": online_audio,
        }
        if Path(audio).suffix.lower() in VIDEO:
            result.update(audio_file="", video_file=audio)
        elif self._video_was_audio:
            result["video_file"] = ""
        # An old video's audio must not silently override a deliberate online choice.
        if online_audio:
            result["video_file"] = ""
        if source == "local":
            result["lyrics_file"] = self.lyrics_picker.value()
        elif source == "paste":
            result["pasted_lyrics"] = self.pasted_lyrics.toPlainText().strip()
        elif source in _LINKS:
            result[_LINKS[source]] = self.link_edit.text().strip()
        return result

    def _validation_error(self, *, check_processing: bool = True) -> str:
        values = self.material_settings()
        source = self.source.currentData()
        message = ""
        if not values["output_name"] and (source not in _LINKS or self._settings.get("output_name")):
            message = "请填写项目名称。"
        elif not self.editing and not self.project_directory():
            message = "请选择项目文件夹；工程与视频输出目录分别保存。"
        elif self.project_directory() and Path(self.project_directory()).is_file():
            message = "项目文件夹不能是已有文件，请选择文件夹。"
        elif source == "local" and not values["lyrics_file"]:
            message = "请选择歌词文件，或改用其他歌词来源。"
        elif source == "paste" and not values["pasted_lyrics"]:
            message = "请粘贴歌词正文。"
        elif source in _LINKS and not values[_LINKS[source]]:
            message = "请填写所选来源的链接。"
        elif source in _LINKS and not values["rights_confirmed"]:
            message = "获取在线内容前，请确认歌曲及歌词使用权。"
        elif (
            source == "netease" and self.audio_mode.currentData() == "local"
            and not (values["audio_file"] or values.get("video_file"))
        ):
            message = "已选择使用本地音频，请选择文件；需要在线音频时请切换上方音频选项。"
        elif source == "recognize" and not (values["audio_file"] or values.get("video_file")):
            message = "自动识别需要先选择本地音频或有声 MV。"
        if not message and check_processing and source in _SUPPLEMENT_SOURCES:
            processing = self.settings_page.get_settings()
            if processing["utaten_pronunciation_only"]:
                if not processing["utaten_link"]:
                    message = "请填写用于补充官方注音的 UtaTen 页面链接。"
                elif not processing["rights_confirmed"]:
                    message = "补充在线官方注音前，请在官方注音中确认使用权。"
        return message

    def accept(self) -> None:
        if message := self._validation_error(check_processing=False):
            self.set_step(0)
            self.error.setText(message)
            self.error.show()
            return
        if message := self._validation_error():
            self.set_step(1)
            self.error.setText(message)
            self.error.show()
            return
        super().accept()
