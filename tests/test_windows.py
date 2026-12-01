"""Windows-only checks of the printing path (GDI+ drawing, printer driver, print job).
Runs in the GitHub build; on your PC:  python tests/test_windows.py"""
import os, sys, struct, tempfile, time, zlib
if not sys.platform.startswith("win"):
    print("windows tests skipped (not Windows)")
    sys.exit(0)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import scrybe as s

w = s.WinPrint.get()
assert w, "GDI+ could not be started"
tmp = tempfile.mkdtemp(prefix="scrybe_wintest_")


def make_card_png(path, W=126, H=176):
    rows = []
    r = 6
    for y in range(H):
        row = bytearray(b"\x00")
        for x in range(W):
            cx = min(x, W - 1 - x); cy = min(y, H - 1 - y)
            outside = cx < r and cy < r and (r - cx) ** 2 + (r - cy) ** 2 > r * r
            row += bytes((20, 60 + y % 120, 160, 0 if outside else 255))
        rows.append(bytes(row))
    data = zlib.compress(b"".join(rows))
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 6, 0, 0, 0))
                + chunk(b"IDAT", data) + chunk(b"IEND", b""))


class Card:
    def __init__(self, path, name):
        self.path, self.name = path, name


png = os.path.join(tmp, "card.png")
make_card_png(png)
cfg = dict(s.PRINT_DEFAULTS, label=True)
lay = s.Layout(cfg, 210, 297)
ops = s.sheet_ops(lay, [Card(png, "PNG card")] * 9, "Scrybe Windows test - sheet 1/1")

# 1. render a sheet to PNG and JPG through GDI+
for fmt in ("png", "jpg"):
    out = os.path.join(tmp, f"sheet.{fmt}")
    w.save_page_image(ops, 210, 297, 100, out, fmt)
    assert os.path.getsize(out) > 2000, fmt
    print(f"sheet image ({fmt}):", s.image_size(out), os.path.getsize(out), "bytes")

# 2. a JPEG made by Windows works as a card, in GDI+, the PDF writer and thumbnails (incl. sideways)
jpg = os.path.join(tmp, "sheet.jpg")
land = os.path.join(tmp, "landscape.jpg")
w.save_page_image(ops, 297, 210, 60, land, "jpg")
mixed = [Card(jpg, "JPG card"), Card(png, "PNG card"), Card(land, "Sideways card")] * 3
ops2 = s.sheet_ops(lay, mixed, "mixed")
w.save_page_image(ops2, 210, 297, 100, os.path.join(tmp, "mixed.png"), "png")
pdf = s.PdfWriter(os.path.join(tmp, "mixed.pdf"), "mixed")
pdf.add_page(210, 297, ops2)
pdf.close()
for src, rot in ((jpg, False), (land, True), (png, False)):
    t = w.thumbnail(src, 80, 112, os.path.join(tmp, f"thumb_{os.path.basename(src)}.png"), rotate=rot)
    print("thumbnail:", os.path.basename(src), s.image_size(t))
cal, hl, vl = s.calibration_ops(210, 297)
w.save_page_image(cal, 210, 297, 100, os.path.join(tmp, "calibration.png"), "png")

# 3. printers, driver settings and a real print job (to Microsoft Print to PDF)
printers = w.printers()
print("printers:", printers, "| default:", w.default_printer())
target = next((p for p in printers if "print to pdf" in p.lower()), None)
if target:
    dm = w.devmode(target, None, "portrait", 0, 0)
    assert dm and len(dm) >= 220
    papers, media = w.papers(target), w.media_types(target)
    print("papers:", len(papers), papers[:4], "| media:", media[:4])
    a4 = next((i for i, n in papers if n.strip().upper().startswith("A4")), 0)
    dm = w.devmode(target, dm, "portrait", a4, 0)
    print("page info (mm):", [round(v, 1) for v in w.page_info(target, dm)])
    out = os.path.join(tmp, "printed.pdf")
    w.print_pages(target, dm, [ops, ops2, cal], "Scrybe Windows test", output=out)
    for _ in range(60):
        if os.path.exists(out) and os.path.getsize(out) > 1000:
            break
        time.sleep(0.5)
    assert os.path.exists(out) and os.path.getsize(out) > 1000, "print job produced no file"
    print("print job ->", out, os.path.getsize(out), "bytes")
else:
    print("no 'Microsoft Print to PDF' printer here - print job test skipped")
print("windows tests passed; files in", tmp)
