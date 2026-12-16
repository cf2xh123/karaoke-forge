"""Collect local files or a share link without opening a project or going online."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtSvgWidgets import QSvgWidget
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from .. import netease, qqmusic, utaten
from .icons import ASSETS, icon

AUDIO = (".wav", ".mp3", ".flac", ".m4a", ".ogg", ".aac", ".opus")
VIDEO = (".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v")
LYRICS = (".yrc", ".elrc", ".lrc", ".ass", ".srt", ".vtt", ".txt")
COVER = (".png", ".jpg", ".jpeg", ".webp", ".bmp")


def file_filter(title: str, extensions: tuple[str, ...]) -> str:
    return f"{title} ({' '.join('*' + ext for ext in extensions)});;所有文件 (*)"


def matching_lyrics(song: Path) -> str:
    """Only suggest same-stem files, preferring formats with word timing."""
    for suffix in (".yrc", ".enhanced.lrc", *LYRICS[1:]):
        candidate = song.with_name(song.stem + suffix)
        if candidate.is_file():
            return str(candidate)
    return ""


@dataclass(frozen=True)
class ProjectInputs:
    song: str = ""
    lyrics: str = ""
    video: str = ""
    cover: str = ""
    source: str = "local"
    link: str = ""

    @classmethod
    def from_files(cls, paths: list[str]) -> ProjectInputs:
        selected = {}
        groups = {"音频": AUDIO, "视频": VIDEO, "歌词": (*LYRICS, ".json"), "封面": COVER}
        for value in paths:
            path = Path(value)
            kind = next((k for k, exts in groups.items() if path.suffix.lower() in exts), None)
            if kind is None or not path.is_file():
                raise ValueError(f"无法导入 {path.name}，请选择本地歌曲、视频、歌词或封面。")
            if kind in selected:
                raise ValueError(f"一次制作一首歌，请只选择一个{kind}文件。")
            selected[kind] = str(path)
        audio, video = selected.get("音频", ""), selected.get("视频", "")
        if not audio and not video:
            raise ValueError("请同时选择歌曲音频或有声 MV。已有工程可用“打开工程”。")
        return cls(
            song=audio or video, video=video if audio else "",
            lyrics=selected.get("歌词", ""), cover=selected.get("封面", ""),
        )

    @classmethod
    def from_link(cls, text: str) -> ProjectInputs:
        match = re.search(r"""https?://[^\s<>"']+""", text, re.IGNORECASE)
        try:
            host = urlsplit(match.group()).hostname if match else None
        except ValueError:
            host = None
        for source, hosts in (
            ("netease", netease._DIRECT_HOSTS | netease._SHORT_HOSTS),
            ("qqmusic", qqmusic._DIRECT_HOSTS | qqmusic._SHORT_HOSTS),
            ("utaten", utaten._ALLOWED_HOSTS),
        ):
            if host in hosts:
                return cls(source=source, link=text.strip())
        raise ValueError("请粘贴网易云、QQ 音乐单曲链接或 UtaTen 歌词页链接。")


class QuickStart(QFrame):
    selected = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.setAcceptDrops(True)
        self.setObjectName("quickStart")
        self.setMaximumWidth(746)
        self.setMinimumWidth(590)
        root = QVBoxLayout(self)
        root.setContentsMargins(1, 1, 1, 1)
        root.setSpacing(0)
        hero = QFrame()
        hero.setObjectName("studioHero")
        banner = QHBoxLayout(hero)
        banner.setContentsMargins(32, 0, 8, 0)
        intro = QVBoxLayout()
        intro.addStretch()
        title = QLabel("开始制作一首歌")
        title.setObjectName("studioTitle")
        intro.addWidget(title)
        hint = QLabel("导入歌曲    →    试听校准    →    导出视频")
        hint.setObjectName("studioSteps")
        intro.addWidget(hint)
        intro.addStretch()
        banner.addLayout(intro, 1)
        artwork = QSvgWidget(str(ASSETS / "studio.svg"))
        artwork.setFixedSize(296, 154)
        banner.addWidget(artwork)
        root.addWidget(hero)
        layout = QVBoxLayout()
        layout.setContentsMargins(30, 26, 30, 28)
        layout.setSpacing(20)
        root.addLayout(layout)
        local = QFrame()
        local.setObjectName("songDrop")
        files = QHBoxLayout(local)
        files.setContentsMargins(18, 18, 18, 18)
        drop_text = QVBoxLayout()
        local_title = QLabel("拖入音频或有声 MV")
        local_title.setObjectName("importTitle")
        drop_text.addWidget(local_title)
        details = QLabel("自动匹配同名歌词，也可一起拖入歌词和封面")
        details.setObjectName("setupHint")
        details.setWordWrap(True)
        drop_text.addWidget(details)
        files.addLayout(drop_text, 1)
        self.choose = QPushButton("选择文件")
        self.choose.setIcon(icon("open", "#ffffff"))
        self.choose.setProperty("primary", True)
        self.choose.clicked.connect(self._browse)
        files.addWidget(self.choose)
        layout.addWidget(local)
        row = QHBoxLayout()
        row.setSpacing(10)
        self.link = QLineEdit()
        self.link.addAction(icon("link"), QLineEdit.ActionPosition.LeadingPosition)
        self.link.setPlaceholderText("粘贴网易云、QQ 音乐或 UtaTen 链接")
        self.link.setClearButtonEnabled(True)
        self.link.setAcceptDrops(False)
        self.link.returnPressed.connect(self._online)
        row.addWidget(self.link, 1)
        online = QPushButton("导入链接")
        online.clicked.connect(self._online)
        row.addWidget(online)
        layout.addLayout(row)
        self.error = QLabel()
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        self.error.setWordWrap(True)
        self.error.setStyleSheet("color: #a33320;")
        self.error.hide()
        layout.addWidget(self.error)

    def _browse(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择歌曲，可一起选择歌词和封面", "",
            file_filter("歌曲与配套素材", AUDIO + VIDEO + LYRICS + (".json",) + COVER),
        )
        if paths:
            self._submit(paths)

    def _online(self) -> None:
        self._submit(self.link.text())

    def _submit(self, value: list[str] | str) -> None:
        try:
            draft = (
                ProjectInputs.from_link(value) if isinstance(value, str)
                else ProjectInputs.from_files(value)
            )
        except ValueError as exc:
            self.error.setText(str(exc))
            self.error.show()
            return
        self.error.hide()
        self.selected.emit(draft)

    def dragEnterEvent(self, event) -> None:
        urls = event.mimeData().urls()
        if urls and all(url.isLocalFile() for url in urls):
            self._show_drop(True)
            event.acceptProposedAction()

    def dragLeaveEvent(self, event) -> None:
        self._show_drop(False)
        super().dragLeaveEvent(event)

    def _show_drop(self, active: bool) -> None:
        self.setProperty("dragging", active)
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    def dropEvent(self, event) -> None:
        self._show_drop(False)
        urls = event.mimeData().urls()
        if urls and all(url.isLocalFile() for url in urls):
            event.acceptProposedAction()
            # Release the operating system's drag session before opening a modal dialog.
            paths = [url.toLocalFile() for url in urls]
            QTimer.singleShot(0, self, lambda: self._submit(paths))
