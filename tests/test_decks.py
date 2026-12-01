"""The decks that ship with Scrybe, and the Decks tab helpers - offline."""
import os, sys, tempfile
os.environ["LOCALAPPDATA"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import scrybe as s

rows = s.my_decks(True)
assert len(rows) == 36, len(rows)
assert all(r.source == s.COLLECTION for r in rows)
assert s.my_decks(False) == []
for r in rows:
    assert r.meta["builtin"]
    if r.fmt == "Commander":
        assert r.meta["total"] <= 101, (r.title, r.meta["total"])      # 100 + commander
        if r.meta["total"] != 101:
            print(f"note: {r.title} has {r.meta['total']} cards including the commander")
        assert r.meta["colors_raw"], r.title
cube = [r for r in rows if r.fmt == "Cube"]
assert len(cube) == 1 and cube[0].meta["total"] == 720, [(r.title, r.meta["total"]) for r in cube]
assert s.colors_match("UG", "UG", "exact") and not s.colors_match("UGB", "UG", "exact")
assert s.colors_match("UGB", "UG", "includes") and s.colors_match("U", "UG", "atmost")

dl = s.DeckList("Test", "Commander\n1 Krenko, Mob Boss\n\nDeck\n4 Mountain\n1 Lightning Bolt\n")
path = s.save_my_deck(dl, "R")
assert os.path.basename(path).startswith("1R - Test"), path
mine = s.my_decks(False)
assert len(mine) == 1 and mine[0].meta["commander"] == "Krenko, Mob Boss" and mine[0].source == "My Decks"
a = s.analyse_deck(dl.text, None)
assert a["total"] == 6 and a["commander"] == ["Krenko, Mob Boss"], a["total"]
print(f"deck tests passed ({len(rows)} shipped decks)")
