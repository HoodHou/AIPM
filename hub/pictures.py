"""Whether a picture's bytes are whole, checked with the standard library alone.

A picture that reached the platform through a model's hand-copied base64 can lose or swap a few characters and still
start with the right signature. `damage` walks the file the way a decoder would and says what is wrong with it:
a PNG is checked in full (every chunk's checksum, and the pixel data inflated to its declared size); JPEG, GIF and
WebP carry no checksums, so for them it is the structure that is checked — every block where it should be, and the
file reaching its proper end. What is past that end is ignored, as viewers ignore it.
"""

import struct
import zlib

# The most pixel data a PNG is inflated to here. A larger one keeps its checksum check and skips this step.
MAX_INFLATED = 128 * 1024 * 1024
_PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))
TRUNCATED = "文件不完整，像是被截断了"


def damage(payload: bytes, kind: str | None) -> str | None:
    """What is wrong with these bytes as a picture of this media type, or None when they are whole."""
    check = {"image/png": _png, "image/jpeg": _jpeg, "image/gif": _gif, "image/webp": _webp}.get(kind or "")
    if check is None:
        return None
    try:
        return check(payload)
    except (IndexError, struct.error):
        return TRUNCATED


def _png_size(width: int, height: int, bits: int, interlaced: bool) -> int:
    """The bytes the pixel data inflates to: every row with its filter byte, pass by pass when interlaced."""
    passes = _ADAM7 if interlaced else ((0, 0, 1, 1),)
    total = 0
    for x0, y0, dx, dy in passes:
        columns, rows = (width - x0 + dx - 1) // dx, (height - y0 + dy - 1) // dy
        if columns > 0 and rows > 0:
            total += rows * (1 + (columns * bits + 7) // 8)
    return total


def _png(payload: bytes) -> str | None:
    at, header, data, ended = 8, None, [], False
    while at < len(payload) and not ended:
        if at + 12 > len(payload):
            return TRUNCATED
        (length,), kind = struct.unpack(">I", payload[at:at + 4]), payload[at + 4:at + 8]
        end = at + 12 + length
        if end > len(payload):
            return TRUNCATED
        body = payload[at + 8:end - 4]
        if zlib.crc32(kind + body) != struct.unpack(">I", payload[end - 4:end])[0]:
            return f"{kind.decode('ascii', 'replace')} 数据块的校验和对不上，内容有错漏"
        if header is None:
            if kind != b"IHDR" or length != 13:
                return "开头不是图像头（IHDR）"
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            data.append(body)
        elif kind == b"IEND":
            ended = True
        at = end
    if header is None or not ended:
        return TRUNCATED
    width, height, depth, color, _, _, interlace = header
    if not width or not height or color not in _PNG_CHANNELS or depth not in (1, 2, 4, 8, 16) or interlace > 1:
        return "图像头里的尺寸或格式不对"
    if not data:
        return "没有像素数据（IDAT）"
    expected = _png_size(width, height, depth * _PNG_CHANNELS[color], bool(interlace))
    if expected > MAX_INFLATED:
        return None
    inflater = zlib.decompressobj()
    try:
        pixels = inflater.decompress(b"".join(data), expected + 1)
    except zlib.error:
        return "像素数据解不开，内容有错漏"
    if len(pixels) != expected or not inflater.eof:
        return "像素数据和图像头里的尺寸对不上，内容有错漏"
    return None


def _jpeg(payload: bytes) -> str | None:
    at, framed, scanned = 2, False, False
    while True:
        if payload[at] != 0xFF:
            return "段落标记的位置不对，内容有错漏"
        while payload[at] == 0xFF:  # fill bytes before a marker
            at += 1
        marker = payload[at]
        at += 1
        if marker == 0xD9:  # EOI
            return None if framed and scanned else "没有图像数据"
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:
            continue
        (length,) = struct.unpack(">H", payload[at:at + 2])
        if length < 2 or at + length > len(payload):
            return TRUNCATED
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            framed = True
        at += length
        if marker == 0xDA:  # SOS: entropy-coded data runs to the next marker that is not a restart or a stuffed FF
            scanned = True
            while True:
                at = payload.find(b"\xff", at)
                if at < 0 or at + 1 >= len(payload):
                    return TRUNCATED
                if payload[at + 1] == 0x00 or 0xD0 <= payload[at + 1] <= 0xD7:
                    at += 2
                else:
                    break


def _sub_blocks(payload: bytes, at: int) -> int:
    while payload[at]:
        at += 1 + payload[at]
    return at + 1


def _color_table(flags: int) -> int:
    return 3 * (2 << (flags & 7)) if flags & 0x80 else 0


def _gif(payload: bytes) -> str | None:
    at = 13 + _color_table(payload[10])
    images = 0
    while True:
        block = payload[at]
        if block == 0x3B:  # trailer
            return None if images else "没有图像数据"
        if block == 0x21:  # extension: label, then sub-blocks
            at = _sub_blocks(payload, at + 2)
        elif block == 0x2C:  # image: descriptor, colour table, code size, sub-blocks
            at = _sub_blocks(payload, at + 10 + _color_table(payload[at + 9]) + 1)
            images += 1
        else:
            return "数据块的位置不对，内容有错漏"


def _webp(payload: bytes) -> str | None:
    (size,) = struct.unpack("<I", payload[4:8])
    end = 8 + size
    if size < 12 or end > len(payload):
        return TRUNCATED
    at, first = 12, True
    while at < end:
        kind, (length,) = payload[at:at + 4], struct.unpack("<I", payload[at + 4:at + 8])
        if first and kind not in (b"VP8 ", b"VP8L", b"VP8X"):
            return "开头不是图像数据块"
        first = False
        at += 8 + length + (length & 1)
        if at - (length & 1) > end:
            return TRUNCATED
    return None if not first else "没有图像数据"
