"""Generate src/sparknh_reader/icons/icon.ico from icon.svg, for the Windows Start menu shortcut.

    uv run --extra desktop python scripts/gen_icon.py

An .ico holding one PNG per size, so Windows picks a sharp one wherever it shows the icon.
"""

import struct
import sys
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

ICONS = Path(__file__).resolve().parent.parent / "src" / "sparknh_reader" / "icons"
SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def png(renderer: QSvgRenderer, size: int) -> bytes:
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter)
    painter.end()
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return bytes(data)


def main() -> None:
    QGuiApplication(sys.argv)
    renderer = QSvgRenderer(str(ICONS / "icon.svg"))
    images = [png(renderer, size) for size in SIZES]
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries, blobs = b"", b""
    for size, blob in zip(SIZES, images, strict=True):
        side = 0 if size >= 256 else size  # 0 means 256
        entries += struct.pack("<BBBBHHII", side, side, 0, 0, 1, 32, len(blob), offset + len(blobs))
        blobs += blob
    (ICONS / "icon.ico").write_bytes(header + entries + blobs)
    print(f"wrote {ICONS / 'icon.ico'}: {', '.join(map(str, SIZES))} px")


if __name__ == "__main__":
    main()
