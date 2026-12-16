"""Whether a damaged picture is told from a whole one, format by format."""

import struct
import unittest
import zlib

from hub import pictures
from tests.support import whole_png

GIF = (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00" b"!\xf9\x04\x01\x00\x00\x00\x00"
       b",\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")


def jpeg(scan: bytes = b"\x12\x34\xff\x00\x56\xff\xd0\x78") -> bytes:
    """The skeleton of a JPEG: every segment a decoder walks through, with a made-up scan."""
    segment = lambda marker, body: b"\xff" + bytes([marker]) + struct.pack(">H", len(body) + 2) + body
    return (b"\xff\xd8" + segment(0xE0, b"JFIF\0\1\1\0\0\1\0\1\0\0") + segment(0xDB, b"\0" + bytes(64))
            + segment(0xC0, b"\x08\0\1\0\1\1\1\x11\0") + segment(0xC4, b"\0" + bytes(16))
            + segment(0xDA, b"\1\1\0\0\x3f\0") + scan + b"\xff\xd9")


def webp(body: bytes = b"\x2f\0\0\0\0\x07") -> bytes:
    chunk = b"VP8L" + struct.pack("<I", len(body)) + body + b"\0" * (len(body) & 1)
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


class DamageTests(unittest.TestCase):
    def test_whole_pictures_pass(self):
        for kind, payload in (("image/png", whole_png(bytes(range(200)))), ("image/jpeg", jpeg()),
                              ("image/gif", GIF), ("image/webp", webp())):
            self.assertIsNone(pictures.damage(payload, kind), kind)
            self.assertIsNone(pictures.damage(payload + b"left over", kind), kind)  # 结尾之后多出来的，看图软件也不管
        self.assertIsNone(pictures.damage(b"anything", "image/svg+xml"))  # 不认识的类型不归这里管

    def test_a_png_with_any_byte_wrong_is_caught(self):
        png = whole_png(bytes(range(256)) * 4)
        at = png.index(b"IDAT") + 20
        # 真实故障还原：base64 抄写漏字、错字，签名还在，IDAT 的校验和对不上。
        self.assertIn("IDAT", pictures.damage(png[:at] + bytes([png[at] ^ 1]) + png[at + 1:], "image/png"))
        self.assertIsNotNone(pictures.damage(png[:at] + png[at + 1:], "image/png"))
        self.assertEqual(pictures.damage(png[:-20], "image/png"), pictures.TRUNCATED)
        self.assertEqual(pictures.damage(png[:8], "image/png"), pictures.TRUNCATED)
        # 每块的校验和都对，但像素数据和头里写的尺寸对不上。
        chunk = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        header = chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0))
        short = png[:8] + header + chunk(b"IDAT", zlib.compress(b"\0" * 10)) + chunk(b"IEND", b"")
        self.assertIn("尺寸对不上", pictures.damage(short, "image/png"))
        whole = png[:8] + header + chunk(b"IDAT", zlib.compress(b"\0" * (4 * 13))) + chunk(b"IEND", b"")
        self.assertIsNone(pictures.damage(whole, "image/png"))
        interlaced = chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 1))
        rows = pictures._png_size(4, 4, 24, True)
        self.assertEqual(rows, 4 + 4 + 7 + 14 + 26)  # 4x4 的图在七遍扫描里有五遍有像素
        self.assertIsNone(pictures.damage(
            png[:8] + interlaced + chunk(b"IDAT", zlib.compress(b"\0" * rows)) + chunk(b"IEND", b""), "image/png"))
        self.assertIn("IHDR", pictures.damage(png[:8] + chunk(b"CgBI", b"\0" * 4) + png[8:], "image/png"))

    def test_a_declared_size_too_large_to_inflate_is_left_at_the_checksums(self):
        chunk = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        huge = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 60000, 60000, 8, 6, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(b"\0" * 64)) + chunk(b"IEND", b""))
        self.assertIsNone(pictures.damage(huge, "image/png"))

    def test_the_others_are_caught_when_their_structure_breaks(self):
        whole = jpeg()
        self.assertEqual(pictures.damage(whole[:-2], "image/jpeg"), pictures.TRUNCATED)  # 没有结尾
        self.assertEqual(pictures.damage(whole[:40], "image/jpeg"), pictures.TRUNCATED)
        self.assertIn("段落标记", pictures.damage(whole[:30] + whole[31:], "image/jpeg"))  # 段落里少了一个字节
        self.assertIsNotNone(pictures.damage(b"\xff\xd8\xff\xd9", "image/jpeg"))  # 有头有尾，没有图
        self.assertEqual(pictures.damage(GIF[:-1], "image/gif"), pictures.TRUNCATED)
        self.assertIsNotNone(pictures.damage(GIF[:20] + GIF[21:], "image/gif"))
        self.assertEqual(pictures.damage(webp()[:-1], "image/webp"), pictures.TRUNCATED)
        self.assertEqual(pictures.damage(webp()[:10], "image/webp"), pictures.TRUNCATED)
        self.assertIsNotNone(pictures.damage(webp().replace(b"VP8L", b"XXXX"), "image/webp"))


if __name__ == "__main__":
    unittest.main()
