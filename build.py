# coding: utf-8
"""
Package the plugin for aaPanel: dist/mqtt_manager.zip
(Panel > App Store > Import plugin). Text files are written with LF endings,
so a Windows checkout cannot break install.sh.

    python build.py
"""
import os
import struct
import zipfile
import zlib

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(ROOT, 'mqtt_manager')
DIST = os.path.join(ROOT, 'dist')
TEXT_EXT = ('.py', '.sh', '.html', '.json', '.txt', '.md')


def make_icon(path, size=64):
    """Simple 64x64 icon: green rounded square with three white 'network' nodes."""
    bg, fg = (32, 165, 58), (255, 255, 255)
    nodes = [(20, 22), (44, 22), (32, 44)]
    rows = []
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            r = 12
            cx = min(max(x, r), size - 1 - r)
            cy = min(max(y, r), size - 1 - r)
            inside = (x - cx) ** 2 + (y - cy) ** 2 <= r * r
            px = (0, 0, 0, 0)
            if inside:
                px = bg + (255,)
                on_line = False
                for (ax, ay), (bx, by) in ((nodes[0], nodes[1]), (nodes[1], nodes[2]), (nodes[2], nodes[0])):
                    dx, dy = bx - ax, by - ay
                    t = max(0, min(1, ((x - ax) * dx + (y - ay) * dy) / float(dx * dx + dy * dy)))
                    if (x - ax - t * dx) ** 2 + (y - ay - t * dy) ** 2 <= 2.5:
                        on_line = True
                if on_line or any((x - nx) ** 2 + (y - ny) ** 2 <= 30 for nx, ny in nodes):
                    px = fg + (255,)
            row.extend(px)
        rows.append(bytes(row))

    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)

    png = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', size, size, 8, 6, 0, 0, 0)) + \
        chunk(b'IDAT', zlib.compress(b''.join(rows), 9)) + chunk(b'IEND', b'')
    with open(path, 'wb') as f:
        f.write(png)


def main():
    icon = os.path.join(SRC, 'icon.png')
    if not os.path.exists(icon):
        make_icon(icon)
    os.makedirs(DIST, exist_ok=True)
    out = os.path.join(DIST, 'mqtt_manager.zip')
    files = []
    for base, dirs, names in os.walk(SRC):
        dirs[:] = sorted(d for d in dirs if d != '__pycache__')
        for name in sorted(names):
            if not name.endswith('.pyc'):
                files.append(os.path.join(base, name))
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
        for path in files:
            name = os.path.basename(path)
            arc = 'mqtt_manager/' + os.path.relpath(path, SRC).replace(os.sep, '/')
            if name.endswith(TEXT_EXT):
                with open(path, 'rb') as f:
                    data = f.read().replace(b'\r\n', b'\n')
                info = zipfile.ZipInfo(arc)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (0o755 if name.endswith('.sh') else 0o644) << 16
                z.writestr(info, data)
            else:
                z.write(path, arc)
    print('Built %s' % out)


if __name__ == '__main__':
    main()
