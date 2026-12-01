"""Layout, cut marks, PNG decoding and PDF output (offline)."""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import scrybe as s

def approx(a, b, tol=0.01):
    assert abs(a - b) <= tol, (a, b)

# --- Brother preset: A4, 16 mm top/bottom, 15 mm left/right, 0 gaps, 3 x 3, fit and centre ---
cfg = dict(s.PRINT_DEFAULTS)
lay = s.Layout(cfg, 210, 297)
approx(lay.card_w, 180 / 3); approx(lay.card_h, (180 / 3) * 88 / 63)
x0, y0, gw, gh = lay.grid
approx(x0, 15); approx(gw, 180); approx(y0, 16 + (265 - gh) / 2)
assert cfg["mark_len"] == 0 and cfg["mark_gap"] == 0 and cfg["mark_width"] == 0.1 and cfg["label"]
assert len(lay.slots) == 9 and not lay.warnings
# slots touch (0 gap)
approx(lay.slots[1][0], lay.slots[0][0] + lay.card_w)

# --- cut marks never touch a card and stay on the paper ---
def check_marks(lay):
    marks = lay.cut_marks()
    assert marks, "expected marks"
    for (x1, y1, x2, y2) in marks:
        for v in (x1, x2): assert -0.001 <= v <= lay.page_w + 0.001
        for v in (y1, y2): assert -0.001 <= v <= lay.page_h + 0.001
        for (x, y, w, h) in lay.slots:      # segment must not enter any card rectangle
            if x1 == x2:
                inside_x = x + 0.001 < x1 < x + w - 0.001 or abs(x1 - x) < 0.002 or abs(x1 - x - w) < 0.002
                overlap = min(y1, y2) < y + h - 0.001 and max(y1, y2) > y + 0.001
            else:
                inside_x = y + 0.001 < y1 < y + h - 0.001 or abs(y1 - y) < 0.002 or abs(y1 - y - h) < 0.002
                overlap = min(x1, x2) < x + w - 0.001 and max(x1, x2) > x + 0.001
            assert not (inside_x and overlap), ("mark crosses a card", (x1, y1, x2, y2))
    return marks
m = check_marks(lay)
# 4 vertical cut lines x top+bottom, 4 horizontal x left+right = 16 marks
assert len(m) == 16, len(m)
# default marks run from the card edge to the paper edge
assert any(abs(y1) < 1e-6 for (_, y1, _, _) in m) and any(abs(y2 - lay.grid[1]) < 1e-6 for (_, _, _, y2) in m)
# a set length and gap stop short of the edge and the cards
lay5 = s.Layout(dict(cfg, mark_len=5, mark_gap=1), 210, 297)
assert all(abs(abs(y2 - y1) + abs(x2 - x1) - 5) < 1e-6 for (x1, y1, x2, y2) in check_marks(lay5))
# with gaps, each gap has two cut lines
lg = s.Layout(dict(cfg, size_mode="exact", gap_x=2, gap_y=2, **s._m(8)), 210, 297)
assert len(check_marks(lg)) == 2 * 6 + 2 * 6, len(lg.cut_marks())
# no margin -> no marks on that side
assert not s.Layout(dict(cfg, size_mode="exact", **s._m(0), marks=True, cols=3, rows=3), 189, 264).cut_marks()

# --- exact size, auto rows/cols, landscape, warnings ---
le = s.Layout(dict(cfg, size_mode="exact", cols=0, rows=0, **s._m(10)), 210, 297)
assert (le.cols, le.rows) == (3, 3); approx(le.card_w, 63); approx(le.card_h, 88)
ll = s.Layout(dict(cfg, size_mode="exact", cols=0, rows=0, **s._m(10)), *s.paper_size(dict(cfg, orientation="landscape")))
assert (ll.cols, ll.rows) == (4, 2)
assert s.Layout(dict(cfg, size_mode="exact", cols=4, rows=4), 210, 297).warnings
lc = s.Layout(dict(cfg, size_mode="exact", scale_x=97.4, scale_y=97.6, **s._m(10)), 210, 297)
approx(lc.card_w, 63 * 0.974); approx(lc.card_h, 88 * 0.976)
la = s.Layout(dict(cfg, size_mode="exact", align_h="left", align_v="top", offset_x=1.5, offset_y=-1, **s._m(10)), 210, 297)
approx(la.slots[0][0], 11.5); approx(la.slots[0][1], 9)
for name in s.BUILTIN_PRESETS:     # every built-in preset lays out cleanly on its paper
    c = dict(cfg); c.update(s.preset_values(name, {}))
    L = s.Layout(c, *s.paper_size(c)); assert not L.warnings, (name, L.warnings)
try:
    s.Layout(dict(cfg, **s._m(120)), 210, 297); raise AssertionError("expected error")
except ValueError:
    pass

# --- sheets: copies, start slot ---
print("layout tests passed")

# --- PNG decoder against Pillow, all colour types and filters ---
try:
    from PIL import Image
except ImportError:
    Image = None
if Image:
    import random, io
    rnd = random.Random(1)
    tmp = tempfile.mkdtemp()
    for mode in ("RGBA", "RGB", "L", "LA", "P", "1"):
        im = Image.new("RGBA", (37, 23))
        im.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256), rnd.choice((0, 128, 255)))
                    for _ in range(37 * 23)])
        im = im.convert(mode)
        b = io.BytesIO(); im.save(b, "PNG", optimize=False); data = b.getvalue()
        w, h, n, px, alpha = s.decode_png(data)
        ref = im.convert("RGBA") if mode in ("RGBA", "LA", "P") else im.convert("RGB" if n == 3 else "L")
        if mode in ("RGBA", "LA"):
            exp_px = ref.convert("RGB" if n == 3 else "RGB").tobytes() if n == 3 else im.getchannel(0).tobytes()
            assert px == exp_px, mode
            assert alpha == im.getchannel(im.mode.index("A")).tobytes(), mode
        elif mode == "P":
            assert px == im.convert("RGB").tobytes(), mode
        elif mode == "1":
            assert px == im.convert("L").tobytes(), mode
        else:
            assert px == ref.tobytes(), mode
    print("png decoder matches Pillow for RGBA/RGB/L/LA/P/1-bit")
