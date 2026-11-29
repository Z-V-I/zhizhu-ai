#!/usr/bin/env python3
"""把一张 .ico 转成整套 PWA 图标 —— 纯标准库，不依赖 Pillow。

为什么手写 PNG 编解码：
  服务器和本机都没装 Pillow，而"换图标"这件事不该为了 6 个尺寸去装依赖。
  .ico 里内嵌的那一帧本来就是 PNG（现代图标几乎都是），所以：
    解 ICO 目录 → 取出 PNG → zlib 解压 → 反滤波 → 缩放 → 重新滤波压缩
  全程只用 struct / zlib，跑在任何 Python 3 上。

用法：
    python scripts/make-icons-from-ico.py D:/Downloads/favicon.ico
产物（覆盖 deploy/web/icons/ 下同名文件）：
    favicon.ico  favicon-16.png  favicon-32.png
    apple-touch-icon-180.png  icon-192.png  icon-512.png  icon-maskable-512.png
"""

from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "deploy" / "web" / "icons"


# ----------------------------------------------------------------- PNG 解码
def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def decode_png(data: bytes) -> tuple[int, int, list[bytearray]]:
    """返回 (w, h, 每行 RGBA 的 bytearray 列表)。只支持 8bit RGB/RGBA。"""
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "不是 PNG"
    pos = 8
    w = h = depth = ctype = 0
    idat = bytearray()
    while pos < len(data):
        (ln,) = struct.unpack(">I", data[pos : pos + 4])
        typ = data[pos + 4 : pos + 8]
        chunk = data[pos + 8 : pos + 8 + ln]
        pos += 12 + ln
        if typ == b"IHDR":
            w, h, depth, ctype = struct.unpack(">IIBB", chunk[:10])
        elif typ == b"IDAT":
            idat += chunk
        elif typ == b"IEND":
            break
    assert depth == 8 and ctype in (2, 6), f"只支持 8bit RGB/RGBA，收到 depth={depth} ctype={ctype}"
    bpp = 4 if ctype == 6 else 3
    raw = zlib.decompress(bytes(idat))
    stride = w * bpp
    rows: list[bytearray] = []
    prev = bytearray(stride)
    p = 0
    for _ in range(h):
        f = raw[p]
        p += 1
        line = bytearray(raw[p : p + stride])
        p += stride
        if f == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif f == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif f == 3:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif f == 4:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                c = prev[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + _paeth(a, prev[i], c)) & 0xFF
        elif f != 0:
            raise ValueError(f"未知滤波类型 {f}")
        if bpp == 3:  # 补 alpha
            out = bytearray(w * 4)
            for x in range(w):
                out[x * 4 : x * 4 + 3] = line[x * 3 : x * 3 + 3]
                out[x * 4 + 3] = 255
            rows.append(out)
        else:
            rows.append(line)
        prev = line
    return w, h, rows


# ----------------------------------------------------------------- PNG 编码
def encode_png(w: int, h: int, rows: list[bytearray]) -> bytes:
    raw = bytearray()
    for r in rows:
        raw.append(0)  # filter: none
        raw += r

    def chunk(typ: bytes, body: bytes) -> bytes:
        return (
            struct.pack(">I", len(body))
            + typ
            + body
            + struct.pack(">I", zlib.crc32(typ + body) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )


# ----------------------------------------------------------------- 缩放
def resize(w: int, h: int, rows: list[bytearray], nw: int, nh: int) -> list[bytearray]:
    """区域平均缩小 / 双线性放大。图标缩放不需要更复杂的算法。"""
    out: list[bytearray] = []
    if nw <= w and nh <= h:
        for y in range(nh):
            y0, y1 = y * h // nh, max(y * h // nh + 1, (y + 1) * h // nh)
            line = bytearray(nw * 4)
            for x in range(nw):
                x0, x1 = x * w // nw, max(x * w // nw + 1, (x + 1) * w // nw)
                r = g = b = a = n = 0
                for yy in range(y0, y1):
                    src = rows[yy]
                    for xx in range(x0, x1):
                        i = xx * 4
                        r += src[i]
                        g += src[i + 1]
                        b += src[i + 2]
                        a += src[i + 3]
                        n += 1
                o = x * 4
                line[o] = r // n
                line[o + 1] = g // n
                line[o + 2] = b // n
                line[o + 3] = a // n
            out.append(line)
        return out

    for y in range(nh):
        sy = (y + 0.5) * h / nh - 0.5
        y0 = max(0, min(h - 1, int(sy)))
        y1 = min(h - 1, y0 + 1)
        fy = sy - y0
        line = bytearray(nw * 4)
        for x in range(nw):
            sx = (x + 0.5) * w / nw - 0.5
            x0 = max(0, min(w - 1, int(sx)))
            x1 = min(w - 1, x0 + 1)
            fx = sx - x0
            i00, i01 = x0 * 4, x1 * 4
            r0, r1 = rows[y0], rows[y1]
            for c in range(4):
                top = r0[i00 + c] * (1 - fx) + r0[i01 + c] * fx
                bot = r1[i00 + c] * (1 - fx) + r1[i01 + c] * fx
                v = top * (1 - fy) + bot * fy
                line[x * 4 + c] = 0 if v < 0 else (255 if v > 255 else int(v + 0.5))
        out.append(line)
    return out


# ----------------------------------------------------------------- ICO 取帧
def ico_frames(data: bytes) -> list[tuple[int, bytes]]:
    _res, _typ, count = struct.unpack("<HHH", data[:6])
    frames = []
    for i in range(count):
        off = 6 + i * 16
        w, h, _c, _r, _p, _bpp, size, data_off = struct.unpack("<BBBBHHII", data[off : off + 16])
        frames.append((max(w, h) or 256, data[data_off : data_off + size]))
    return frames


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("用法: python scripts/make-icons-from-ico.py <favicon.ico>")
    src = Path(sys.argv[1])
    raw = src.read_bytes()
    if raw[:4] != b"\x00\x00\x01\x00":
        raise SystemExit("这不是 .ico 文件")

    frames = ico_frames(raw)
    png = max(frames, key=lambda f: f[0])[1]
    if png[:8] != b"\x89PNG\r\n\x1a\n":
        raise SystemExit("这个 ico 里没有内嵌 PNG 帧，本脚本不处理老式 BMP 帧")
    w, h, rows = decode_png(png)
    print(f"源图 {w}x{h}")

    OUT.mkdir(parents=True, exist_ok=True)
    # ico 原样复制（浏览器标签页读的就是它）
    (OUT / "favicon.ico").write_bytes(raw)
    (ROOT / "deploy" / "web" / "favicon.ico").write_bytes(raw)

    targets = {
        "favicon-16.png": (16, 16),
        "favicon-32.png": (32, 32),
        "apple-touch-icon-180.png": (180, 180),
        "icon-192.png": (192, 192),
        "icon-512.png": (512, 512),
        "icon-maskable-512.png": (512, 512),
    }
    for name, (tw, th) in targets.items():
        (OUT / name).write_bytes(encode_png(tw, th, resize(w, h, rows, tw, th)))
        print(f"  {name}  {tw}x{th}")

    # 关于页 / 侧栏用的 logo
    (OUT / "logo-256.png").write_bytes(encode_png(w, h, rows))
    print(f"  logo-256.png  {w}x{h}")


if __name__ == "__main__":
    main()
