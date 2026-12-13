"""Generate a crisp multi-size Windows .ico icon for MailPulse Desktop."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path


def _png_bytes(size: int) -> bytes:
    """Create a clean RGBA PNG icon (deep indigo badge with mail/pulse glyph)."""
    width = height = size
    rows: list[bytes] = []
    cx, cy = size / 2.0, size / 2.0
    radius = size * 0.45

    for y in range(height):
        row = bytearray([0])  # filter type 0
        for x in range(width):
            dx = abs(x + 0.5 - cx)
            dy = abs(y + 0.5 - cy)
            # Rounded square mask
            corner_r = size * 0.22
            inner_x = max(dx - (radius - corner_r), 0.0)
            inner_y = max(dy - (radius - corner_r), 0.0)
            dist = (inner_x * inner_x + inner_y * inner_y) ** 0.5
            if dist > corner_r + 0.7:
                row.extend((0, 0, 0, 0))
                continue

            alpha = 255 if dist <= corner_r - 0.5 else int(255 * max(0.0, min(1.0, corner_r + 0.7 - dist)))
            # Gradient background (#2563eb -> #1e3a8a)
            t = (x + y) / (2.0 * size)
            r = int(37 * (1 - t) + 30 * t)
            g = int(99 * (1 - t) + 58 * t)
            b = int(235 * (1 - t) + 138 * t)

            # White envelope / pulse motif inside
            nx = (x + 0.5) / size
            ny = (y + 0.5) / size
            in_env_box = 0.22 <= nx <= 0.78 and 0.30 <= ny <= 0.70
            border = (
                in_env_box
                and (nx < 0.28 or nx > 0.72 or ny < 0.36 or ny > 0.64)
            )
            # Envelope V flap
            flap_y = 0.33 + abs(nx - 0.50) * 0.75
            in_flap = in_env_box and abs(ny - flap_y) < 0.045 and ny <= 0.55

            if border or in_flap:
                r, g, b = 255, 255, 255
            elif 0.68 <= nx <= 0.84 and 0.16 <= ny <= 0.32:
                # Notification dot (#10b981)
                if ((nx - 0.76) ** 2 + (ny - 0.24) ** 2) ** 0.5 <= 0.075:
                    r, g, b = 16, 185, 129

            row.extend((r, g, b, alpha))
        rows.append(bytes(row))

    raw = b"".join(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(raw, 9)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def write_ico(target: Path, sizes: tuple[int, ...] = (16, 32, 48, 64, 128, 256)) -> Path:
    """Write a multi-resolution PNG-backed Windows .ico file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    images = [(s, _png_bytes(s)) for s in sizes]
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries = []
    blobs = []
    for s, png in images:
        dim = 0 if s >= 256 else s
        entries.append(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png), offset))
        blobs.append(png)
        offset += len(png)
    target.write_bytes(header + b"".join(entries) + b"".join(blobs))
    return target


if __name__ == "__main__":
    out = Path(__file__).resolve().parent / "assets" / "app_icon.ico"
    write_ico(out)
    print(f"Generated {out}")
