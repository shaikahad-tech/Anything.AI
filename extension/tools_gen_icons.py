"""Generate the three extension icon PNGs (indigo rounded square) with zlib+struct only.

No third-party imaging library, no network. Run from anywhere:

    python extension/tools_gen_icons.py

Writes icon16.png, icon48.png and icon128.png next to this script.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

INDIGO = (79, 70, 229)  # #4f46e5
GLYPH = (255, 255, 255)
OUT = Path(__file__).resolve().parent / "icons"


def _rounded_alpha(x: int, y: int, size: int, radius: float) -> int:
    """Anti-aliased alpha for a rounded square of side `size`."""
    # Sample a 3x3 grid per pixel for cheap anti-aliasing.
    hits = 0
    for sy in range(3):
        for sx in range(3):
            px = x + (sx + 0.5) / 3.0
            py = y + (sy + 0.5) / 3.0
            dx = min(px, size - px)
            dy = min(py, size - py)
            if dx < 0 or dy < 0:
                continue
            if dx >= radius or dy >= radius:
                hits += 1
                continue
            cx = radius if px < size / 2 else size - radius
            cy = radius if py < size / 2 else size - radius
            if (px - cx) ** 2 + (py - cy) ** 2 <= radius**2:
                hits += 1
    return int(round(255 * hits / 9))


def _pixels(size: int) -> list[list[tuple[int, int, int, int]]]:
    radius = max(2.0, size * 0.22)
    rows: list[list[tuple[int, int, int, int]]] = []
    # A simple centred "rabbit hole" ring so the icon reads at 16px.
    cx = cy = size / 2.0
    inner = size * 0.18
    outer = size * 0.34
    for y in range(size):
        row: list[tuple[int, int, int, int]] = []
        for x in range(size):
            alpha = _rounded_alpha(x, y, size, radius)
            r, g, b = INDIGO
            d = ((x + 0.5 - cx) ** 2 + (y + 0.5 - cy) ** 2) ** 0.5
            if inner <= d <= outer:
                r, g, b = GLYPH
            row.append((r, g, b, alpha))
        rows.append(row)
    return rows


def _chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def write_png(path: Path, size: int) -> None:
    rows = _pixels(size)
    raw = bytearray()
    for row in rows:
        raw.append(0)  # filter type 0 (None)
        for r, g, b, a in row:
            raw.extend((r, g, b, a))
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)  # 8-bit RGBA
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + _chunk(b"IEND", b"")
    )
    path.write_bytes(png)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for size in (16, 48, 128):
        target = OUT / f"icon{size}.png"
        write_png(target, size)
        print(f"wrote {target} ({target.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
