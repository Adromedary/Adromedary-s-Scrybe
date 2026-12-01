"""Filter modes: Normal, Normal Fullart and off - offline, with made-up printings."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import scrybe as s


def card(cid, set_, released, **kw):
    c = {"id": cid, "name": "Shock", "set": set_, "set_name": set_.upper(), "collector_number": "1",
         "released_at": released, "lang": "en", "layout": "normal", "frame": "2015", "border_color": "black",
         "full_art": False, "image_status": "highres_scan", "set_type": "expansion", "games": ["paper"],
         "image_uris": {"normal": f"https://img/{cid}.jpg"}, "type_line": "Instant", "oracle_id": "o1",
         "cmc": 1, "color_identity": ["R"], "artist": "x"}
    c.update(kw)
    return s.make_print(c)


regular_old = card("a", "m19", "2018-07-13")
regular_new = card("b", "dft", "2025-02-14")
borderless = card("c", "fdn", "2024-11-15", border_color="borderless")
marvel = card("d", "spm", "2026-09-26", promo_types=["universesbeyond"])
marvel_bl = card("e", "spm", "2026-09-26", promo_types=["universesbeyond"], border_color="borderless")
showcase = card("f", "dsk", "2024-09-27", frame_effects=["showcase"])
prints = [regular_old, regular_new, borderless, marvel, marvel_bl, showcase]

best = lambda mode: s.choose_best(prints, mode, "newest").id
assert best("normal") == "b", best("normal")          # newest in-universe, regular frame
assert best("fullart") == "c", best("fullart")        # in-universe borderless beats UB borderless
assert best("off") in ("d", "e"), best("off")          # no filter: simply the newest
# without any in-universe full art, Fullart falls back to the best regular in-universe printing
assert s.choose_best([regular_old, regular_new, marvel_bl], "fullart", "newest").id == "b"
# variety never repeats an art while others are left
picks, _ = s.choose_variety([regular_old, regular_new, borderless], 3, "normal", "newest", __import__("random").Random(1))
assert len({p.id for p in picks}) >= 2
# in-universe printed names (Through the Omenpaths) find that printing
om = card("g", "om1", "2025-09-23", name="Wraith, Vicious Vigilante", printed_name="Margot, On the Case")
ub = card("h", "spm", "2025-09-26", name="Wraith, Vicious Vigilante", promo_types=["universesbeyond"])
idx = s.CardIndex([om, ub])
assert [p.id for p in idx.by_name[s.norm("Margot, On the Case")]] == ["g"]
assert len(idx.by_name[s.norm("Wraith, Vicious Vigilante")]) == 2
print("filter tests passed")
