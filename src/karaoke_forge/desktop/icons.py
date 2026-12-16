"""Small vector icons for the native workspace."""

from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QDir, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

ASSETS = Path(__file__).parents[1] / "assets"
QDir.addSearchPath("kfAssets", str(ASSETS))


def write_default_cover(directory: str) -> Path:
    """Render the home screen sleeve to a private PNG for audio-only exports."""
    target = Path(directory) / "default-cover.png"
    art = QSvgRenderer(str(ASSETS / "studio.svg"))
    if not art.elementExists("album-art"):
        raise ValueError("内置封面不可用，请在项目设置中选择一张封面。")
    # This runs in the render worker. QPixmap requires the GUI thread.
    image = QImage(1024, 1024, QImage.Format.Format_RGB32)
    image.fill(QColor("#14a88c"))
    with QPainter(image) as painter:
        art.render(painter, "album-art", QRectF(image.rect()))
    if not image.save(str(target)):
        raise OSError("无法写入内置封面，请检查临时目录的可用空间。")
    return target

_PATHS = {
    "wave": "M3 10v4m4-8v12m5-16v20m5-15v10m4-7v4",
    "play": "M7 4l13 8-13 8z",
    "pause": "M8 5v14m8-14v14",
    "studio": "M3 4h18v16H3zM7 11v2m3-5v8m4-6v4m3-5v6",
    "lyrics": "M4 5h12M4 10h8M4 15h6m8 2V8l3 1m-3 8a3 3 0 1 0-6 0 3 3 0 1 0 6 0",
    "settings": "M3 7h3m4 0h11M3 17h11m4 0h3M10 7a2 2 0 1 0-4 0 2 2 0 1 0 4 0M18 17a2 2 0 1 0-4 0 2 2 0 1 0 4 0",
    "plus": "M12 5v14M5 12h14",
    "open": "M3 19V5h7l2 3h8v3M3 19l3-8h16l-3 8z",
    "recent": "M3 5v5h5M3 10a9 9 0 1 1 2 8M12 7v5l4 2",
    "link": "M10 14l4-4M8 11l-3 3a4 4 0 0 0 6 6l3-3M16 13l3-3a4 4 0 0 0-6-6l-3 3",
    "save": "M4 3h12l4 4v14H4zM8 3v6h8V3M8 21v-8h8v8",
    "export": "M12 3v12M7 8l5-5 5 5M4 14v6h16v-6",
}


@lru_cache(maxsize=48)
def icon(name: str, color: str = "#39605f") -> QIcon:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        f'<path d="{_PATHS[name]}" fill="none" stroke="{color}" '
        'stroke-linecap="round" stroke-linejoin="round" stroke-width="1.8"/></svg>'
    )
    canvas = QPixmap(64, 64)
    canvas.fill(Qt.GlobalColor.transparent)
    painter = QPainter(canvas)
    QSvgRenderer(svg.encode()).render(painter)
    painter.end()
    return QIcon(canvas)
