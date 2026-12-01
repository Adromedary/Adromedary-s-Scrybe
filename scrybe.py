#!/usr/bin/env python3
"""
Adromedary's Scrybe - Magic: The Gathering card image downloader
Version 1.0.0 - By Adromedary

Paste or open decklists, and Scrybe finds the cleanest English printing of every
card on Scryfall and saves the images to a folder. Standard library only
(tkinter, urllib, json, gzip, csv, xml) - nothing to pip install.

Run:    python scrybe.py
Build:  run build.bat (Windows) - see README.md

What it does
------------
* Reads plain text, MTG Arena / Moxfield / Archidekt exports ("1 Sol Ring (C21) 263 *F*"),
  Forge .dck ("1 Forest|ZNR") and MTGO .dek (XML) files, with section headers
  (Commander, Deck, Sideboard, Maybeboard...). A pinned set + collector number is
  honoured exactly; a pinned set alone limits the choice to that set.
* Imports public Archidekt decks from a URL.
* Card data: downloads Scryfall's "default cards" bulk file (~80 MB) once, caches a
  compact index, and refreshes it when Scryfall publishes a new one. Cards newer
  than the cached data, and everything in "Live API" mode, go through the API.
* Picks the printing with the lowest "weirdness score" (see score_card): English
  first, then no promos / showcase / borderless / extended art / full art /
  textless / Secret Lair / Un-sets / digital-only / missing scans, then the art
  preference (newest normal frame, original printing, or classic old border).
* Basic lands with 2+ copies get random distinct arts, one set each where possible,
  named "Forest (Zendikar Rising).jpg".
* Optional back faces of double-faced cards, tokens and emblems the deck makes,
  per-copy files for proxy printing, card-type subfolders, CSV manifest.
* Typos are fixed with Scryfall's fuzzy search and listed in the Issues tab.
* Network calls that time out (or hit a server error) go to the back of the queue
  and are retried, up to 3 attempts. Images download 4 at a time.
* Printing tab: lays cards out on sheets (Brother DCP-T520W preset for A4 borderless,
  exact 63 x 88 mm with calibration, or fully custom), cut marks in the empty margins,
  and saves a PDF, saves sheet images, or prints straight to a Windows printer -
  asking before each sheet or all at once.

Card data and images are provided by Scryfall (scryfall.com). Scrybe is unofficial
Fan Content; not approved or endorsed by Wizards of the Coast or Scryfall.
"""

import csv
import http.client
import shlex
import shutil
import subprocess
import tempfile
import gzip
import hashlib
import json
import os
import queue
import random
import re
import sys
import threading
import traceback
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed

try:  # the engine works without tkinter (used by the tests); the GUI needs it
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk
except ImportError:  # pragma: no cover
    tk = None

APP_NAME = "Adromedary's Scrybe"
__version__ = "2.0.0"
__author__ = "Adromedary"

USER_AGENT = f"AdromedarysScrybe/{__version__}"
API = "https://api.scryfall.com"
API_MIN_INTERVAL = 0.11      # Scryfall asks for roughly 10 requests per second at most
HTTP_TIMEOUT = 30
MAX_ATTEMPTS = 3             # a timed-out card is retried at the back of the queue, 3 tries total
DOWNLOAD_WORKERS = 4         # images come from Scryfall's CDN, which isn't rate limited
COLLECTION_BATCH = 75
BULK_CHECK_HOURS = 24        # how often to ask Scryfall whether newer card data exists
INDEX_FORMAT = 8             # bump when the cached index layout changes
PROGRESS_EVERY = 5000

# ===========================================================================
# Networking
# ===========================================================================


class NotFound(Exception):
    pass


class NetError(Exception):
    def __init__(self, message, retryable=False):
        super().__init__(message)
        self.retryable = retryable


_api_lock = threading.Lock()
_api_last = [0.0]


def _describe(e):
    reason = getattr(e, "reason", None)
    text = str(reason if reason is not None else e)
    if "timed out" in text.lower() or isinstance(e, TimeoutError) or isinstance(reason, TimeoutError):
        return "timed out"
    return text


def http_bytes(url, data=None, method=None, timeout=HTTP_TIMEOUT):
    """GET/POST returning raw bytes. Raises NotFound on 404, NetError otherwise.
    429 responses wait for Retry-After and try again without counting as a failure."""
    is_api = url.startswith(API)
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json;q=0.9,*/*;q=0.8"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    for _ in range(8):
        if is_api:
            with _api_lock:
                wait = API_MIN_INTERVAL - (time.monotonic() - _api_last[0])
                if wait > 0:
                    time.sleep(wait)
                _api_last[0] = time.monotonic()
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise NotFound(url)
            if e.code == 429:
                ra = e.headers.get("Retry-After") if e.headers else None
                try:
                    delay = float(ra)
                except (TypeError, ValueError):
                    delay = 2.0
                time.sleep(min(max(delay, 0.5), 60))
                continue
            raise NetError(f"HTTP {e.code}", retryable=e.code >= 500)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, http.client.HTTPException) as e:
            if isinstance(e, http.client.IncompleteRead):
                raise NetError("connection dropped mid-download", retryable=True)
            raise NetError(_describe(e), retryable=True)
    raise NetError("rate limited by Scryfall", retryable=True)


def get_json(url):
    return json.loads(http_bytes(url).decode("utf-8"))


def post_json(url, payload):
    return json.loads(http_bytes(url, json.dumps(payload).encode("utf-8"), "POST").decode("utf-8"))


def download_file(url, dest, total_hint=None, on_progress=None, cancel=None):
    """Stream a large file to disk (used for the bulk card data)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    tmp = dest + ".part"
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp, open(tmp, "wb") as f:
            total = int(resp.headers.get("Content-Length") or 0) or (total_hint or 0)
            got = 0
            while True:
                if cancel is not None and cancel.is_set():
                    raise NetError("cancelled")
                chunk = resp.read(1 << 18)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                if on_progress:
                    on_progress(got, total)
        os.replace(tmp, dest)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, http.client.HTTPException) as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        if isinstance(e, NetError):
            raise
        raise NetError(_describe(e), retryable=True)


# ===========================================================================
# Text helpers
# ===========================================================================


def norm(name):
    """Normalise a card name for matching: accents, curly quotes, case, spacing, '//'."""
    s = unicodedata.normalize("NFKD", name or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = (s.replace("’", "'").replace("‘", "'").replace("“", '"')
         .replace("”", '"').replace("–", "-").replace("—", "-"))
    s = re.sub(r"\s*/{1,2}\s*", " // ", s)
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s.replace("æ", "ae")


def safe_filename(name):
    s = name.replace(" // ", " - ").replace("//", "-")
    s = re.sub(r'[\\/*?:"<>|\x00-\x1f]', "", s).strip().rstrip(".")
    return s or "card"


def image_url(url, size):
    """Turn a Scryfall image URL into another size: normal / large / png."""
    if not url:
        return None
    out = re.sub(r"/(small|normal|large|png|art_crop|border_crop)/", f"/{size}/", url, count=1)
    if size == "png":
        out = re.sub(r"\.jpg(\?|$)", r".png\1", out)
    else:
        out = re.sub(r"\.png(\?|$)", r".jpg\1", out)
    return out


# ===========================================================================
# Decklist parsing
# ===========================================================================

SECTION_WORDS = {
    "commander": "commander", "commanders": "commander", "command zone": "commander",
    "companion": "commander", "companions": "commander",
    "deck": "main", "main": "main", "main deck": "main", "maindeck": "main",
    "mainboard": "main", "library": "main", "cards": "main",
    "sideboard": "sideboard", "side": "sideboard", "sb": "sideboard",
    "outside the game": "sideboard", "attractions": "sideboard", "stickers": "sideboard",
    "maybeboard": "maybe", "maybe": "maybe", "considering": "maybe", "maybe board": "maybe",
    "tokens": "tokens",
    "about": "about", "metadata": "about",
}

QTY_RE = re.compile(r"^(\d+)\s*[xX]?\s+(.+)$")
SET_NUM_RE = re.compile(r"\s+[\(\[]([A-Za-z0-9]{2,6})[\)\]](?:\s+([^\s\[\(]+))?\s*$")


class Entry:
    __slots__ = ("name", "qty", "set", "number", "section", "line")

    def __init__(self, name, qty=1, set_code=None, number=None, section="main", line=0):
        self.name = name
        self.qty = qty
        self.set = (set_code or "").lower() or None
        self.number = (number or "").lower() or None
        self.section = section
        self.line = line

    def __repr__(self):
        return f"Entry({self.qty} {self.name!r} set={self.set} cn={self.number} [{self.section}])"


def _header_section(line):
    t = re.sub(r"^(//+|#+)\s*", "", line.strip())
    t = re.sub(r"^\[(.*)\]$", r"\1", t)
    t = re.sub(r"\s*\(\d+\)\s*$", "", t).rstrip(":").strip().lower()
    return SECTION_WORDS.get(t)


def looks_like_decklist(text):
    if "<Cards" in text:
        return True
    return any(QTY_RE.match(l.strip()) for l in text.splitlines())


def parse_decklist(text):
    """Return a list of Entry objects from any common decklist format."""
    text = text.lstrip("﻿")
    if text.lstrip().startswith("<") and "<Cards" in text:
        return _parse_dek(text)

    entries = []
    section = "main"
    for i, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        sec = _header_section(line)
        if sec:
            section = sec
            continue
        if line.startswith(("//", "#")) or re.fullmatch(r"\[[^\]]*\]", line):
            continue  # comment or a category header we don't need
        if section == "about" or re.match(r"^(name|author|description)\s*[=:]", line, re.I):
            continue

        m = QTY_RE.match(line)
        qty, rest = (int(m.group(1)), m.group(2)) if m else (1, line)
        if qty <= 0:
            continue
        line_section = section
        set_code = number = None

        rest = re.sub(r"\s*\^[^^]*\^", "", rest)                     # Archidekt ^tags^
        for cat in re.findall(r"\[([^\]]*)\]", rest):               # Archidekt [Category] / [SET]
            low = cat.lower()
            if re.fullmatch(r"[A-Z0-9]{3,5}", cat) and not set_code:
                set_code = cat
            elif "maybe" in low or "{nodeck}" in low:
                line_section = "maybe"
            elif low.startswith("commander"):
                line_section = "commander"
            elif low.startswith("sideboard"):
                line_section = "sideboard"
        rest = re.sub(r"\s*\[[^\]]*\]", "", rest)
        rest = re.sub(r"\s*\*[A-Za-z]{1,3}\*", "", rest)              # *F* *E* foil markers
        if "|" in rest:                                               # Forge: Name|SET|art
            parts = rest.split("|")
            rest = parts[0]
            if len(parts) > 1 and parts[1].strip():
                set_code = parts[1].strip()
        sm = SET_NUM_RE.search(rest)
        if sm:
            set_code, number = sm.group(1), sm.group(2)
            rest = rest[:sm.start()]
        name = rest.strip()
        if not re.search(r"[A-Za-z]", name):
            continue
        entries.append(Entry(name, qty, set_code, number, line_section, i))
    return merge_entries(entries)


def _parse_dek(text):
    entries = []
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return entries
    for c in root.iter("Cards"):
        name = c.get("Name")
        if not name:
            continue
        try:
            qty = int(c.get("Quantity", "1"))
        except ValueError:
            qty = 1
        side = (c.get("Sideboard", "false").lower() == "true")
        entries.append(Entry(name, qty, section="sideboard" if side else "main"))
    return merge_entries(entries)


def merge_entries(entries):
    merged = OrderedDict()
    for e in entries:
        key = (norm(e.name), e.set, e.number, e.section)
        if key in merged:
            merged[key].qty += e.qty
        else:
            merged[key] = e
    return list(merged.values())


def fetch_archidekt(url):
    """Return (deck_name, text_with_printings, text_names_only) for a public Archidekt deck."""
    m = re.search(r"archidekt\.com/(?:api/)?decks/(\d+)", url)
    if not m:
        raise ValueError("That doesn't look like an Archidekt deck link.")
    data = get_json(f"https://archidekt.com/api/decks/{m.group(1)}/")
    included = {c.get("name"): c.get("includedInDeck", True) for c in data.get("categories") or []}
    groups = OrderedDict((k, ([], [])) for k in ("Commander", "Deck", "Sideboard", "Maybeboard"))
    for c in data.get("cards") or []:
        card = c.get("card") or {}
        name = (card.get("oracleCard") or {}).get("name")
        if not name:
            continue
        cats = c.get("categories") or []
        if any(x.lower() == "commander" for x in cats):
            g = "Commander"
        elif cats and not included.get(cats[0], True):
            g = "Maybeboard"
        elif any(x.lower() == "sideboard" for x in cats):
            g = "Sideboard"
        else:
            g = "Deck"
        qty = c.get("quantity") or 1
        ed = ((card.get("edition") or {}).get("editioncode") or "").upper()
        cn = card.get("collectorNumber") or ""
        pinned = f"{qty} {name} ({ed}) {cn}".rstrip() if ed else f"{qty} {name}"
        groups[g][0].append(pinned)
        groups[g][1].append(f"{qty} {name}")

    def render(idx):
        out = []
        for g, lists in groups.items():
            if lists[idx]:
                out.append(g)
                out.extend(lists[idx])
                out.append("")
        return "\n".join(out).strip() + "\n"

    return data.get("name") or f"Archidekt {m.group(1)}", render(0), render(1)


# ===========================================================================
# Printings and the "weirdness" score
# ===========================================================================

EXCLUDED_LAYOUTS = {
    "token", "double_faced_token", "emblem", "art_series", "scheme", "vanguard",
    "planar", "augment", "host", "reversible_card",
}
# Frame treatments that look odd in any mode. ("inverted" is NOT here: Scryfall puts it on
# plenty of ordinary reprints, e.g. Commander Masters and Double Masters.)
WONKY_FRAME_EFFECTS = {"showcase", "etched", "shatteredglass", "colorshifted", "placeholderimage",
                       "textless", "companion"}
WEIRD_SET_TYPES = {
    "promo", "box", "memorabilia", "funny", "alchemy", "arsenal", "token", "minigame",
    "augment", "vanguard", "masterpiece", "treasure_chest", "substitute",
}
# Alternate-art styles that read as strange (comic, poster, dossier, serialized, Japanese...).
WONKY_PROMO_TYPES = {
    "japanshowcase", "serialized", "neonink", "concept", "poster", "sourcematerial",
    "doubleexposure", "scroll", "dossier", "imagine", "headliner", "magnified", "invisibleink",
    "draculaseries", "godzillaseries", "schinesealtart", "upsidedown", "upsidedownback",
    "moonlitland", "metal", "plastic", "thick", "glossy", "playtest",
}
# promo_types that don't change how a card looks: finishes and product tags
HARMLESS_PROMO_TYPES = {
    "boosterfun", "startercollection", "starterdeck", "beginnerbox", "intropack",
    "planeswalkerdeck", "themepack", "portrait", "surgefoil", "galaxyfoil", "silverfoil",
    "ripplefoil", "doublerainbow", "rainbowfoil", "halofoil", "embossed", "textured",
    "stepandcompleat", "fracturefoil", "raisedfoil", "manafoil", "confettifoil", "oilslick",
    "chocobotrackfoil", "facetfoil", "dazzlefoil", "dragonscalefoil", "cosmicfoil",
    "singularityfoil", "firstplacefoil", "gilded", "gleaminggold", "brawldeck", "bundle",
    "setextension", "universesbeyond",
}
HARMLESS_PROMO_RE = re.compile(r"^ff[a-z0-9]*$")   # Final Fantasy sub-game tags (ffvii, ffx...)
# Dungeons & Dragons sets aren't tagged Universes Beyond by Scryfall but aren't Magic's own worlds.
DND_SETS = {"afr", "afc", "clb", "hbg", "pafr", "pclb", "aafr", "aclb", "tafr", "tafc", "tclb"}
OLD_FRAMES = ("1993", "1997")
TYPE_ORDER = ("Creature", "Planeswalker", "Battle", "Land", "Instant", "Sorcery",
              "Artifact", "Enchantment")
TYPE_FOLDERS = {"Creature": "Creatures", "Planeswalker": "Planeswalkers", "Battle": "Battles",
                "Land": "Lands", "Instant": "Instants", "Sorcery": "Sorceries",
                "Artifact": "Artifacts", "Enchantment": "Enchantments", "Other": "Other"}
FILTER_MODES = ("normal", "fullart", "off")


def score_card(card, is_token=False):
    """Score one printing for the three filter modes.

    Returns (hard, common, normal_extra, tier, ub, why_common, why_normal):
      hard      language, missing scan, digital, oversized, non-game layouts (always counted)
      common    oddities no mode wants: promos, Secret Lair, Un-sets, showcase/etched frames,
                comic/poster/serialized art, retro frames, The List, retired art...
      normal_extra  what only the Normal filter avoids: borderless, full art, extended art
      tier      Normal Fullart preference: 0 full art or borderless, 1 extended art, 2 regular
      ub        True for Universes Beyond and Dungeons & Dragons printings
    """
    hard = common = normal = 0
    why_c, why_n = [], []

    lang = card.get("lang") or "en"
    if lang != "en":
        hard += 8
        why_c.append(f"non-English ({lang})")
    status = card.get("image_status")
    if status in ("placeholder", "missing"):
        hard += 20
        why_c.append("no image scan")
    elif status == "lowres":
        hard += 1
        why_c.append("low-res scan")
    if card.get("digital"):
        hard += 5
        why_c.append("digital-only")
    if card.get("oversized"):
        hard += 5
        why_c.append("oversized")
    if not is_token and card.get("layout") in EXCLUDED_LAYOUTS:
        hard += 10
        why_c.append(f"layout: {card.get('layout')}")

    def c(points, reason):
        nonlocal common
        common += points
        why_c.append(reason)

    def n(points, reason):
        nonlocal normal
        normal += points
        why_n.append(reason)

    promo_types = card.get("promo_types") or []
    s = card.get("set") or ""
    ub = "universesbeyond" in promo_types or s in DND_SETS
    if ub:
        why_c.append("Universes Beyond" if s not in DND_SETS else "Dungeons & Dragons set")
    if card.get("content_warning"):
        c(5, "retired art")
    if card.get("textless"):
        c(3, "textless")
    set_type = card.get("set_type")
    if set_type in WEIRD_SET_TYPES and not (is_token and set_type == "token"):
        c(3, "Secret Lair" if set_type == "box" else f"{set_type} set")
    border = card.get("border_color")
    if border not in ("black", "white", "borderless"):
        c(3, f"{border} border")
    if card.get("promo"):
        c(2, "promo")
    if card.get("variation"):
        c(2, "alternate-art variation")
    if s in ("plst", "plist", "ulst", "slx"):
        c(1, "The List reprint")
    frame = card.get("frame")
    if frame == "future":
        c(2, "timeshifted frame")
    elif frame in OLD_FRAMES and (card.get("released_at") or "") >= "2003-07-29" and not is_token:
        c(2, "retro frame")
    fx = set(card.get("frame_effects") or [])
    wonky = fx & WONKY_FRAME_EFFECTS
    if wonky:
        c(2 * len(wonky), ", ".join(sorted(wonky)))
    odd = [t for t in promo_types if t in WONKY_PROMO_TYPES]
    if odd:
        c(2 * len(odd), ", ".join(odd))
    other = [t for t in promo_types if t not in WONKY_PROMO_TYPES and t not in HARMLESS_PROMO_TYPES
             and not HARMLESS_PROMO_RE.match(t)]
    if other:
        c(len(other), ", ".join(other))

    full = bool(card.get("full_art")) or "fullart" in fx
    if border == "borderless":
        n(3, "borderless")
    if full:
        n(2, "full art")
    if "extendedart" in fx:
        n(2, "extended art")
    tier = 0 if (full or border == "borderless") else (1 if "extendedart" in fx else 2)
    return hard, common, normal, tier, ub, why_c, why_n


class Print:
    """A compact record of one printing - small enough to cache ~110k of them."""
    FIELDS = ("id", "name", "front", "back_name", "set", "set_name", "cn", "released",
              "lang", "sb", "sc", "sn", "tier", "ub", "why", "whyn", "img", "back_img", "frame",
              "illus", "ptype", "basic", "tokens", "oracle", "artist", "is_token", "extra",
              "cmc", "ci", "usd", "settype", "pname")
    __slots__ = FIELDS

    def to_list(self):
        return [getattr(self, f) for f in self.FIELDS]

    @classmethod
    def from_list(cls, values):
        p = cls.__new__(cls)
        for f, v in zip(cls.FIELDS, values):
            setattr(p, f, v)
        return p

    def score(self, mode):
        if mode == "off":
            return self.sb
        return self.sb + self.sc + (self.sn if mode == "normal" else 0)

    def reasons(self, mode):
        return list(self.why) + (list(self.whyn) if mode == "normal" else [])

    def __repr__(self):
        return f"<{self.name} {self.set.upper()} #{self.cn} {self.lang} n={self.score('normal')}>"


def _ptype(type_line):
    left = (type_line or "").split("//")[0].split("—")[0]
    for t in TYPE_ORDER:
        if t in left:
            return t
    return "Other"


def make_print(card):
    faces = card.get("card_faces") or []
    iu = card.get("image_uris") or (faces[0].get("image_uris") if faces else None) or {}
    img = iu.get("normal") or iu.get("large") or iu.get("png")
    if not img:
        return None
    p = Print.__new__(Print)
    p.id = card.get("id")
    p.name = card.get("name") or ""
    p.front = faces[0].get("name") if faces else p.name
    p.back_name = p.back_img = None
    if len(faces) > 1 and not card.get("image_uris") and faces[1].get("image_uris"):
        biu = faces[1]["image_uris"]
        p.back_img = biu.get("normal") or biu.get("large") or biu.get("png")
        p.back_name = faces[1].get("name")
    layout = card.get("layout")
    p.is_token = layout in ("token", "double_faced_token", "emblem")
    p.set = (card.get("set") or "").lower()
    p.set_name = card.get("set_name") or p.set.upper()
    p.settype = card.get("set_type") or ""
    p.cn = card.get("collector_number") or ""
    try:
        p.released = int((card.get("released_at") or "0").replace("-", ""))
    except ValueError:
        p.released = 0
    p.lang = card.get("lang") or "en"
    p.sb, p.sc, p.sn, p.tier, p.ub, p.why, p.whyn = score_card(card, p.is_token)
    p.img = img
    p.frame = card.get("frame") or ""
    type_line = card.get("type_line") or (faces[0].get("type_line") if faces else "") or ""
    p.ptype = _ptype(type_line)
    tl = type_line.split("//")[0].lower()
    p.basic = (not p.is_token) and "basic" in tl and "land" in tl
    p.illus = (card.get("illustration_id") or (faces[0].get("illustration_id") if faces else None)) \
        if (p.basic or p.is_token) else None
    p.tokens = []
    if not p.is_token:
        for part in card.get("all_parts") or []:
            if part.get("id") == p.id:
                continue
            if part.get("component") == "token" or "Emblem" in (part.get("type_line") or ""):
                p.tokens.append(part["id"])
    p.oracle = (card.get("oracle_id") or (faces[0].get("oracle_id") if faces else None)) \
        if p.is_token else None
    p.artist = card.get("artist") or ""
    p.extra = None
    if p.is_token:
        src = faces[0] if faces and "power" not in card else card
        pt = f"{src.get('power')}-{src.get('toughness')}" if src.get("power") is not None else ""
        colors = "".join(card.get("colors") or (faces[0].get("colors") if faces else []) or []) or "C"
        p.extra = f"{pt} {colors}".strip()
    try:
        p.cmc = float(card.get("cmc") or 0)
    except (TypeError, ValueError):
        p.cmc = 0.0
    p.ci = "".join(card.get("color_identity") or [])
    # in-universe names printed on Universes Beyond cards (Through the Omenpaths: "Margot, On the Case")
    pn = card.get("printed_name") or (faces[0].get("printed_name") if faces else None)
    p.pname = pn if (pn and p.lang == "en" and norm(pn) not in (norm(p.name), norm(p.front))) else None
    prices = card.get("prices") or {}
    usd = prices.get("usd") or prices.get("usd_foil") or prices.get("usd_etched")
    try:
        p.usd = round(float(usd), 2) if usd else None
    except ValueError:
        p.usd = None
    return p


# ---------- choosing printings ----------

ART_PREFS = ("newest", "oldest", "classic")


def _mode(mode):
    """Accept the old True/False filter flag as well as a mode name."""
    if mode is True:
        return "normal"
    if mode is False or mode is None:
        return "off"
    return mode if mode in FILTER_MODES else "normal"


def rank_key(p, mode, pref):
    """Smaller is better. English first; then, with a filter on, Magic's own universe
    before Universes Beyond; then the mode's score; then (Fullart) the art tier; then
    the art preference and release date."""
    mode = _mode(mode)
    nonen = p.lang != "en"
    ub = bool(p.ub) if mode != "off" else False
    tier = p.tier if mode == "fullart" else 0
    old = p.frame in OLD_FRAMES
    if pref == "oldest":
        return (nonen, ub, p.score(mode), tier, 0, p.released)
    if pref == "classic":
        return (nonen, ub, p.score(mode), tier, 0 if old else 1, -p.released)
    modern = 0 if p.frame == "2015" else (1 if not old else 2)
    return (nonen, ub, p.score(mode), tier, modern, -p.released)


def choose_best(prints, mode, pref):
    return min(prints, key=lambda p: rank_key(p, mode, pref))


def choose_variety(prints, qty, mode, pref, rng):
    """Pick `qty` printings with different art, a different set each where possible,
    chosen at random from the cleanest tier. With a filter on it never drops to a
    weirder tier just for variety (no odd basics sneaking in)."""
    mode = _mode(mode)
    if not prints:
        return [], 0
    ranked = sorted(prints, key=lambda p: (rank_key(p, mode, pref), rank_key(p, "normal", pref)))
    per_art = OrderedDict()                 # one printing per illustration: its cleanest one
    for p in ranked:
        per_art.setdefault(p.illus or p.id, p)
    ranked = list(per_art.values())
    cut = 2 if mode == "off" else 4         # (nonEN, score) / (nonEN, UB, score, tier)
    best = rank_key(ranked[0], mode, pref)[:cut]
    tiers = OrderedDict()
    for p in ranked:
        k = rank_key(p, mode, pref)
        if mode != "off" and k[:cut] != best:
            continue
        tiers.setdefault(k[:cut + 1], []).append(p)

    chosen, arts, sets = [], set(), set()
    for tier in tiers.values():
        pool = tier[:]
        rng.shuffle(pool)
        for p in pool:                       # pass 1: new set and new art
            if len(chosen) >= qty:
                break
            art = p.illus or p.id
            if p.set not in sets and art not in arts:
                chosen.append(p)
                sets.add(p.set)
                arts.add(art)
        for p in pool:                       # pass 2: new art, set may repeat
            if len(chosen) >= qty:
                break
            art = p.illus or p.id
            if art not in arts:
                chosen.append(p)
                arts.add(art)
        if len(chosen) >= qty:
            break
    distinct = len(chosen)
    i = 0
    while len(chosen) < qty:
        chosen.append(chosen[i % distinct])
        i += 1
    return chosen, distinct


# ===========================================================================
# Card data: bulk index (cached on disk) + live API
# ===========================================================================


def app_data_dir():
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if base:
        path = os.path.join(base, "AdromedarysScrybe")
    else:                                   # Linux / macOS: ~/.local/share (keeps an older ~/.adromedarys_scrybe)
        old = os.path.join(os.path.expanduser("~"), ".adromedarys_scrybe")
        xdg = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
        path = old if os.path.isdir(old) else os.path.join(xdg, "AdromedarysScrybe")
    os.makedirs(path, exist_ok=True)
    return path


class CardIndex:
    def __init__(self, prints, label=""):
        self.label = label
        self.count = len(prints)
        self.by_name = {}
        self.by_setnum = {}
        self.tokens_by_id = {}
        self.tokens_by_oracle = {}
        aliases = {}
        for p in prints:
            if p.is_token:
                self.tokens_by_id[p.id] = p
                if p.oracle:
                    self.tokens_by_oracle.setdefault(p.oracle, []).append(p)
                continue
            key = norm(p.name)
            self.by_name.setdefault(key, []).append(p)
            fkey = norm(p.front)
            if fkey != key:
                aliases.setdefault(fkey, set()).add(key)
            sk = (p.set, p.cn.lower())
            old = self.by_setnum.get(sk)
            if old is None or (old.lang != "en" and p.lang == "en"):
                self.by_setnum[sk] = p
        for fkey, keys in aliases.items():
            if fkey not in self.by_name and len(keys) == 1:
                self.by_name[fkey] = self.by_name[next(iter(keys))]
        printed = {}
        for p in prints:
            if not p.is_token and getattr(p, "pname", None):
                printed.setdefault(norm(p.pname), []).append(p)
        for pkey, ps in printed.items():          # the in-universe name finds that printing
            self.by_name.setdefault(pkey, ps)


def _iter_bulk_cards(path, cancel=None):
    opener = gzip.open if path.lower().endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as f:
        for line in f:
            if cancel is not None and cancel.is_set():
                return
            line = line.strip().rstrip(",")
            if not line or line in ("[", "]"):
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def build_index_from_bulk(path, emit=None, cancel=None):
    prints = []
    for n, card in enumerate(_iter_bulk_cards(path, cancel), 1):
        p = make_print(card)
        if p:
            prints.append(p)
        if emit and n % PROGRESS_EVERY == 0:
            emit("status", f"Indexing card data... {n:,} printings read")
    return prints


class BulkManager:
    """Downloads / caches Scryfall bulk data and the compact index built from it."""

    def __init__(self, data_dir, emit, cancel):
        self.dir = data_dir
        self.emit = emit
        self.cancel = cancel
        self.meta_path = os.path.join(data_dir, "bulk_meta.json")

    def _meta(self):
        try:
            with open(self.meta_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_meta(self, meta):
        try:
            with open(self.meta_path, "w", encoding="utf-8") as f:
                json.dump(meta, f)
        except OSError:
            pass

    def status_text(self):
        meta = self._meta()
        f = meta.get("file")
        if f and os.path.exists(os.path.join(self.dir, f)):
            return f"Cached card data: {meta.get('updated_at', '?')[:10]} ({f})"
        return "No card data cached yet - it downloads (~80 MB) on the first run."

    def ensure_auto(self, force_check=False):
        meta = self._meta()
        local = os.path.join(self.dir, meta["file"]) if meta.get("file") else None
        if local and not os.path.exists(local):
            local = None
        fresh = time.time() - meta.get("checked_at", 0) < BULK_CHECK_HOURS * 3600
        if local and fresh and not force_check:
            return local
        self.emit("status", "Checking Scryfall for new card data...")
        try:
            info = get_json(API + "/bulk-data/default_cards")
        except (NetError, NotFound, ValueError) as e:
            if local:
                self.emit("issue", "-", "Card data", "Note",
                          f"Couldn't check for newer card data ({e}); using the cached copy.")
                return local
            raise NetError(f"couldn't reach Scryfall to get card data ({e})")
        uri = info.get("jsonl_download_uri") or info.get("download_uri")
        fname = uri.rsplit("/", 1)[-1].split("?")[0]
        dest = os.path.join(self.dir, fname)
        if not os.path.exists(dest):
            size = info.get("compressed_size") or info.get("size") or 0

            def prog(got, total):
                self.emit("progress", got, total or got or 1,
                          f"Downloading card data... {got / 1e6:.0f} / {(total or 0) / 1e6:.0f} MB")

            self.emit("mode", "determinate")
            download_file(uri, dest, size, prog, self.cancel)
            for old in os.listdir(self.dir):            # drop superseded data + indexes
                if old != fname and (old.startswith("default-cards") or old.startswith("idx-")):
                    try:
                        os.remove(os.path.join(self.dir, old))
                    except OSError:
                        pass
        self._save_meta({"file": fname, "updated_at": info.get("updated_at", ""),
                         "checked_at": time.time()})
        return dest

    def load_index(self, raw_path):
        st = os.stat(raw_path)
        sig = f"{os.path.abspath(raw_path)}|{st.st_size}|{int(st.st_mtime)}|{INDEX_FORMAT}"
        cache = os.path.join(self.dir, "idx-" + hashlib.sha1(sig.encode()).hexdigest()[:16] + ".json.gz")
        if os.path.exists(cache):
            self.emit("status", "Loading cached card index...")
            try:
                with gzip.open(cache, "rt", encoding="utf-8") as f:
                    data = json.load(f)
                if data.get("format") == INDEX_FORMAT:
                    return CardIndex([Print.from_list(x) for x in data["prints"]], raw_path)
            except (OSError, ValueError, KeyError, EOFError):
                pass
        self.emit("mode", "indeterminate")
        self.emit("status", "Indexing card data (first time only)...")
        prints = build_index_from_bulk(raw_path, self.emit, self.cancel)
        if self.cancel.is_set():
            raise NetError("cancelled")
        try:
            with gzip.open(cache + ".part", "wt", encoding="utf-8", compresslevel=3) as f:
                json.dump({"format": INDEX_FORMAT, "prints": [p.to_list() for p in prints]}, f,
                          separators=(",", ":"))
            os.replace(cache + ".part", cache)
        except OSError:
            pass
        return CardIndex(prints, raw_path)


class ApiSource:
    def __init__(self):
        self.names = {}
        self.setnums = {}
        self.ids = {}
        self.fuzzy_cache = {}

    def _search(self, query):
        url = f"{API}/cards/search?" + urllib.parse.urlencode(
            {"q": query, "unique": "prints", "order": "released", "dir": "desc"})
        cards = []
        for _ in range(20):
            try:
                data = get_json(url)
            except NotFound:
                break
            cards.extend(data.get("data") or [])
            if not data.get("has_more"):
                break
            url = data.get("next_page")
        return cards

    def prints_for_name(self, name):
        key = norm(name)
        if key in self.names:
            return self.names[key]
        q = name.replace('"', "")
        cards = self._search(f'!"{q}" lang:en') or self._search(f'!"{q}" lang:any')
        if not cards:                               # maybe an in-universe printed name
            try:
                card = get_json(f"{API}/cards/named?" + urllib.parse.urlencode({"fuzzy": name}))
                if norm(card.get("printed_name") or "") == key:
                    cards = [card]
            except NotFound:
                pass
        prints = [p for p in (make_print(c) for c in cards) if p and not p.is_token] or None
        self.names[key] = prints
        return prints

    def by_setnum(self, set_code, number):
        key = (set_code, number)
        if key not in self.setnums:
            try:
                card = get_json(f"{API}/cards/{urllib.parse.quote(set_code)}/{urllib.parse.quote(number)}")
                self.setnums[key] = make_print(card)
            except NotFound:
                self.setnums[key] = None
        return self.setnums[key]

    def by_ids(self, ids):
        todo = [i for i in ids if i not in self.ids]
        for i in range(0, len(todo), COLLECTION_BATCH):
            chunk = todo[i:i + COLLECTION_BATCH]
            data = post_json(f"{API}/cards/collection", {"identifiers": [{"id": x} for x in chunk]})
            for card in data.get("data") or []:
                self.ids[card.get("id")] = make_print(card)
            for x in chunk:
                self.ids.setdefault(x, None)
        return {i: self.ids.get(i) for i in ids}

    def fuzzy(self, name):
        key = norm(name)
        if key not in self.fuzzy_cache:
            try:
                card = get_json(f"{API}/cards/named?" + urllib.parse.urlencode({"fuzzy": name}))
                self.fuzzy_cache[key] = card.get("name")
            except NotFound:
                self.fuzzy_cache[key] = None
        return self.fuzzy_cache[key]


class Source:
    """Bulk index first, live API for anything the index doesn't have."""

    def __init__(self, index, api):
        self.index = index
        self.api = api

    def in_index(self, name):
        return self.index is not None and norm(name) in self.index.by_name

    def setnum_in_index(self, s, n):
        return self.index is not None and (s, n) in self.index.by_setnum

    def prints_for_name(self, name):
        if self.in_index(name):
            return self.index.by_name[norm(name)]
        return self.api.prints_for_name(name)

    def by_setnum(self, s, n):
        if self.setnum_in_index(s, n):
            return self.index.by_setnum[(s, n)]
        return self.api.by_setnum(s, n)


# ===========================================================================
# The job engine
# ===========================================================================


class Options:
    def __init__(self, **kw):
        self.source = "auto"            # auto | api | local
        self.local_bulk = ""
        self.quality = "normal"         # normal | large | png
        self.art_pref = "newest"
        self.name_style = "name"        # name | name_set | set_num
        self.filter_mode = "normal"     # normal | fullart | off
        self.vary_basics = True
        self.back_faces = True
        self.tokens = True
        self.sort_types = False
        self.copies = False
        self.skip_maybe = True
        self.overwrite = False
        self.__dict__.update(kw)


class Deck:
    def __init__(self, name, entries, out_dir):
        self.name = name
        self.entries = entries
        self.out_dir = out_dir


class DownloadItem:
    __slots__ = ("deck", "label", "url", "path", "print", "face", "attempts", "result", "copies", "kind",
                 "extras")

    def __init__(self, deck, label, url, path, pr, face, copies=1, kind="card", extras=None):
        self.deck, self.label, self.url, self.path, self.print, self.face = deck, label, url, path, pr, face
        self.copies, self.kind = copies, kind
        self.extras = extras or []          # more files with the same image, copied locally
        self.attempts = 0
        self.result = None


SOFT_KINDS = {"Corrected", "Fallback", "Variety", "Note", "Pinned"}


class Engine:
    def __init__(self, opts, emit, cancel, index_cache, data_dir=None):
        self.o = opts
        self._emit = emit
        self.cancel = cancel
        self.index_cache = index_cache      # dict kept by the app between runs
        self.data_dir = data_dir or app_data_dir()
        self.api = ApiSource()
        self.rng = random.Random()
        self.hard = self.soft = 0

    def emit(self, *ev):
        if ev[0] == "issue":
            if ev[3] in SOFT_KINDS:
                self.soft += 1
            else:
                self.hard += 1
        self._emit(*ev)

    # ---------- generic queue with requeue-on-timeout ----------

    def run_queue(self, tasks, label):
        """tasks: list of (description, fn). Retryable failures go to the back of the
        queue, up to MAX_ATTEMPTS tries. Returns {description: error or None}."""
        q = deque((d, fn, 0) for d, fn in tasks)
        total = len(q)
        done = 0
        errors = {}
        while q and not self.cancel.is_set():
            d, fn, tries = q.popleft()
            self.emit("progress", done, max(total, 1), f"{label} {done + 1}/{total}: {d}")
            try:
                fn()
                done += 1
            except NetError as e:
                tries += 1
                if e.retryable and tries < MAX_ATTEMPTS:
                    q.append((d, fn, tries))
                else:
                    errors[d] = f"{e} (after {tries} attempt{'s' if tries > 1 else ''})"
                    done += 1
        return errors

    # ---------- data source ----------

    def prepare_source(self):
        index = None
        if self.o.source in ("auto", "local"):
            bm = BulkManager(self.data_dir, self.emit, self.cancel)
            try:
                if self.o.source == "local":
                    raw = self.o.local_bulk
                    if not raw or not os.path.exists(raw):
                        raise NetError("the chosen bulk data file doesn't exist")
                else:
                    raw = bm.ensure_auto()
                st = os.stat(raw)
                key = (os.path.abspath(raw), st.st_size, int(st.st_mtime))
                index = self.index_cache.get(key)
                if index is None:
                    index = bm.load_index(raw)
                    self.index_cache.clear()
                    self.index_cache[key] = index
            except (NetError, OSError) as e:
                if self.cancel.is_set():
                    raise
                self.emit("issue", "-", "Card data", "Note",
                          f"Bulk card data unavailable ({e}) - using the live Scryfall API instead.")
        return Source(index, self.api)

    # ---------- resolving one deck ----------

    def resolve_deck(self, deck, src):
        o = self.o
        entries = [e for e in deck.entries if not (o.skip_maybe and e.section == "maybe")]
        entries = [e for e in entries if e.section != "tokens"]

        # Pre-fetch everything the bulk index can't answer, with requeue on timeouts.
        tasks, seen = [], set()
        for e in entries:
            if e.set and e.number and not src.setnum_in_index(e.set, e.number):
                k = ("sn", e.set, e.number)
                if k not in seen:
                    seen.add(k)
                    tasks.append((f"{e.name} ({e.set.upper()} {e.number})",
                                  lambda e=e: self.api.by_setnum(e.set, e.number)))
            if not src.in_index(e.name) and norm(e.name) not in seen:
                seen.add(norm(e.name))
                tasks.append((e.name, lambda e=e: self.api.prints_for_name(e.name)))
        failed = self.run_queue(tasks, f"[{deck.name}] Looking up") if tasks else {}

        selections = []   # (entry, [Print...], canonical_name)
        for e in entries:
            if self.cancel.is_set():
                break
            if e.name in failed:
                self.emit("issue", deck.name, e.name, "Lookup failed", failed[e.name])
                continue
            # exact printing requested
            if e.set and e.number:
                p = None
                try:
                    p = src.by_setnum(e.set, e.number)
                except (NetError, NotFound):
                    p = None
                if p and norm(p.name) in (norm(e.name), norm(p.front)) or (p and norm(e.name) in norm(p.name)):
                    selections.append((e, [p] * e.qty, p.name))
                    continue
                self.emit("issue", deck.name, e.name, "Pinned",
                          f"{e.set.upper()} #{e.number} not found for this card - picked the best printing instead.")

            prints, canon = self._prints_with_correction(deck, e.name, src)
            if not prints:
                continue
            set_pinned = False
            if e.set:
                in_set = [p for p in prints if p.set == e.set]
                if in_set:
                    prints, set_pinned = in_set, True
                elif not e.number:
                    self.emit("issue", deck.name, canon, "Pinned",
                              f"No printing in set {e.set.upper()} - picked the best printing instead.")

            if prints[0].basic and e.qty > 1 and o.vary_basics and not e.number:
                # A set the user chose on purpose may use all of its arts (e.g. ZNR full-art lands).
                picks, distinct = choose_variety(prints, e.qty, "off" if set_pinned else o.filter_mode,
                                                 o.art_pref, self.rng)
                if distinct < e.qty:
                    self.emit("issue", deck.name, canon, "Variety",
                              f"Only {distinct} distinct art(s) for {e.qty} copies - each art is downloaded "
                              "once and printed as many times as needed.")
                if not set_pinned:
                    for p in OrderedDict((x.id, x) for x in picks).values():
                        self._note_fallback(deck, canon, p)
                selections.append((e, picks, canon))
            else:
                best = choose_best(prints, o.filter_mode, o.art_pref)
                self._note_fallback(deck, canon, best)
                selections.append((e, [best] * e.qty, canon))
        return selections

    def _prints_with_correction(self, deck, name, src):
        try:
            prints = src.prints_for_name(name)
        except NetError as e:
            self.emit("issue", deck.name, name, "Lookup failed", str(e))
            return None, name
        if prints:
            pn = getattr(prints[0], "pname", None)
            return prints, (pn if pn and norm(pn) == norm(name) else prints[0].name)
        fixed = None
        for _ in range(MAX_ATTEMPTS):
            try:
                fixed = self.api.fuzzy(name)
                break
            except NetError as e:
                if not e.retryable:
                    break
        if fixed:
            try:
                prints = src.prints_for_name(fixed)
            except NetError:
                prints = None
            if prints:
                self.emit("issue", deck.name, name, "Corrected", f"Read as \"{fixed}\".")
                return prints, fixed
        self.emit("issue", deck.name, name, "Not found", "No card with this name on Scryfall - check the spelling.")
        return None, name

    def _note_fallback(self, deck, name, p):
        mode = _mode(self.o.filter_mode)
        label = f"{name} ({p.set_name})"
        if p.lang != "en":
            self.emit("issue", deck.name, label, "Fallback", f"No English printing exists - used {p.lang}.")
        elif p.sb >= 20 or "no image scan" in p.why:
            self.emit("issue", deck.name, label, "Fallback", "Every printing lacks a real scan - used the best available.")
        elif mode == "off":
            return
        elif p.ub:
            self.emit("issue", deck.name, label, "Fallback",
                      "Only exists outside Magic's own universe (Universes Beyond / D&D) - used the cleanest printing.")
        elif p.score(mode) > 0:
            why = [r for r in p.reasons(mode) if r not in ("Universes Beyond", "Dungeons & Dragons set")]
            self.emit("issue", deck.name, label, "Fallback",
                      "No fully normal printing - used the closest: " + "; ".join(why))

    # ---------- tokens ----------

    def resolve_tokens(self, deck, selections, src):
        ids = []
        for _, picks, _ in selections:
            for p in picks:
                for t in p.tokens or []:
                    if t not in ids:
                        ids.append(t)
        if not ids:
            return []
        found = {}
        idx = src.index
        missing = []
        for t in ids:
            if idx is not None and t in idx.tokens_by_id:
                found[t] = idx.tokens_by_id[t]
            else:
                missing.append(t)
        if missing:
            holder = {}
            err = self.run_queue([("tokens", lambda: holder.update(self.api.by_ids(missing)))],
                                 f"[{deck.name}] Fetching tokens")
            if err:
                self.emit("issue", deck.name, "Tokens", "Lookup failed", err.get("tokens", ""))
            found.update({k: v for k, v in holder.items() if v})
        chosen = OrderedDict()
        for t in ids:
            p = found.get(t)
            if not p:
                continue
            key = p.oracle or p.id
            if key in chosen:
                continue
            if idx is not None and p.oracle in idx.tokens_by_oracle:
                best = choose_best(idx.tokens_by_oracle[p.oracle], self.o.filter_mode, "newest")
                # keep the token printed for this card's own set unless it's actually worse
                if rank_key(best, self.o.filter_mode, "newest")[:3] < rank_key(p, self.o.filter_mode, "newest")[:3]:
                    p = best
            chosen[key] = p
        return list(chosen.values())

    # ---------- files ----------

    def plan_files(self, deck, selections, tokens):
        o = self.o
        items, used = [], set()
        size = {"normal": "normal", "large": "large", "png": "png"}[o.quality]
        ext = ".png" if size == "png" else ".jpg"

        def unique(folder, base):
            path = os.path.join(folder, safe_filename(base) + ext)
            n = 2
            while path.lower() in used:
                path = os.path.join(folder, f"{safe_filename(base)} ({n}){ext}")
                n += 1
            used.add(path.lower())
            return path

        def styled(p, display):
            if o.name_style == "name_set":
                return f"{display} ({p.set_name})"
            if o.name_style == "set_num":
                return f"{p.set.upper()} {p.cn} - {display}"
            return display

        for e, picks, canon in selections:
            p0 = picks[0]
            folder = deck.out_dir
            if o.sort_types:
                folder = os.path.join(folder, "Commander" if e.section == "commander"
                                      else TYPE_FOLDERS.get(p0.ptype, "Other"))
            groups = OrderedDict()                 # each distinct printing once, with its count
            for p in picks:
                groups.setdefault(p.id, [p, 0])[1] += 1
            varied = len(groups) > 1
            set_names = [g[0].set_name for g in groups.values()]
            for p, count in groups.values():
                display = p.front if p.back_img else p.name
                if varied:
                    base = f"{display} ({p.set_name}" + (f" {p.cn})" if set_names.count(p.set_name) > 1 else ")")
                else:
                    base = styled(p, display)
                url = image_url(p.img, size)
                if o.copies and count > 1:         # one file per copy: download once, copy the rest
                    main = unique(folder, base)
                    extras = [unique(folder, f"{base} ({i})") for i in range(2, count + 1)]
                    items.append(DownloadItem(deck, canon, url, main, p, "front", 1, "card", extras))
                else:
                    items.append(DownloadItem(deck, canon, url, unique(folder, base), p, "front", count))
                if o.back_faces and p.back_img:
                    back = f"{base} [back - {p.back_name}]"
                    burl = image_url(p.back_img, size)
                    if o.copies and count > 1:
                        extras = [unique(folder, f"{back} ({i})") for i in range(2, count + 1)]
                        items.append(DownloadItem(deck, f"{canon} (back)", burl, unique(folder, back), p, "back",
                                                  1, "back", extras))
                    else:
                        items.append(DownloadItem(deck, f"{canon} (back)", burl, unique(folder, back), p, "back",
                                                  count, "back"))
        tok_folder = os.path.join(deck.out_dir, "Tokens")
        names = [t.name for t in tokens]
        for t in tokens:
            label = t.name if "Emblem" in t.name else f"{t.name} Token"
            if names.count(t.name) > 1 and t.extra:
                label += f" ({t.extra})"
            items.append(DownloadItem(deck, label, image_url(t.img, size), unique(tok_folder, label), t, "front",
                                      1, "token"))
            if o.back_faces and t.back_img:
                items.append(DownloadItem(deck, label + " (back)", image_url(t.back_img, size),
                                          unique(tok_folder, f"{label} [back - {t.back_name}]"), t, "back", 1, "back"))
        return items

    def _fetch(self, it):
        if self.cancel.is_set():
            return "cancelled"
        result = "skipped"
        try:
            if not (os.path.exists(it.path) and not self.o.overwrite):
                data = http_bytes(it.url)
                os.makedirs(os.path.dirname(it.path), exist_ok=True)
                tmp = it.path + ".part"
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, it.path)
                result = "ok"
            for extra in it.extras:            # same art again: a local copy, no new download
                if self.o.overwrite or not os.path.exists(extra):
                    shutil.copyfile(it.path, extra)
            return result
        except NotFound:
            return NetError("image not found on Scryfall (404)")
        except NetError as e:
            return e
        except OSError as e:
            return NetError(f"couldn't save file: {e}")
        except Exception as e:                 # never let one image stop the run
            return NetError(f"{type(e).__name__}: {e}", retryable=True)

    def download(self, items):
        pending = deque(items)
        total, done = len(items), 0
        stats = {"ok": 0, "skipped": 0, "failed": 0}
        self.emit("mode", "determinate")
        while pending and not self.cancel.is_set():
            batch = list(pending)
            pending.clear()
            with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as ex:
                futures = {ex.submit(self._fetch, it): it for it in batch}
                for fut in as_completed(futures):
                    it = futures[fut]
                    try:
                        res = fut.result()
                    except Exception as e:
                        res = NetError(f"{type(e).__name__}: {e}", retryable=True)
                    if res == "cancelled":
                        continue
                    if isinstance(res, NetError):
                        it.attempts += 1
                        if res.retryable and it.attempts < MAX_ATTEMPTS:
                            pending.append(it)   # back of the queue
                            continue
                        it.result = "failed"
                        stats["failed"] += 1
                        tries = f" (after {it.attempts} attempts)" if it.attempts > 1 else ""
                        self.emit("issue", it.deck.name, it.label, "Download failed", f"{res}{tries}")
                    else:
                        it.result = res
                        stats[res] += 1
                    done += 1
                    self.emit("progress", done, max(total, 1),
                              f"Downloading images {done}/{total}: {it.label}")
        return stats

    def write_manifest(self, deck, items):
        rows = [it for it in items if it.result in ("ok", "skipped")]
        if not rows:
            return
        path = os.path.join(deck.out_dir, "scrybe_manifest.csv")
        try:
            os.makedirs(deck.out_dir, exist_ok=True)
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["File", "Card", "Face", "Set", "Set name", "Collector #", "Language",
                            "Artist", "Released", "Notes", "Scryfall ID", "Copies", "Kind"])
                for it in rows:
                    p = it.print
                    for path in [it.path] + it.extras:
                        rel = os.path.relpath(path, deck.out_dir)
                        w.writerow([rel, it.label, it.face, p.set.upper(), p.set_name, p.cn, p.lang,
                                    p.artist, str(p.released), "; ".join(p.reasons(self.o.filter_mode)), p.id,
                                    it.copies, it.kind])
        except OSError as e:
            self.emit("issue", deck.name, "Manifest", "Note", f"Couldn't write manifest: {e}")

    # ---------- whole run ----------

    def run(self, decks):
        t0 = time.time()
        try:
            self.emit("mode", "indeterminate")
            src = self.prepare_source()
            if self.cancel.is_set():
                return self.emit("done", self._summary({}, 0, t0, cancelled=True))
            self.emit("mode", "determinate")
            try:
                self.ensure_basics(src)
            except Exception as e:             # filler lands are a nice-to-have, never fatal
                self.emit("issue", "-", "Basic lands", "Note", f"Couldn't get filler basic lands: {e}")
            plan = []
            for deck in decks:
                if self.cancel.is_set():
                    break
                selections = self.resolve_deck(deck, src)
                tokens = self.resolve_tokens(deck, selections, src) if self.o.tokens else []
                plan.append((deck, self.plan_files(deck, selections, tokens)))
            all_items = [it for _, items in plan for it in items]
            stats = self.download(all_items) if not self.cancel.is_set() else {}
            for deck, items in plan:
                self.write_manifest(deck, items)
                self.emit("printables", deck.name, [(path, it.label, it.copies, it.kind) for it in items
                                                    if it.result in ("ok", "skipped")
                                                    for path in [it.path] + it.extras], deck.out_dir)
            self.emit("done", self._summary(stats, len(all_items), t0, self.cancel.is_set()))
        except Exception as e:  # never leave the GUI hanging
            self.emit("issue", "-", "Scrybe", "Error", f"{type(e).__name__}: {e}")
            self.emit("done", self._summary({}, 0, t0, cancelled=self.cancel.is_set()))

    # ---------- basic lands pack (fills empty slots on print sheets) ----------

    def ensure_basics(self, src):
        """Download a few varied basic-land arts once per filter mode and image quality."""
        o = self.o
        folder = basics_dir(o.filter_mode, o.quality)
        marker = os.path.join(folder, "pack.json")
        if os.path.exists(marker):
            return folder
        size = {"normal": "normal", "large": "large", "png": "png"}.get(o.quality, "normal")
        ext = ".png" if size == "png" else ".jpg"
        rng = random.Random(11)
        deck = Deck("Basic lands", [], folder)
        items, names, used = [], {}, set()
        self.emit("status", "Getting basic lands for filling print sheets…")
        for t in BASIC_TYPES:
            if self.cancel.is_set():
                return None
            try:
                prints = [p for p in (src.prints_for_name(t) or []) if p.basic]
            except NetError:
                continue
            if not prints:
                continue
            picks, _ = choose_variety(prints, 4 if t == "Wastes" else 9, o.filter_mode, "newest", rng)
            for p in OrderedDict((x.id, x) for x in picks).values():
                fname = safe_filename(f"{t} ({p.set_name} {p.cn})") + ext
                if fname.lower() in used:
                    continue
                used.add(fname.lower())
                names.setdefault(t, []).append(fname)
                items.append(DownloadItem(deck, f"{t} ({p.set_name})", image_url(p.img, size),
                                          os.path.join(folder, fname), p, "front", 1, "basic"))
        if not items:
            return None
        self.download(items)
        ok = {it.path for it in items if it.result in ("ok", "skipped")}
        pack = {t: [n for n in ns if os.path.join(folder, n) in ok] for t, ns in names.items()}
        try:
            os.makedirs(folder, exist_ok=True)
            with open(marker, "w", encoding="utf-8") as f:
                json.dump(pack, f, indent=1)
        except OSError:
            pass
        return folder

    def _summary(self, stats, total, t0, cancelled=False):
        return {"ok": stats.get("ok", 0), "skipped": stats.get("skipped", 0),
                "failed": stats.get("failed", 0), "total": total, "hard": self.hard,
                "soft": self.soft, "cancelled": cancelled, "seconds": time.time() - t0}


# ===========================================================================
# Printing - layout, cut marks, PDF writer, Windows printing through GDI+
# ===========================================================================

WIN = sys.platform.startswith("win")
BROTHER_PRESET = "Brother DCP-T520W - A4 borderless"
ALL_DECKS = "(all downloaded decks)"

PAPER_SIZES = OrderedDict([
    ("A4", (210.0, 297.0)), ("Letter", (215.9, 279.4)), ("Legal", (215.9, 355.6)),
    ("A3", (297.0, 420.0)), ("A5", (148.0, 210.0)), ("B5 (JIS)", (182.0, 257.0)),
    ("4 x 6 in photo", (101.6, 152.4)), ("5 x 7 in photo", (127.0, 177.8)),
    ("8 x 10 in photo", (203.2, 254.0)), ("Custom", None),
])

PRINT_DEFAULTS = {
    # layout (saved in presets)
    "paper": "A4", "custom_w": 210.0, "custom_h": 297.0, "orientation": "portrait",
    "margin_t": 16.0, "margin_r": 15.0, "margin_b": 16.0, "margin_l": 15.0,
    "gap_x": 0.0, "gap_y": 0.0, "cols": 3, "rows": 3, "size_mode": "fit",
    "card_w": 63.0, "card_h": 88.0, "scale_x": 100.0, "scale_y": 100.0,
    "align_h": "center", "align_v": "center", "offset_x": 0.0, "offset_y": 0.0,
    "page_from_driver": True,
    # marks and extras
    "marks": True, "mark_len": 0.0, "mark_gap": 0.0, "mark_width": 0.1, "mark_color": "#000000",
    "corner_fill": "#000000", "rotate_sideways": True,
    "label": True, "label_size": 7.0, "label_color": "#808080",
    # cards
    "folder": "", "subfolders": True, "include_tokens": True,
    "include_backs": False, "order": "list", "start_slot": 1, "fill": "deck_basics", "fill_card": "",
    # output
    "preset": BROTHER_PRESET, "output": "pdf", "img_format": "png", "img_dpi": 300,
    "printer": "", "driver_paper": "", "driver_media": "", "lp_options": "",
}
PRINT_DEFAULTS_V2 = {"preset", "margin_t", "margin_r", "margin_b", "margin_l", "mark_len", "mark_gap",
                     "mark_width", "label"}
LAYOUT_KEYS = ("paper", "custom_w", "custom_h", "orientation", "margin_t", "margin_r", "margin_b",
               "margin_l", "gap_x", "gap_y", "cols", "rows", "size_mode", "card_w", "card_h",
               "scale_x", "scale_y", "align_h", "align_v", "offset_x", "offset_y", "page_from_driver")


def _m(v):
    return {"margin_t": v, "margin_r": v, "margin_b": v, "margin_l": v}


BUILTIN_PRESETS = OrderedDict([
    (BROTHER_PRESET, {}),
    ("Exact 63 x 88 mm - A4", dict(size_mode="exact", page_from_driver=False, **_m(10.0))),
    ("Exact 63 x 88 mm - A4, 2 mm gaps", dict(size_mode="exact", gap_x=2.0, gap_y=2.0,
                                              page_from_driver=False, **_m(8.0))),
    ("Exact 63 x 88 mm - Letter", dict(paper="Letter", size_mode="exact", page_from_driver=False, **_m(6.0))),
    ("Exact 63 x 88 mm - A3, 16 per sheet", dict(paper="A3", size_mode="exact", cols=4, rows=4,
                                                 page_from_driver=False, **_m(10.0))),
    ("Exact 63 x 88 mm - A4 landscape, 8 per sheet", dict(orientation="landscape", size_mode="exact",
                                                           cols=4, rows=2, page_from_driver=False, **_m(10.0))),
])


def preset_values(name, user_presets):
    vals = {k: PRINT_DEFAULTS[k] for k in LAYOUT_KEYS}
    vals.update(BUILTIN_PRESETS.get(name, (user_presets or {}).get(name, {})))
    return vals


def _num(v, default):
    try:
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def paper_size(cfg):
    size = PAPER_SIZES.get(cfg.get("paper"))
    if size is None:
        size = (max(20.0, _num(cfg.get("custom_w"), 210)), max(20.0, _num(cfg.get("custom_h"), 297)))
    w, h = size
    if cfg.get("orientation") == "landscape":
        w, h = h, w
    return w, h


class Layout:
    """Where every card and cut mark goes on one sheet, in millimetres from the
    paper's top-left corner."""

    def __init__(self, cfg, page_w, page_h):
        g = lambda k: _num(cfg.get(k), PRINT_DEFAULTS[k])
        self.cfg = cfg
        self.page_w, self.page_h = page_w, page_h
        self.mt, self.mr, self.mb, self.ml = (max(0.0, g(k)) for k in
                                              ("margin_t", "margin_r", "margin_b", "margin_l"))
        gx, gy = max(0.0, g("gap_x")), max(0.0, g("gap_y"))
        aw, ah = page_w - self.ml - self.mr, page_h - self.mt - self.mb
        if aw <= 1 or ah <= 1:
            raise ValueError("The margins leave no room on the page for cards.")
        bw, bh = max(1.0, g("card_w")), max(1.0, g("card_h"))
        sx, sy = max(1.0, g("scale_x")) / 100.0, max(1.0, g("scale_y")) / 100.0
        cols, rows = int(g("cols")), int(g("rows"))
        self.fit = cfg.get("size_mode") == "fit"
        if self.fit:                        # grid stretched to fill the area, cards keep their shape
            cols, rows = max(1, cols or 3), max(1, rows or 3)
            cell_w = (aw - gx * (cols - 1)) / cols
            cell_h = (ah - gy * (rows - 1)) / rows
            if cell_w <= 0 or cell_h <= 0:
                raise ValueError("The gaps are too wide for this many cards.")
            ratio = bw / bh
            w = min(cell_w, cell_h * ratio)
            h = w / ratio
            w, h = w * sx, h * sy
        else:
            w, h = bw * sx, bh * sy
            if cols <= 0:
                cols = max(1, int((aw + gx + 1e-6) // (w + gx)))
            if rows <= 0:
                rows = max(1, int((ah + gy + 1e-6) // (h + gy)))
        self.cols, self.rows, self.card_w, self.card_h = cols, rows, w, h
        gw, gh = cols * w + gx * (cols - 1), rows * h + gy * (rows - 1)
        x0 = self.ml + {"left": 0.0, "right": aw - gw}.get(cfg.get("align_h"), (aw - gw) / 2) + g("offset_x")
        y0 = self.mt + {"top": 0.0, "bottom": ah - gh}.get(cfg.get("align_v"), (ah - gh) / 2) + g("offset_y")
        self.grid = (x0, y0, gw, gh)
        self.slots = [(x0 + c * (w + gx), y0 + r * (h + gy), w, h) for r in range(rows) for c in range(cols)]
        self.warnings = []
        e = 0.01
        if x0 < -e or y0 < -e or x0 + gw > page_w + e or y0 + gh > page_h + e:
            self.warnings.append("Some cards run off the page - lower the card count, gaps or scale.")
        elif gw > aw + e or gh > ah + e:
            self.warnings.append("Cards extend into the margins.")

    def cut_marks(self):
        """Lines in the empty margins only, lined up with every card edge."""
        cfg = self.cfg
        if not cfg.get("marks"):
            return []
        length = max(0.0, _num(cfg.get("mark_len"), 0))
        gap = max(0.0, _num(cfg.get("mark_gap"), 0))
        x0, y0, gw, gh = self.grid
        x1, y1 = x0 + gw, y0 + gh
        xs = sorted({round(v, 3) for (x, _, w, _) in self.slots for v in (x, x + w)})
        ys = sorted({round(v, 3) for (_, y, _, h) in self.slots for v in (y, y + h)})
        xs = [x for x in xs if 0 <= x <= self.page_w]
        ys = [y for y in ys if 0 <= y <= self.page_h]
        W, H = self.page_w, self.page_h
        lines = []
        end = y0 - gap                                   # top margin
        if end > 0.3:
            start = 0.0 if length == 0 else max(0.0, end - length)
            lines += [(x, start, x, end) for x in xs]
        start = y1 + gap                                 # bottom margin
        if start < H - 0.3:
            stop = H if length == 0 else min(H, start + length)
            lines += [(x, start, x, stop) for x in xs]
        end = x0 - gap                                   # left margin
        if end > 0.3:
            start = 0.0 if length == 0 else max(0.0, end - length)
            lines += [(start, y, end, y) for y in ys]
        start = x1 + gap                                 # right margin
        if start < W - 0.3:
            stop = W if length == 0 else min(W, start + length)
            lines += [(start, y, stop, y) for y in ys]
        return lines

    def describe(self):
        w, h = self.card_w, self.card_h
        base_w = _num(self.cfg.get("card_w"), 63)
        pct = w / base_w * 100
        s = (f"{self.cols} x {self.rows} = {len(self.slots)} per sheet. Cards are {w:.2f} x {h:.2f} mm "
             f"on the page ({pct:.1f}% of {base_w:g} x {_num(self.cfg.get('card_h'), 88):g}).")
        if self.fit and abs(pct - 100) > 0.5:
            s += " Borderless printing enlarges the whole page slightly."
        return s


def corner_wedges(x, y, w, h, steps=8):
    """The four slivers outside a card's rounded corners (white in Scryfall JPGs,
    see-through in PNGs). Filling them makes neighbouring cards meet cleanly."""
    import math
    r = 0.05 * min(w, h)
    out = []
    for cx, cy, sx, sy in ((x, y, 1, 1), (x + w, y, -1, 1), (x, y + h, 1, -1), (x + w, y + h, -1, -1)):
        pts = [(cx, cy)]
        for i in range(steps + 1):
            t = math.pi / 2 * i / steps
            pts.append((cx + sx * r - sx * r * math.sin(t), cy + sy * r - sy * r * math.cos(t)))
        out.append(pts)
    return out


def sheet_ops(layout, cards, label=None):
    """Drawing commands for one sheet: ('rect'|'image'|'line'|'text', ...) in mm."""
    cfg = layout.cfg
    ops = []
    fill = cfg.get("corner_fill") or ""
    rot = bool(cfg.get("rotate_sideways", True))
    for slot, card in zip(layout.slots, cards):
        if card is None:
            continue
        x, y, w, h = slot
        if fill:                               # behind: covers PNG edge pixels that are half see-through
            ops.append(("rect", x - 0.1, y - 0.1, w + 0.2, h + 0.2, fill))   # 0.1 mm bleed: no paper between cards
        ops.append(("image", card.path, x, y, w, h, rot, card.name))
        if fill:
            ops += [("poly", pts, fill) for pts in corner_wedges(x, y, w, h)]
    width = max(0.05, _num(cfg.get("mark_width"), 0.1))
    color = cfg.get("mark_color") or "#000000"
    ops += [("line", a, b, c, d, width, color) for a, b, c, d in layout.cut_marks()]
    if label and cfg.get("label"):
        gy = layout.grid[1] + layout.grid[3]
        size = _num(cfg.get("label_size"), 7)
        cx, cy = layout.page_w / 2, gy + (layout.page_h - gy) / 2
        tw = len(label) * size * 0.52 * 25.4 / 72 + 2.0        # text width in mm, plus padding
        th = size * 1.3 * 25.4 / 72
        ops.append(("rect", cx - tw / 2, cy - th / 2, tw, th, "#ffffff"))   # cut marks pause behind the label
        ops.append(("text", cx, cy, size, cfg.get("label_color") or "#808080", label, "c"))
    return ops


def calibration_ops(page_w, page_h):
    """A ruler sheet: measure the lines, and Scrybe works out your printer's scale."""
    ops = []
    hl = 100.0 if page_w >= 130 else 50.0
    vl = 150.0 if page_h >= 250 else (100.0 if page_h >= 150 else 50.0)
    ink = "#000000"
    ops.append(("text", page_w / 2, 14, 11, ink, "Scrybe calibration sheet", "c"))
    ops.append(("text", page_w / 2, 20, 7.5, "#444444",
                "Print with the same paper and printer settings you use for cards.", "c"))
    # horizontal ruler
    x0, y = (page_w - hl) / 2, 38.0
    ops.append(("line", x0, y, x0 + hl, y, 0.25, ink))
    for i in range(int(hl) + 1):
        t = 5.0 if i % 10 == 0 else (3.5 if i % 5 == 0 else 2.0)
        ops.append(("line", x0 + i, y, x0 + i, y + t, 0.15, ink))
        if i % 10 == 0:
            ops.append(("text", x0 + i, y + 8.5, 6.5, ink, str(i // 10), "c"))
    ops.append(("text", page_w / 2, y - 4, 8, ink, f"Horizontal line: should measure {hl:g} mm (in cm)", "c"))
    # vertical ruler
    vx, vy0 = 22.0, 58.0
    ops.append(("line", vx, vy0, vx, vy0 + vl, 0.25, ink))
    for i in range(int(vl) + 1):
        t = 5.0 if i % 10 == 0 else (3.5 if i % 5 == 0 else 2.0)
        ops.append(("line", vx, vy0 + i, vx + t, vy0 + i, 0.15, ink))
        if i % 10 == 0:
            ops.append(("text", vx + 9, vy0 + i, 6.5, ink, str(i // 10), "c"))
    ops.append(("text", vx + 4, vy0 - 5, 8, ink, f"Vertical line: should measure {vl:g} mm", "l"))
    # true-size card outline
    cw, ch = 63.0, 88.0
    cx = max(vx + 30, (page_w - cw) / 2 + 12)
    cy = vy0 + 4
    if cx + cw < page_w - 2 and cy + ch < page_h - 30:
        ops.append(("rect_outline", cx, cy, cw, ch, 0.25, ink))
        ops.append(("text", cx + cw / 2, cy + ch / 2 - 3, 8, ink, "Card outline", "c"))
        ops.append(("text", cx + cw / 2, cy + ch / 2 + 3, 8, ink, "63 x 88 mm", "c"))
    ty = max(vy0 + vl, cy + ch) + 12
    for i, line in enumerate((
            "1. Measure both lines with a ruler.",
            "2. In Scrybe: Printing > Printer & output > Calibration, type what you measured.",
            "3. Press Apply. 'Exact size' cards then print at true 63 x 88 mm on this printer.")):
        if ty + i * 6 < page_h - 4:
            ops.append(("text", vx, ty + i * 6, 8, "#333333", line, "l"))
    return ops, hl, vl


# ---------- image files ----------

_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def _jpeg_info(data):
    i, adobe, n = 2, False, len(data)
    while i < n - 9:
        if data[i] != 0xFF:
            i += 1
            continue
        m = data[i + 1]
        if m == 0xFF:
            i += 1
            continue
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        seg = (data[i + 2] << 8) | data[i + 3]
        if m == 0xEE and data[i + 4:i + 9] == b"Adobe":
            adobe = True
        if m in _SOF:
            h = (data[i + 5] << 8) | data[i + 6]
            w = (data[i + 7] << 8) | data[i + 8]
            return w, h, data[i + 9], adobe
        i += 2 + seg
    raise ValueError("unreadable JPEG")


def image_size(path):
    try:
        with open(path, "rb") as f:
            head = f.read(32)
            if head[:8] == b"\x89PNG\r\n\x1a\n":
                return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
            if head[:2] == b"\xff\xd8":
                f.seek(0)
                w, h, _, _ = _jpeg_info(f.read())
                return w, h
    except (OSError, ValueError):
        pass
    return None


_MASKS = {}


def _masks(n):
    m = _MASKS.get(n)
    if m is None:
        m = _MASKS[n] = (int.from_bytes(b"\x7f" * n, "big"), int.from_bytes(b"\x80" * n, "big"))
    return m


def _add_lanes(a, b, n):
    """Byte-wise (a + b) mod 256 across whole rows held as big integers."""
    lo, hi = _masks(n)
    return ((a & lo) + (b & lo)) ^ ((a ^ b) & hi)


def decode_png(data):
    """Pure-Python PNG decoder -> (width, height, channels 1|3, pixels, alpha or None)."""
    import struct
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    i, idat, plte, trns = 8, [], None, None
    w = h = bd = ct = il = 0
    while i < len(data):
        n = struct.unpack(">I", data[i:i + 4])[0]
        t = data[i + 4:i + 8]
        d = data[i + 8:i + 8 + n]
        if t == b"IHDR":
            w, h, bd, ct, _, _, il = struct.unpack(">IIBBBBB", d)
        elif t == b"PLTE":
            plte = d
        elif t == b"tRNS":
            trns = d
        elif t == b"IDAT":
            idat.append(d)
        elif t == b"IEND":
            break
        i += 12 + n
    if il:
        raise ValueError("interlaced PNGs aren't supported - re-save it without interlacing")
    ch = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ct]
    bits = ch * bd
    bpp = max(1, bits // 8)
    stride = (w * bits + 7) // 8
    raw = zlib.decompress(b"".join(idat))
    out = bytearray(h * stride)
    prev = bytes(stride)
    prev_int = 0
    pos = 0
    for r in range(h):
        f = raw[pos]
        line = raw[pos + 1:pos + 1 + stride]
        pos += 1 + stride
        if f == 0:
            cur = line
        elif f == 2:
            cur = _add_lanes(int.from_bytes(line, "big"), prev_int, stride).to_bytes(stride, "big")
        elif f == 1:
            x = int.from_bytes(line, "big")
            shift = bpp
            while shift < stride:
                x = _add_lanes(x, x >> (8 * shift), stride)
                shift *= 2
            cur = x.to_bytes(stride, "big")
        else:
            c = bytearray(line)
            if f == 3:
                for k in range(stride):
                    left = c[k - bpp] if k >= bpp else 0
                    c[k] = (c[k] + ((left + prev[k]) >> 1)) & 255
            else:
                for k in range(stride):
                    a = c[k - bpp] if k >= bpp else 0
                    b = prev[k]
                    cc = prev[k - bpp] if k >= bpp else 0
                    p = a + b - cc
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - cc)
                    c[k] = (c[k] + (a if pa <= pb and pa <= pc else (b if pb <= pc else cc))) & 255
            cur = bytes(c)
        out[r * stride:(r + 1) * stride] = cur
        prev = cur
        prev_int = int.from_bytes(cur, "big")
    px = bytes(out)
    if bd == 16:
        px = px[0::2]
    elif bd < 8:                                   # 1/2/4-bit gray or palette
        per = 8 // bd
        mask = (1 << bd) - 1
        expanded = bytearray(w * h)
        for r in range(h):
            row = px[r * stride:(r + 1) * stride]
            for x in range(w):
                byte = row[x // per]
                expanded[r * w + x] = (byte >> (8 - bd * (x % per + 1))) & mask
        if ct == 0:
            scale = 255 // mask
            expanded = bytearray(v * scale for v in expanded)
        px = bytes(expanded)
    alpha = None
    if ct == 6:
        rgb = bytearray(w * h * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = px[0::4], px[1::4], px[2::4]
        alpha, px, n = px[3::4], bytes(rgb), 3
    elif ct == 4:
        alpha, px, n = px[1::2], px[0::2], 1
    elif ct == 3:
        pal = (plte or b"") + bytes(768)
        tabs = [bytes(pal[k + 3 * j] for j in range(256)) for k in range(3)]
        rgb = bytearray(w * h * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = (px.translate(t) for t in tabs)
        if trns:
            alpha = px.translate(bytes(trns[j] if j < len(trns) else 255 for j in range(256)))
        px, n = bytes(rgb), 3
    else:
        n = 1 if ct == 0 else 3
    if alpha is not None and alpha.count(255) == len(alpha):
        alpha = None
    return w, h, n, px, alpha


def _png_up(px, stride, h):
    """PNG 'Up' row filter (byte-wise row minus previous row): ~20% smaller PDFs."""
    lo, hi = _masks(stride)
    full = (1 << 8 * stride) - 1
    out = bytearray()
    prev = 0
    for r in range(h):
        x = int.from_bytes(px[r * stride:(r + 1) * stride], "big")
        d = (((x | hi) - (prev & lo)) ^ ((x ^ ~prev) & hi)) & full
        out += b"\x02" + d.to_bytes(stride, "big")
        prev = x
    return bytes(out)


def _rgb(color):
    c = (color or "#000000").lstrip("#")
    if len(c) == 3:
        c = "".join(x * 2 for x in c)
    try:
        return tuple(int(c[i:i + 2], 16) / 255 for i in (0, 2, 4))
    except ValueError:
        return 0.0, 0.0, 0.0


def _pdf_str(text):
    s = text.encode("cp1252", "replace").decode("latin-1")
    return "(" + s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ")"


class PdfWriter:
    """Minimal PDF 1.4 writer: JPEGs are embedded as-is, PNGs decoded in Python."""

    def __init__(self, path, title="Scrybe"):
        self.path = path
        self.title = title
        self.f = open(path + ".part", "wb")
        self.f.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        self.offsets = {}
        self.n = 3                        # 1 catalog, 2 page tree, 3 font
        self.pages = []
        self.images = {}

    def _new(self):
        self.n += 1
        return self.n

    def _obj(self, num, head, stream=None):
        self.offsets[num] = self.f.tell()
        self.f.write(f"{num} 0 obj\n".encode() + head)
        if stream is not None:
            self.f.write(b"\nstream\n" + stream + b"\nendstream")
        self.f.write(b"\nendobj\n")

    def _image(self, path):
        if path in self.images:
            return self.images[path]
        with open(path, "rb") as fh:
            data = fh.read()
        if data[:2] == b"\xff\xd8":
            w, h, nc, adobe = _jpeg_info(data)
            cs = {1: "/DeviceGray", 3: "/DeviceRGB", 4: "/DeviceCMYK"}.get(nc)
            if not cs:
                raise ValueError(f"{os.path.basename(path)}: unsupported JPEG colours")
            dec = " /Decode [1 0 1 0 1 0 1 0]" if nc == 4 and adobe else ""
            num = self._new()
            self._obj(num, (f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} /ColorSpace {cs} "
                            f"/BitsPerComponent 8 /Filter /DCTDecode{dec} /Length {len(data)} >>").encode(), data)
        elif data[:8] == b"\x89PNG\r\n\x1a\n":
            w, h, nc, px, alpha = decode_png(data)
            smask = ""
            if alpha is not None:
                z = zlib.compress(alpha, 6)
                sm = self._new()
                self._obj(sm, (f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} /ColorSpace "
                               f"/DeviceGray /BitsPerComponent 8 /Filter /FlateDecode /Length {len(z)} >>").encode(), z)
                smask = f" /SMask {sm} 0 R"
            z = zlib.compress(_png_up(px, w * nc, h), 6)
            cs = "/DeviceRGB" if nc == 3 else "/DeviceGray"
            num = self._new()
            self._obj(num, (f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} /ColorSpace {cs} "
                            f"/BitsPerComponent 8 /Filter /FlateDecode /DecodeParms << /Predictor 12 /Colors {nc} "
                            f"/BitsPerComponent 8 /Columns {w} >>{smask} /Length {len(z)} >>").encode(), z)
        else:
            raise ValueError(f"{os.path.basename(path)} isn't a JPG or PNG")
        self.images[path] = (f"Im{len(self.images) + 1}", num, w, h)
        return self.images[path]

    def add_page(self, page_w, page_h, ops):
        k = 72 / 25.4
        H = page_h * k
        out, used = [], {}
        for op in ops:
            kind = op[0]
            if kind == "rect":
                _, x, y, w, h, color = op
                r, g, b = _rgb(color)
                out.append(f"{r:.3f} {g:.3f} {b:.3f} rg {x * k:.3f} {H - (y + h) * k:.3f} {w * k:.3f} {h * k:.3f} re f")
            elif kind == "rect_outline":
                _, x, y, w, h, lw, color = op
                r, g, b = _rgb(color)
                out.append(f"{r:.3f} {g:.3f} {b:.3f} RG {lw * k:.3f} w {x * k:.3f} {H - (y + h) * k:.3f} "
                           f"{w * k:.3f} {h * k:.3f} re S")
            elif kind == "poly":
                _, pts, color = op
                r, g, b = _rgb(color)
                path = " ".join(f"{px * k:.3f} {H - py * k:.3f} {'m' if i == 0 else 'l'}" for i, (px, py) in enumerate(pts))
                out.append(f"{r:.3f} {g:.3f} {b:.3f} rg {path} h f")
            elif kind == "image":
                _, path, x, y, w, h, rot, _name = op
                name, num, iw, ih = self._image(path)
                used[name] = num
                X, Y, W, Hh = x * k, H - (y + h) * k, w * k, h * k
                if rot and (iw > ih) != (w > h):
                    m = f"0 {-Hh:.3f} {W:.3f} 0 {X:.3f} {Y + Hh:.3f}"
                else:
                    m = f"{W:.3f} 0 0 {Hh:.3f} {X:.3f} {Y:.3f}"
                out.append(f"q {m} cm /{name} Do Q")
            elif kind == "line":
                _, x1, y1, x2, y2, lw, color = op
                r, g, b = _rgb(color)
                out.append(f"{r:.3f} {g:.3f} {b:.3f} RG {lw * k:.3f} w 0 J {x1 * k:.3f} {H - y1 * k:.3f} m "
                           f"{x2 * k:.3f} {H - y2 * k:.3f} l S")
            elif kind == "text":
                _, x, y, size, color, text, anchor = op
                r, g, b = _rgb(color)
                tw = len(text) * size * 0.52
                tx = x * k - (tw / 2 if anchor == "c" else 0)
                ty = H - y * k - size * 0.35
                out.append(f"BT /F1 {size:.2f} Tf {r:.3f} {g:.3f} {b:.3f} rg {tx:.3f} {ty:.3f} Td {_pdf_str(text)} Tj ET")
        z = zlib.compress("\n".join(out).encode("latin-1", "replace"), 6)
        cnum = self._new()
        self._obj(cnum, f"<< /Length {len(z)} /Filter /FlateDecode >>".encode(), z)
        xo = " ".join(f"/{n} {num} 0 R" for n, num in used.items())
        pnum = self._new()
        self._obj(pnum, (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_w * k:.3f} {H:.3f}] "
                         f"/Resources << /Font << /F1 3 0 R >> /XObject << {xo} >> >> /Contents {cnum} 0 R >>").encode())
        self.pages.append(pnum)

    def close(self):
        self._obj(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        kids = " ".join(f"{p} 0 R" for p in self.pages)
        self._obj(2, f"<< /Type /Pages /Kids [{kids}] /Count {len(self.pages)} >>".encode())
        self._obj(3, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        info = self._new()
        self._obj(info, f"<< /Producer {_pdf_str(APP_NAME + ' ' + __version__)} /Title {_pdf_str(self.title)} >>".encode())
        xref = self.f.tell()
        self.f.write(f"xref\n0 {self.n + 1}\n0000000000 65535 f \n".encode())
        for i in range(1, self.n + 1):
            self.f.write(f"{self.offsets[i]:010d} 00000 n \n".encode())
        self.f.write(f"trailer\n<< /Size {self.n + 1} /Root 1 0 R /Info {info} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
        self.f.close()
        os.replace(self.path + ".part", self.path)

    def abort(self):
        try:
            self.f.close()
            os.remove(self.path + ".part")
        except OSError:
            pass


# ---------- Windows: printers, driver settings and drawing through GDI+ ----------

class WinPrint:
    """Talks to Windows' own printing system with ctypes - nothing to install."""
    _inst = None
    _lock = threading.RLock()

    @classmethod
    def get(cls):
        if not WIN:
            return None
        with cls._lock:
            if cls._inst is None:
                try:
                    cls._inst = cls()
                except Exception:
                    cls._inst = False
            return cls._inst or None

    def __init__(self):
        import ctypes as c
        from ctypes import wintypes as W
        self.c, self.W = c, W
        P, F, I, U, D = c.c_void_p, c.c_float, c.c_int, c.c_uint, W.DWORD
        gp, gdi, ws = c.WinDLL("gdiplus"), c.WinDLL("gdi32"), c.WinDLL("winspool.drv")

        def f(lib, name, res, *args):
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = res, list(args)
            return fn

        PP = c.POINTER(P)
        self.g = {
            "Startup": f(gp, "GdiplusStartup", I, c.POINTER(c.c_size_t), P, P),
            "Load": f(gp, "GdipLoadImageFromFile", I, c.c_wchar_p, PP),
            "Dispose": f(gp, "GdipDisposeImage", I, P),
            "W": f(gp, "GdipGetImageWidth", I, P, c.POINTER(U)),
            "H": f(gp, "GdipGetImageHeight", I, P, c.POINTER(U)),
            "Rotate": f(gp, "GdipImageRotateFlip", I, P, I),
            "FromHDC": f(gp, "GdipCreateFromHDC", I, P, PP),
            "DelG": f(gp, "GdipDeleteGraphics", I, P),
            "Unit": f(gp, "GdipSetPageUnit", I, P, I),
            "Interp": f(gp, "GdipSetInterpolationMode", I, P, I),
            "Smooth": f(gp, "GdipSetSmoothingMode", I, P, I),
            "PixOff": f(gp, "GdipSetPixelOffsetMode", I, P, I),
            "TextHint": f(gp, "GdipSetTextRenderingHint", I, P, I),
            "DrawImg": f(gp, "GdipDrawImageRect", I, P, P, F, F, F, F),
            "Pen": f(gp, "GdipCreatePen1", I, U, F, I, PP),
            "DelPen": f(gp, "GdipDeletePen", I, P),
            "Line": f(gp, "GdipDrawLine", I, P, P, F, F, F, F),
            "RectO": f(gp, "GdipDrawRectangle", I, P, P, F, F, F, F),
            "Fill": f(gp, "GdipCreateSolidFill", I, U, PP),
            "DelBrush": f(gp, "GdipDeleteBrush", I, P),
            "Rect": f(gp, "GdipFillRectangle", I, P, P, F, F, F, F),
            "Poly": f(gp, "GdipFillPolygon", I, P, P, P, I, I),
            "Bitmap": f(gp, "GdipCreateBitmapFromScan0", I, I, I, I, I, P, PP),
            "Res": f(gp, "GdipBitmapSetResolution", I, P, F, F),
            "ImgG": f(gp, "GdipGetImageGraphicsContext", I, P, PP),
            "Clear": f(gp, "GdipGraphicsClear", I, P, U),
            "Save": f(gp, "GdipSaveImageToFile", I, P, c.c_wchar_p, P, P),
            "Thumb": f(gp, "GdipGetImageThumbnail", I, P, U, U, PP, P, P),
            "Family": f(gp, "GdipCreateFontFamilyFromName", I, c.c_wchar_p, P, PP),
            "DelFamily": f(gp, "GdipDeleteFontFamily", I, P),
            "Font": f(gp, "GdipCreateFont", I, P, F, I, I, PP),
            "DelFont": f(gp, "GdipDeleteFont", I, P),
            "Format": f(gp, "GdipCreateStringFormat", I, I, c.c_ushort, PP),
            "DelFormat": f(gp, "GdipDeleteStringFormat", I, P),
            "Align": f(gp, "GdipSetStringFormatAlign", I, P, I),
            "LineAlign": f(gp, "GdipSetStringFormatLineAlign", I, P, I),
            "Text": f(gp, "GdipDrawString", I, P, c.c_wchar_p, I, P, P, P, P),
        }
        self.d = {
            "CreateDC": f(gdi, "CreateDCW", P, c.c_wchar_p, c.c_wchar_p, c.c_wchar_p, P),
            "DeleteDC": f(gdi, "DeleteDC", W.BOOL, P),
            "Caps": f(gdi, "GetDeviceCaps", I, P, I),
            "StartDoc": f(gdi, "StartDocW", I, P, P),
            "EndDoc": f(gdi, "EndDoc", I, P),
            "AbortDoc": f(gdi, "AbortDoc", I, P),
            "StartPage": f(gdi, "StartPage", I, P),
            "EndPage": f(gdi, "EndPage", I, P),
        }
        self.s = {
            "Open": f(ws, "OpenPrinterW", W.BOOL, c.c_wchar_p, c.POINTER(W.HANDLE), P),
            "Close": f(ws, "ClosePrinter", W.BOOL, W.HANDLE),
            "DocProps": f(ws, "DocumentPropertiesW", c.c_long, W.HWND, W.HANDLE, c.c_wchar_p, P, P, D),
            "DevCaps": f(ws, "DeviceCapabilitiesW", I, c.c_wchar_p, c.c_wchar_p, c.c_ushort, P, P),
            "Enum": f(ws, "EnumPrintersW", W.BOOL, D, c.c_wchar_p, D, P, D, c.POINTER(D), c.POINTER(D)),
            "Default": f(ws, "GetDefaultPrinterW", W.BOOL, c.c_wchar_p, c.POINTER(D)),
        }

        class StartupInput(c.Structure):
            _fields_ = [("v", c.c_uint32), ("cb", P), ("nobg", W.BOOL), ("nocodecs", W.BOOL)]

        class GUID(c.Structure):
            _fields_ = [("a", c.c_uint32), ("b", c.c_ushort), ("c", c.c_ushort), ("d", c.c_ubyte * 8)]

        class RectF(c.Structure):
            _fields_ = [("x", F), ("y", F), ("w", F), ("h", F)]

        class EncParam(c.Structure):
            _fields_ = [("guid", GUID), ("count", c.c_ulong), ("type", c.c_ulong), ("value", P)]

        class EncParams(c.Structure):
            _fields_ = [("count", c.c_uint), ("p", EncParam * 1)]

        class DocInfo(c.Structure):
            _fields_ = [("cb", c.c_int), ("name", c.c_wchar_p), ("out", c.c_wchar_p),
                        ("dtype", c.c_wchar_p), ("ftype", W.DWORD)]

        self.GUID, self.RectF, self.EncParams, self.DocInfo = GUID, RectF, EncParams, DocInfo
        self.token = c.c_size_t()
        si = StartupInput(1, None, False, False)
        self._ok(self.g["Startup"](c.byref(self.token), c.byref(si), None), "Starting GDI+")
        self.lock = threading.RLock()

    # ----- helpers -----
    @staticmethod
    def _ok(status, what):
        if status != 0:
            raise OSError(f"{what} failed (GDI+ status {status})")

    def _guid(self, text):
        import uuid
        u = uuid.UUID(text)
        g = self.GUID()
        g.a, g.b, g.c = u.fields[0], u.fields[1], u.fields[2]
        for i, b in enumerate(u.bytes[8:]):
            g.d[i] = b
        return g

    @staticmethod
    def _argb(color, alpha=255):
        r, g, b = (int(round(v * 255)) for v in _rgb(color))
        return (alpha << 24) | (r << 16) | (g << 8) | b

    # ----- printers -----
    def printers(self):
        c, W = self.c, self.W
        need, count = W.DWORD(), W.DWORD()
        flags = 2 | 4                         # local + network connections
        self.s["Enum"](flags, None, 4, None, 0, c.byref(need), c.byref(count))
        if not need.value:
            return []
        buf = c.create_string_buffer(need.value)
        if not self.s["Enum"](flags, None, 4, buf, need, c.byref(need), c.byref(count)):
            return []

        class PI4(c.Structure):
            _fields_ = [("name", c.c_wchar_p), ("server", c.c_wchar_p), ("attr", W.DWORD)]
        arr = c.cast(buf, c.POINTER(PI4))
        return [arr[i].name for i in range(count.value) if arr[i].name]

    def default_printer(self):
        c, W = self.c, self.W
        n = W.DWORD(0)
        self.s["Default"](None, c.byref(n))
        if not n.value:
            return ""
        buf = c.create_unicode_buffer(n.value)
        return buf.value if self.s["Default"](buf, c.byref(n)) else ""

    def _caps_names(self, printer, idx_names, idx_ids, id_type):
        c = self.c
        n = self.s["DevCaps"](printer, None, idx_names, None, None)
        if n <= 0 or n > 2000:
            return []
        names = c.create_unicode_buffer(64 * n)
        ids = (id_type * n)()
        self.s["DevCaps"](printer, None, idx_names, names, None)
        self.s["DevCaps"](printer, None, idx_ids, ids, None)
        raw = c.wstring_at(c.addressof(names), 64 * n)
        return [(int(ids[i]), raw[i * 64:(i + 1) * 64].split("\0", 1)[0].strip()) for i in range(n)]

    def papers(self, printer):
        return self._caps_names(printer, 16, 2, self.c.c_ushort)          # DC_PAPERNAMES / DC_PAPERS

    def media_types(self, printer):
        return self._caps_names(printer, 34, 35, self.W.DWORD)            # DC_MEDIATYPENAMES / TYPES

    def devmode(self, printer, saved=None, orientation=None, paper=0, media=0, prompt_hwnd=None):
        """Printer settings as DEVMODE bytes. With prompt_hwnd, shows the driver's own
        settings window and returns None if it was cancelled."""
        import struct
        c, W = self.c, self.W
        h = W.HANDLE()
        if not self.s["Open"](printer, c.byref(h), None):
            raise OSError(f"Couldn't open the printer \"{printer}\"")
        try:
            size = self.s["DocProps"](None, h, printer, None, None, 0)
            if size <= 0:
                raise OSError("The printer driver didn't return its settings")
            out = c.create_string_buffer(size)
            if saved and len(saved) == size:
                inbuf = c.create_string_buffer(saved, size)
            else:
                self.s["DocProps"](None, h, printer, out, None, 2)          # DM_OUT_BUFFER
                inbuf = c.create_string_buffer(out.raw, size)
            fields = struct.unpack_from("<I", inbuf, 72)[0]
            if orientation in ("portrait", "landscape"):
                struct.pack_into("<h", inbuf, 76, 1 if orientation == "portrait" else 2)
                fields |= 0x1
            if paper:
                struct.pack_into("<h", inbuf, 78, int(paper))
                fields = (fields | 0x2) & ~(0x4 | 0x8 | 0x10000)
            if media:
                struct.pack_into("<I", inbuf, 196, int(media))
                fields |= 0x2000000
            struct.pack_into("<I", inbuf, 72, fields)
            mode = 8 | 2 | (4 if prompt_hwnd is not None else 0)           # IN_BUFFER|OUT_BUFFER|IN_PROMPT
            r = self.s["DocProps"](prompt_hwnd or None, h, printer, out, inbuf, mode)
            if r < 0:
                raise OSError("The printer driver rejected the settings")
            if prompt_hwnd is not None and r == 2:                          # IDCANCEL
                return None
            return out.raw
        finally:
            self.s["Close"](h)

    def page_info(self, printer, devmode):
        """(page_w, page_h, offset_x, offset_y) in mm, as the driver reports them."""
        c = self.c
        buf = c.create_string_buffer(devmode, len(devmode)) if devmode else None
        hdc = self.d["CreateDC"]("WINSPOOL", printer, None, buf)
        if not hdc:
            raise OSError(f"Couldn't open the printer \"{printer}\"")
        try:
            cap = lambda i: self.d["Caps"](hdc, i)
            dx, dy = cap(88) or 300, cap(90) or 300
            return (cap(110) / dx * 25.4, cap(111) / dy * 25.4, cap(112) / dx * 25.4, cap(113) / dy * 25.4)
        finally:
            self.d["DeleteDC"](hdc)

    # ----- drawing -----
    def _setup(self, g):
        self.g["Unit"](g, 6)            # millimetres
        self.g["Interp"](g, 7)          # high-quality bicubic
        self.g["PixOff"](g, 2)          # high quality
        self.g["Smooth"](g, 4)          # anti-alias
        self.g["TextHint"](g, 4)        # anti-alias text

    def draw(self, g, ops, ox=0.0, oy=0.0):
        c = self.c
        P = c.c_void_p
        for op in ops:
            kind = op[0]
            if kind == "rect":
                _, x, y, w, h, color = op
                br = P()
                self.g["Fill"](self._argb(color), c.byref(br))
                self.g["Rect"](g, br, x - ox, y - oy, w, h)
                self.g["DelBrush"](br)
            elif kind == "image":
                _, path, x, y, w, h, rot, _name = op
                img = P()
                self._ok(self.g["Load"](path, c.byref(img)), f"Loading {os.path.basename(path)}")
                try:
                    iw, ih = c.c_uint(), c.c_uint()
                    self.g["W"](img, c.byref(iw))
                    self.g["H"](img, c.byref(ih))
                    if rot and (iw.value > ih.value) != (w > h):
                        self.g["Rotate"](img, 1)                    # 90 degrees clockwise
                    self._ok(self.g["DrawImg"](g, img, x - ox, y - oy, w, h), "Drawing a card")
                finally:
                    self.g["Dispose"](img)
            elif kind == "poly":
                _, pts, color = op
                arr = (c.c_float * (2 * len(pts)))(*[v for px, py in pts for v in (px - ox, py - oy)])
                br = P()
                self.g["Fill"](self._argb(color), c.byref(br))
                self.g["Poly"](g, br, arr, len(pts), 0)
                self.g["DelBrush"](br)
            elif kind in ("line", "rect_outline"):
                lw, color = op[-2], op[-1]
                pen = P()
                self.g["Pen"](self._argb(color), lw, 0, c.byref(pen))
                if kind == "line":
                    _, x1, y1, x2, y2 = op[:5]
                    self.g["Line"](g, pen, x1 - ox, y1 - oy, x2 - ox, y2 - oy)
                else:
                    _, x, y, w, h = op[:5]
                    self.g["RectO"](g, pen, x - ox, y - oy, w, h)
                self.g["DelPen"](pen)
            elif kind == "text":
                _, x, y, size, color, text, anchor = op
                fam, font, fmt, br = P(), P(), P(), P()
                if self.g["Family"]("Arial", None, c.byref(fam)) != 0:
                    continue
                self.g["Font"](fam, size, 0, 3, c.byref(font))         # UnitPoint
                self.g["Format"](0, 0, c.byref(fmt))
                self.g["Align"](fmt, 1 if anchor == "c" else 0)
                self.g["LineAlign"](fmt, 1)
                self.g["Fill"](self._argb(color), c.byref(br))
                left = x - ox - (150 if anchor == "c" else 0)
                rect = self.RectF(left, y - oy - 10, 300, 20)
                self.g["Text"](g, text, len(text), font, c.byref(rect), fmt, br)
                for fn, obj in (("DelBrush", br), ("DelFormat", fmt), ("DelFont", font), ("DelFamily", fam)):
                    self.g[fn](obj)

    def print_pages(self, printer, devmode, pages, title, output=None):
        """pages: list of (ops). One print job; returns when the spooler has it.
        output: optional file path (print-to-file, used by the Windows self-test)."""
        c = self.c
        with self.lock:
            buf = c.create_string_buffer(devmode, len(devmode)) if devmode else None
            hdc = self.d["CreateDC"]("WINSPOOL", printer, None, buf)
            if not hdc:
                raise OSError(f"Couldn't open the printer \"{printer}\"")
            try:
                dx, dy = self.d["Caps"](hdc, 88) or 300, self.d["Caps"](hdc, 90) or 300
                ox, oy = self.d["Caps"](hdc, 112) / dx * 25.4, self.d["Caps"](hdc, 113) / dy * 25.4
                di = self.DocInfo(c.sizeof(self.DocInfo), title[:120], output, None, 0)
                if self.d["StartDoc"](hdc, c.byref(di)) <= 0:
                    raise OSError("The printer refused the job (is it paused or offline?)")
                try:
                    for ops in pages:
                        if self.d["StartPage"](hdc) <= 0:
                            raise OSError("The printer refused a page")
                        g = c.c_void_p()
                        self._ok(self.g["FromHDC"](hdc, c.byref(g)), "Preparing the page")
                        try:
                            self._setup(g)
                            self.draw(g, ops, ox, oy)
                        finally:
                            self.g["DelG"](g)
                        if self.d["EndPage"](hdc) <= 0:
                            raise OSError("The printer refused a page")
                    self.d["EndDoc"](hdc)
                except Exception:
                    self.d["AbortDoc"](hdc)
                    raise
            finally:
                self.d["DeleteDC"](hdc)

    def save_page_image(self, ops, page_w, page_h, dpi, path, fmt="png", quality=95):
        c = self.c
        with self.lock:
            wpx, hpx = int(round(page_w / 25.4 * dpi)), int(round(page_h / 25.4 * dpi))
            bmp, g = c.c_void_p(), c.c_void_p()
            self._ok(self.g["Bitmap"](wpx, hpx, 0, 0x21808, None, c.byref(bmp)), "Creating the sheet image")
            try:
                self.g["Res"](bmp, float(dpi), float(dpi))
                self._ok(self.g["ImgG"](bmp, c.byref(g)), "Preparing the sheet image")
                try:
                    self.g["Clear"](g, 0xFFFFFFFF)
                    self._setup(g)
                    self.draw(g, ops)
                finally:
                    self.g["DelG"](g)
                self._save(bmp, path, fmt, quality)
            finally:
                self.g["Dispose"](bmp)

    def _save(self, img, path, fmt, quality=95):
        c = self.c
        if fmt == "jpg":
            clsid = self._guid("557cf401-1a04-11d3-9a73-0000f81ef32e")
            params = self.EncParams()
            params.count = 1
            q = c.c_ulong(int(quality))
            params.p[0].guid = self._guid("1d5be4b5-fa4a-452d-9cdd-5db35105e7eb")
            params.p[0].count, params.p[0].type = 1, 4
            params.p[0].value = c.cast(c.byref(q), c.c_void_p)
            self._ok(self.g["Save"](img, path, c.byref(clsid), c.byref(params)), "Saving the image")
        else:
            clsid = self._guid("557cf406-1a04-11d3-9a73-0000f81ef32e")
            self._ok(self.g["Save"](img, path, c.byref(clsid), None), "Saving the image")

    def thumbnail(self, src, max_w, max_h, dest, rotate=False):
        c = self.c
        with self.lock:
            img, th = c.c_void_p(), c.c_void_p()
            self._ok(self.g["Load"](src, c.byref(img)), "Loading a card")
            try:
                if rotate:
                    self.g["Rotate"](img, 1)
                iw, ih = c.c_uint(), c.c_uint()
                self.g["W"](img, c.byref(iw))
                self.g["H"](img, c.byref(ih))
                s = min(max_w / max(1, iw.value), max_h / max(1, ih.value))
                tw, tht = max(1, int(iw.value * s)), max(1, int(ih.value * s))
                self._ok(self.g["Thumb"](img, tw, tht, c.byref(th), None, None), "Making a preview")
                try:
                    self._save(th, dest, "png")
                finally:
                    self.g["Dispose"](th)
            finally:
                self.g["Dispose"](img)
        return dest


# ---------- Linux / macOS: printing through CUPS, images through poppler / ImageMagick ----------

class CupsPrint:
    """Printing on Linux (and macOS) through the system's CUPS commands: lp, lpstat, lpoptions."""
    _inst = None

    @classmethod
    def get(cls):
        if WIN or not shutil.which("lp"):
            return None
        if cls._inst is None:
            cls._inst = cls()
        return cls._inst

    @staticmethod
    def _run(args, timeout=20):
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as e:
            return 1, "", str(e)
        return r.returncode, r.stdout, r.stderr

    def printers(self):
        rc, out, _ = self._run(["lpstat", "-e"])
        names = [ln.strip() for ln in out.splitlines() if ln.strip()] if rc == 0 else []
        if not names:
            rc, out, _ = self._run(["lpstat", "-p"])
            names = [ln.split()[1] for ln in out.splitlines() if ln.startswith("printer ") and len(ln.split()) > 1]
        return names

    def default_printer(self):
        rc, out, _ = self._run(["lpstat", "-d"])
        m = re.search(r":\s*(\S+)\s*$", out.strip())
        return m.group(1) if (rc == 0 and m and "no system default" not in out.lower()) else ""

    def options(self, printer):
        rc, out, _ = self._run(["lpoptions", "-p", printer, "-l"])
        opts = {}
        for line in out.splitlines():
            if ":" not in line:
                continue
            key, rest = line.split(":", 1)
            key, _, label = key.partition("/")
            choices = rest.split()
            opts[key.strip()] = (label.strip() or key.strip(), [c.lstrip("*") for c in choices])
        return opts

    def _choices(self, printer, keys):
        o = self.options(printer)
        for k in keys:
            if k in o:
                return [(f"{k}={c}", c) for c in o[k][1]]
        return []

    def papers(self, printer):
        return self._choices(printer, ("PageSize", "media"))

    def media_types(self, printer):
        return self._choices(printer, ("MediaType", "media-type"))

    def print_pages(self, printer, pages, page_w, page_h, title, paper="", media="", extra=""):
        fd, tmp = tempfile.mkstemp(suffix=".pdf", prefix="scrybe_")
        os.close(fd)
        try:
            pdf = PdfWriter(tmp, title)
            for ops in pages:
                pdf.add_page(page_w, page_h, ops)
            pdf.close()
            args = ["lp", "-d", printer, "-t", title[:100], "-o", "print-scaling=none"]
            for opt in (paper, media):
                if opt:
                    args += ["-o", opt]
            args += shlex.split(extra or "") + [tmp]
            rc, out, err = self._run(args, 120)
            if rc != 0:
                raise OSError((err or out).strip() or "the lp command failed")
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass


def magick_tool():
    return None if WIN else (shutil.which("magick") or shutil.which("convert"))


def magick_thumbnail(src, max_w, max_h, dest, rotate=False):
    tool = magick_tool()
    if not tool:
        raise OSError("ImageMagick isn't installed")
    args = [tool, src] + (["-rotate", "90"] if rotate else []) + ["-thumbnail", f"{max_w}x{max_h}", dest]
    r = subprocess.run(args, capture_output=True, timeout=30)
    if r.returncode != 0 or not os.path.exists(dest):
        raise OSError("ImageMagick couldn't make a preview")
    return dest


def pdf_sheet_images(pages, page_w, page_h, dpi, folder, title, fmt):
    """Linux/macOS: render sheets to PNG/JPG through poppler's pdftoppm."""
    tool = shutil.which("pdftoppm")
    if not tool:
        raise OSError("pdftoppm (poppler-utils) isn't installed")
    work = tempfile.mkdtemp(prefix="scrybe_sheets_")
    try:
        pdf_path = os.path.join(work, "sheets.pdf")
        pdf = PdfWriter(pdf_path, title)
        for ops in pages:
            pdf.add_page(page_w, page_h, ops)
        pdf.close()
        args = [tool, "-r", str(dpi)] + (["-jpeg", "-jpegopt", "quality=95"] if fmt == "jpg" else ["-png"])
        r = subprocess.run(args + [pdf_path, os.path.join(work, "s")], capture_output=True, timeout=600)
        if r.returncode != 0:
            raise OSError(r.stderr.decode("utf-8", "replace").strip() or "pdftoppm failed")
        outs = sorted(f for f in os.listdir(work) if f.startswith("s-"))
        for i, f in enumerate(outs, 1):
            shutil.move(os.path.join(work, f), os.path.join(folder, f"{safe_filename(title)} - sheet {i:02d}.{fmt}"))
        return len(outs)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------- basic lands for filling the last sheet ----------

BASIC_TYPES = ("Plains", "Island", "Swamp", "Mountain", "Forest", "Wastes")
BASIC_RE = re.compile(r"^(?:Snow-Covered )?(Plains|Island|Swamp|Mountain|Forest|Wastes)\b", re.I)


def basics_dir(mode, quality):
    return os.path.join(app_data_dir(), "basics", f"{_mode(mode)}-{quality}")


def find_basics_pack(mode, quality):
    """{basic type: [image paths]} from the downloaded pack that best matches."""
    root = os.path.join(app_data_dir(), "basics")
    first = basics_dir(mode, quality)
    others = sorted(os.path.join(root, d) for d in os.listdir(root)) if os.path.isdir(root) else []
    for folder in [first] + [o for o in others if o != first]:
        try:
            with open(os.path.join(folder, "pack.json"), encoding="utf-8") as f:
                pack = json.load(f)
        except (OSError, ValueError):
            continue
        found = {t: [os.path.join(folder, n) for n in names if os.path.exists(os.path.join(folder, n))]
                 for t, names in pack.items()}
        found = {t: v for t, v in found.items() if v}
        if found:
            return found
    return {}


# ===========================================================================
# Deck sources - Adromedary's Collection, My Decks, EDHREC, Archidekt, MTGGoldfish, MTGTop8, links and paste
# ===========================================================================

WEB_UA = f"AdromedarysScrybe/{__version__} (MTG deck browser)"
WUBRG = "WUBRG"
_web_lock = threading.Lock()
_web_last = {}
WEB_INTERVAL = {"www.mtggoldfish.com": 1.0, "www.mtgtop8.com": 1.0, "archidekt.com": 0.35,
                "json.edhrec.com": 0.25, "api2.moxfield.com": 1.0}


def resource_dir(name):
    """Folder shipped next to the app (or inside the .exe)."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def my_decks_dir():
    path = os.path.join(app_data_dir(), "My Decks")
    os.makedirs(path, exist_ok=True)
    return path


def web_get(url, ttl=6 * 3600, binary=False):
    """GET with a polite per-site delay and a disk cache (default 6 hours)."""
    cache_dir = os.path.join(app_data_dir(), "webcache")
    os.makedirs(cache_dir, exist_ok=True)
    cpath = os.path.join(cache_dir, hashlib.sha1(url.encode()).hexdigest()[:24])
    if ttl and os.path.exists(cpath) and time.time() - os.path.getmtime(cpath) < ttl:
        with open(cpath, "rb") as f:
            data = f.read()
        return data if binary else data.decode("utf-8", "replace")
    host = urllib.parse.urlparse(url).netloc
    with _web_lock:
        wait = WEB_INTERVAL.get(host, 0.5) - (time.monotonic() - _web_last.get(host, 0))
        if wait > 0:
            time.sleep(wait)
        _web_last[host] = time.monotonic()
    req = urllib.request.Request(url, headers={"User-Agent": WEB_UA, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            data = resp.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise NotFound(url)
        if e.code in (401, 403, 429, 503):
            raise NetError(f"{host} refused automated access (HTTP {e.code})", retryable=False)
        raise NetError(f"HTTP {e.code} from {host}", retryable=e.code >= 500)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, http.client.HTTPException) as e:
        raise NetError(f"couldn't reach {host}: {_describe(e)}", retryable=True)
    if ttl:
        try:
            with open(cpath, "wb") as f:
                f.write(data)
        except OSError:
            pass
    return data if binary else data.decode("utf-8", "replace")


def web_json(url, ttl=6 * 3600):
    return json.loads(web_get(url, ttl))


def _strip_tags(s):
    import html
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def colors_sorted(cs):
    return "".join(c for c in WUBRG if c in (cs or "").upper())


def colors_match(deck_colors, wanted, mode):
    """mode: 'exact' | 'includes' | 'atmost'. 'C' in wanted means colourless."""
    d = set(colors_sorted(deck_colors))
    w = set(colors_sorted(wanted))
    if not wanted:
        return True
    if "C" in (wanted or "").upper() and not w:
        return not d
    if mode == "includes":
        return w <= d
    if mode == "atmost":
        return d <= w
    return d == w


class DeckRow:
    """One search result."""

    def __init__(self, source, title, detail="", fmt="", colors="", key=None, url="", meta=None):
        self.source, self.title, self.detail, self.fmt = source, title, detail, fmt
        self.colors, self.key, self.url, self.meta = colors, key, url, meta or {}


class DeckList:
    def __init__(self, title, text, source="", fmt="", url="", description="", commander="", colors=""):
        self.title, self.text, self.source, self.fmt, self.url = title, text, source, fmt, url
        self.description, self.commander, self.colors = description, commander, colors


def _sections_text(groups):
    """groups: OrderedDict(section -> [(qty, name)]) -> decklist text Scrybe can read."""
    out = []
    for sec, cards in groups.items():
        if cards:
            out.append(sec)
            out += [f"{q} {n}" for q, n in cards]
            out.append("")
    return "\n".join(out).strip() + "\n"


# ---------- Adromedary's Collection (shipped with Scrybe) and My Decks (your saved ones) ----------

COLLECTION = "Adromedary's Collection"
LOCAL_SOURCES = (COLLECTION, "My Decks")

DECK_NAME_RE = re.compile(r"^(\d)([WUBRGC]{1,5})\s*-?\s*(.+?)\s*(?:\((.+)\))?\s*$")


def read_my_deck(path, builtin):
    text = read_text_file(path)
    stem = os.path.splitext(os.path.basename(path))[0]
    m = DECK_NAME_RE.match(stem)
    colors, title, commander = "", stem, ""
    if m:
        colors, title, commander = m.group(2), m.group(3).strip(), (m.group(4) or "").strip()
    desc = []
    for line in text.splitlines():
        if line.strip().startswith("//") and _header_section(line) is None:
            desc.append(line.strip().lstrip("/").strip())
        elif line.strip():
            break
    entries = parse_decklist(text)
    cmd = [e.name for e in entries if e.section == "commander"]
    commander = commander or (cmd[0] if cmd else "")
    total = sum(e.qty for e in entries if e.section in ("main", "commander"))
    fmt = "Commander" if cmd or commander else ("Cube" if total >= 180 or "cube" in stem.lower() else "Constructed")
    return DeckRow(COLLECTION if builtin else "My Decks", title, commander or f"{total} cards", fmt, colors_sorted(colors) or
                   ("C" if colors == "C" else ""), key=path,
                   meta={"builtin": builtin, "text": text, "desc": "\n".join(desc), "commander": commander,
                         "total": total, "colors_raw": colors})


def my_decks(which=None):
    """Decks on this computer: which = True (Adromedary's Collection), False (My Decks) or None (both)."""
    rows = []
    for folder, builtin in ((resource_dir("decks"), True), (my_decks_dir(), False)):
        if which is not None and which != builtin:
            continue
        if not os.path.isdir(folder):
            continue
        for fn in sorted(os.listdir(folder), key=str.lower):
            if fn.lower().endswith((".txt", ".dek", ".dck")):
                try:
                    rows.append(read_my_deck(os.path.join(folder, fn), builtin))
                except (OSError, ValueError):
                    continue
    return rows


def save_my_deck(dl, colors=""):
    n = len(colors_sorted(colors))
    prefix = f"{n}{colors_sorted(colors) or 'C'} - " if (colors or dl.commander) else ""
    name = prefix + dl.title + (f" ({dl.commander})" if dl.commander else "")
    path = os.path.join(my_decks_dir(), safe_filename(name)[:150] + ".txt")
    head = "".join(f"// {ln}\n" for ln in (dl.description or "").splitlines() if ln.strip())
    src = f"// Source: {dl.source} {dl.url}".rstrip() + "\n" if dl.source else ""
    with open(path, "w", encoding="utf-8") as f:
        f.write(head + src + ("\n" if head or src else "") + dl.text)
    return path


# ---------- EDHREC ----------

EDHREC_COLOR_SLUGS = OrderedDict([
    ("W", "mono-white"), ("U", "mono-blue"), ("B", "mono-black"), ("R", "mono-red"), ("G", "mono-green"),
    ("C", "colorless"), ("WU", "azorius"), ("UB", "dimir"), ("BR", "rakdos"), ("RG", "gruul"), ("WG", "selesnya"),
    ("WB", "orzhov"), ("UR", "izzet"), ("BG", "golgari"), ("WR", "boros"), ("UG", "simic"), ("WUB", "esper"),
    ("UBR", "grixis"), ("BRG", "jund"), ("WRG", "naya"), ("WUG", "bant"), ("WBG", "abzan"), ("WUR", "jeskai"),
    ("UBG", "sultai"), ("WBR", "mardu"), ("URG", "temur"), ("WUBR", "yore-tiller"), ("UBRG", "glint-eye"),
    ("WBRG", "dune-brood"), ("WURG", "ink-treader"), ("WUBG", "witch-maw"), ("WUBRG", "five-color"),
])
EDHREC_VARIANTS = OrderedDict([("", "Average deck"), ("budget", "Budget"), ("expensive", "Expensive")])


def edhrec_slug(name):
    s = unicodedata.normalize("NFKD", name.split("//")[0]).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9\s-]", "", s)
    return re.sub(r"[\s-]+", "-", s).strip("-")


def edhrec_top(period="week", colors=""):
    if colors:
        slug = EDHREC_COLOR_SLUGS.get(colors_sorted(colors) or ("C" if "C" in colors.upper() else ""))
        if not slug:
            raise ValueError("EDHREC has no page for that colour combination.")
        url = f"https://json.edhrec.com/pages/commanders/{slug}.json"
    else:
        url = f"https://json.edhrec.com/pages/commanders/{period}.json"
    d = web_json(url, ttl=12 * 3600)
    lists = ((d.get("container") or {}).get("json_dict") or {}).get("cardlists") or []
    rows = []
    for cl in lists:
        for cv in cl.get("cardviews") or []:
            n = cv.get("num_decks") or cv.get("inclusion") or 0
            rows.append(DeckRow("EDHREC", cv.get("name", "?"), f"{n:,} decks on EDHREC" if n else "",
                                "Commander", "", key=(cv.get("sanitized") or edhrec_slug(cv.get("name", ""))),
                                url="https://edhrec.com" + (cv.get("url") or "")))
    return rows


def edhrec_commander_rows(names, variant="", theme=""):
    rows = []
    for name in names:
        slug = edhrec_slug(name)
        label = EDHREC_VARIANTS.get(variant, "Average deck") + (f" - {theme.title()}" if theme else "")
        rows.append(DeckRow("EDHREC", name, label, "Commander", "", key=slug,
                            url=f"https://edhrec.com/average-decks/{slug}" + (f"/{variant or edhrec_slug(theme)}"
                                                                            if (variant or theme) else ""),
                            meta={"variant": variant, "theme": edhrec_slug(theme) if theme else ""}))
    return rows


def edhrec_themes(slug):
    d = web_json(f"https://json.edhrec.com/pages/commanders/{slug}.json", ttl=24 * 3600)
    return [(t.get("value"), t.get("slug"), t.get("count")) for t in (d.get("panels") or {}).get("taglinks") or []]


def edhrec_fetch(row):
    slug = row.key
    sub = row.meta.get("theme") or row.meta.get("variant") or ""
    url = f"https://json.edhrec.com/pages/average-decks/{slug}" + (f"/{sub}" if sub else "") + ".json"
    d = web_json(url, ttl=24 * 3600)
    deck = d.get("deck") or {}
    groups = OrderedDict([("Commander", [(1, n) for n in deck.get("commander") or []])])
    main = []
    for _type, cards in (deck.get("cards") or {}).items():
        main += [(q, n) for n, q in cards]
    groups["Deck"] = main
    cmd = ", ".join(deck.get("commander") or []) or row.title
    return DeckList(d.get("header") or f"Average deck for {cmd}", _sections_text(groups), "EDHREC", "Commander",
                    row.url, (d.get("description") or "").strip()[:400], cmd)


# ---------- Archidekt ----------

ARCHIDEKT_FORMATS = OrderedDict([
    ("", "Any format"), ("3", "Commander"), ("1", "Standard"), ("15", "Pioneer"), ("2", "Modern"), ("4", "Legacy"),
    ("5", "Vintage"), ("6", "Pauper"), ("13", "Brawl"), ("14", "Oathbreaker"), ("17", "Pauper EDH"),
    ("22", "Premodern"), ("24", "Timeless"), ("16", "Historic"), ("7", "Custom / cube"),
])
ARCHIDEKT_SORTS = OrderedDict([("-viewCount", "Most viewed"), ("-createdAt", "Newest"), ("-updatedAt", "Recently updated")])


def archidekt_search(text="", fmt="", colors="", color_mode="exact", bracket="", sort="-viewCount", page=1):
    q = {"pageSize": 50, "orderBy": sort or "-viewCount", "page": page}
    if text:
        q["name"] = text
    if fmt:
        q["deckFormat"] = fmt
    cs = colors_sorted(colors)
    names = {"W": "White", "U": "Blue", "B": "Black", "R": "Red", "G": "Green"}
    if cs:
        q["colors"] = ",".join(names[c] for c in cs)
        q["andColors"] = "true"
    if bracket:
        q["edhBracket"] = bracket
    d = web_json("https://archidekt.com/api/decks/v3/?" + urllib.parse.urlencode(q), ttl=3 * 3600)
    rows = []
    fmt_names = {v: k for k, v in ARCHIDEKT_FORMATS.items()}
    for r in d.get("results") or []:
        dc = "".join(c for c, n in (r.get("colors") or {}).items() if n)
        if (cs or "C" in colors.upper()) and not colors_match(dc, colors, color_mode):
            continue
        fmtname = next((lab for k, lab in ARCHIDEKT_FORMATS.items() if k == str(r.get("deckFormat"))), "")
        owner = (r.get("owner") or {}).get("username") or "?"
        bits = [f"by {owner}", f"{r.get('viewCount', 0):,} views"]
        if r.get("edhBracket"):
            bits.append(f"bracket {r['edhBracket']}")
        rows.append(DeckRow("Archidekt", r.get("name") or "?", " · ".join(bits), fmtname, colors_sorted(dc),
                            key=r.get("id"), url=f"https://archidekt.com/decks/{r.get('id')}",
                            meta={"updated": (r.get("updatedAt") or "")[:10]}))
    del fmt_names
    return rows, bool(d.get("next"))


def archidekt_fetch(row, keep_printings=False):
    name, pinned, plain = fetch_archidekt(f"https://archidekt.com/decks/{row.key}/")
    cmd = ""
    m = re.search(r"^Commander\n((?:\d+ .+\n)+)", plain, re.M)
    if m:
        cmd = ", ".join(re.sub(r"^\d+\s+", "", ln) for ln in m.group(1).strip().splitlines())
    return DeckList(name, pinned if keep_printings else plain, "Archidekt", row.fmt, row.url, "", cmd, row.colors)


# ---------- MTGGoldfish ----------

GOLDFISH_FORMATS = OrderedDict([("standard", "Standard"), ("pioneer", "Pioneer"), ("modern", "Modern"),
                                ("legacy", "Legacy"), ("vintage", "Vintage"), ("pauper", "Pauper"),
                                ("timeless", "Timeless"), ("historic", "Historic"), ("explorer", "Explorer"),
                                ("alchemy", "Alchemy"), ("premodern", "Premodern")])


def goldfish_meta(fmt="modern"):
    import html as _h
    page = web_get(f"https://www.mtggoldfish.com/metagame/{fmt}/full", ttl=6 * 3600)
    rows = []
    for tile in page.split("<div class='archetype-tile' id=")[1:]:
        link = re.search(r"href=\"(/archetype/[^\"#]+)", tile)
        if not link:
            continue
        title = re.search(r"<span class='deck-price-paper'>\s*<a [^>]*>([^<]+)</a>", tile) or \
            re.search(r"href=\"/archetype/[^\"]+\">([^<]+)</a>", tile)
        meta = re.search(r"metagame-percentage.*?archetype-tile-statistic-value'>\s*([\d.]+%)\s*"
                         r"(?:<span[^>]*>\s*\((\d+)\)\s*</span>)?", tile, re.S)
        price = re.search(r"deck-price-paper'>.*?statistic-value'>\s*([^<]+?)\s*</div>", tile, re.S)
        colors = colors_sorted("".join(c.upper() for c in re.findall(r"ms-([wubrg])\b", tile)))
        keys = [_strip_tags(k) for k in re.findall(r"<li>(.*?)</li>", tile)][:3]
        bits = []
        if meta:
            bits.append(f"{meta.group(1)} of the meta" + (f" ({meta.group(2)} decks)" if meta.group(2) else ""))
        if price:
            bits.append(price.group(1).replace(" ", ""))
        rows.append(DeckRow("MTGGoldfish", _h.unescape(title.group(1)).strip() if title else link.group(1),
                            " · ".join(bits), GOLDFISH_FORMATS.get(fmt, fmt), colors,
                            key=link.group(1), url="https://www.mtggoldfish.com" + link.group(1),
                            meta={"key_cards": keys}))
    if not rows:
        raise NetError("MTGGoldfish's page layout has changed - Scrybe couldn't read it.")
    return rows


def goldfish_fetch(row):
    import html as _h
    page = web_get(row.url, ttl=24 * 3600)
    m = re.search(r'id="deck_input_deck" value="([^"]*)"', page)
    if not m:
        raise NetError("MTGGoldfish's deck page has changed - Scrybe couldn't read the list.")
    text = _h.unescape(m.group(1)).replace("\r", "")
    text = re.sub(r"(?mi)^sideboard\s*$", "Sideboard", text)
    head = re.search(r"<h1[^>]*class=.title.[^>]*>(.*?)</h1>", page, re.S)
    who = _strip_tags(head.group(1)) if head else ""
    return DeckList(row.title, "Deck\n" + text.strip() + "\n", "MTGGoldfish", row.fmt, row.url,
                    f"{row.title} - {row.detail}" + (f"\nThis list: {who}" if who else ""), "", row.colors)


# ---------- MTGTop8 ----------

TOP8_FORMATS = OrderedDict([("ST", "Standard"), ("PI", "Pioneer"), ("MO", "Modern"), ("LE", "Legacy"),
                            ("VI", "Vintage"), ("PAU", "Pauper"), ("cEDH", "Competitive EDH"),
                            ("EDH", "Duel Commander"), ("PREM", "Premodern")])


def top8_events(fmt="MO", count=3):
    import html as _h
    page = web_get(f"https://www.mtgtop8.com/format?f={fmt}", ttl=3 * 3600)
    events = []
    for m in re.finditer(r"<a href=event\?e=(\d+)&f=" + re.escape(fmt) + r">([^<]+)</a>(.{0,400}?)class=S12>([^<]*)</td>",
                         page, re.S):
        if m.group(1) not in [e[0] for e in events]:
            events.append((m.group(1), _h.unescape(m.group(2)).strip(), m.group(4).strip()))
    return events[:max(1, count)]


def top8_decks(fmt="MO", count=3):
    import html as _h
    rows = []
    for eid, ename, date in top8_events(fmt, count):
        page = web_get(f"https://www.mtgtop8.com/event?e={eid}&f={fmt}", ttl=24 * 3600)
        seen = set()
        first = re.search(r"<div class=event_title>#(\d+)\s+([^<]+?)\s*-\s*<a class=player_big[^>]*>([^<]+)</a>", page)
        first_d = re.search(r"[?&]d=(\d+)&f=" + re.escape(fmt), page)
        if first and first_d:
            seen.add(first_d.group(1))
            rows.append(DeckRow("MTGTop8", f"#{first.group(1)} {_h.unescape(first.group(2))}",
                                f"{_h.unescape(first.group(3))} · {ename} · {date}", TOP8_FORMATS.get(fmt, fmt),
                                "", key=(first_d.group(1), fmt),
                                url=f"https://www.mtgtop8.com/event?e={eid}&d={first_d.group(1)}&f={fmt}"))
        for m in re.finditer(r"class=S14>(\d+(?:-\d+)?)</div>\s*<div[^>]*><a href=\?e=\d+&d=(\d+)&f=\w+>.*?"
                             r"<a href=\?e=\d+&d=\2&f=\w+>([^<]+)</a>.*?search\?player=[^>]*>([^<]+)</a>", page, re.S):
            rank, d, name, player = m.groups()
            if d in seen:
                continue
            seen.add(d)
            rows.append(DeckRow("MTGTop8", f"#{rank} {_h.unescape(name).strip()}",
                                f"{_h.unescape(player)} · {ename} · {date}", TOP8_FORMATS.get(fmt, fmt), "",
                                key=(d, fmt), url=f"https://www.mtgtop8.com/event?e={eid}&d={d}&f={fmt}"))
    if not rows:
        raise NetError("MTGTop8's page layout has changed - Scrybe couldn't read it.")
    return rows


def top8_fetch(row):
    d, fmt = row.key
    text = web_get(f"https://www.mtgtop8.com/mtgo?d={d}&f={fmt}", ttl=7 * 24 * 3600)
    if not looks_like_decklist(text):
        raise NetError("MTGTop8 didn't return a decklist.")
    return DeckList(row.title.split(" ", 1)[-1], "Deck\n" + text.strip() + "\n", "MTGTop8", row.fmt, row.url,
                    row.detail)


# ---------- links ----------

def fetch_link(url):
    """Load a decklist from a deck link on a supported site."""
    u = url.strip()
    if "archidekt.com" in u:
        name, pinned, plain = fetch_archidekt(u)
        return DeckList(name, plain, "Archidekt", "", u)
    if "moxfield.com" in u:
        m = re.search(r"moxfield\.com/decks/([\w-]+)", u)
        if not m:
            raise ValueError("That isn't a Moxfield deck link.")
        d = web_json(f"https://api2.moxfield.com/v3/decks/all/{m.group(1)}", ttl=3600)
        boards = d.get("boards") or {}
        groups = OrderedDict()
        for board, sec in (("commanders", "Commander"), ("companions", "Commander"), ("mainboard", "Deck"),
                           ("sideboard", "Sideboard"), ("maybeboard", "Maybeboard")):
            cards = ((boards.get(board) or {}).get("cards") or {}).values()
            groups.setdefault(sec, []).extend((c.get("quantity", 1), (c.get("card") or {}).get("name", "?"))
                                              for c in cards)
        cmd = ", ".join(n for _, n in groups.get("Commander", []))
        return DeckList(d.get("name") or "Moxfield deck", _sections_text(groups), "Moxfield", d.get("format", ""), u,
                        "", cmd)
    if "mtggoldfish.com" in u:
        return goldfish_fetch(DeckRow("MTGGoldfish", "MTGGoldfish deck", url=u.split("#")[0]))
    if "mtgtop8.com" in u:
        m = re.search(r"[?&]d=(\d+)", u)
        f = re.search(r"[?&]f=(\w+)", u)
        if not m:
            raise ValueError("Open a single deck on MTGTop8 and copy that link.")
        return top8_fetch(DeckRow("MTGTop8", "MTGTop8 deck", key=(m.group(1), f.group(1) if f else "MO"), url=u))
    if "tappedout.net" in u:
        base = u.split("?")[0].rstrip("/")
        text = web_get(base + "/?fmt=txt", ttl=3600)
        return DeckList(base.rsplit("/", 1)[-1].replace("-", " ").title(), text, "TappedOut", "", u)
    if "deckstats.net" in u:
        text = web_get(u.split("?")[0] + "?include_comments=0&export_txt=1", ttl=3600)
        return DeckList("Deckstats deck", text, "Deckstats", "", u)
    raise ValueError("Scrybe can read links from Archidekt, Moxfield, MTGGoldfish, MTGTop8, TappedOut and "
                     "Deckstats. For other sites, copy the decklist and use Paste from clipboard.")


# ---------- deck analysis for the preview ----------

def analyse_deck(text, index):
    """Counts, curve, colours, price and theme flags, using the card data when it's loaded."""
    entries = parse_decklist(text)
    res = {"entries": entries, "sections": OrderedDict(), "total": 0, "main": 0, "types": OrderedDict(),
           "curve": [0] * 8, "colors": "", "price": 0.0, "priced": 0, "ub": [], "funny": [], "unknown": [],
           "cmc_sum": 0.0, "nonlands": 0, "commander": [e.name for e in entries if e.section == "commander"],
           "off_identity": [], "identity": None}
    ci = set()
    if index is not None and res["commander"]:            # Commander: the commander sets the colour identity
        ident = set()
        for name in res["commander"]:
            ps = index.by_name.get(norm(name))
            if ps:
                ident |= set(ps[0].ci or "")
        res["identity"] = ident
    for e in entries:
        res["sections"].setdefault(e.section, []).append(e)
        if e.section in ("main", "commander"):
            res["total"] += e.qty
        if index is None or e.section not in ("main", "commander"):
            continue
        prints = index.by_name.get(norm(e.name))
        if not prints:
            res["unknown"].append(e.name)
            continue
        p = prints[0]
        res["types"][p.ptype] = res["types"].get(p.ptype, 0) + e.qty
        ci |= set(p.ci or "")
        if res["identity"] is not None and not set(p.ci or "") <= res["identity"]:
            res["off_identity"].append(f"{e.name} ({colors_sorted(p.ci)})")
        if p.ptype != "Land":
            res["curve"][min(7, int(p.cmc or 0))] += e.qty
            res["cmc_sum"] += (p.cmc or 0) * e.qty
            res["nonlands"] += e.qty
        prices = [x.usd for x in prints if x.usd and x.lang == "en"]
        if prices:
            res["price"] += min(prices) * e.qty
            res["priced"] += 1
        if all(x.ub for x in prints):
            res["ub"].append(e.name)
        if all(x.settype == "funny" for x in prints):
            res["funny"].append(e.name)
    res["colors"] = colors_sorted("".join(res["identity"] if res["identity"] is not None else ci))
    return res


# ===========================================================================
# Settings
# ===========================================================================

DEFAULT_SETTINGS = {
    "out_dir": os.path.join(os.path.expanduser("~"), "Pictures", "Scrybe"),
    "source": "auto", "local_bulk": "", "quality": "normal", "art_pref": "newest",
    "name_style": "name", "filter_mode": "normal", "vary_basics": True, "back_faces": True,
    "tokens": True, "sort_types": False, "copies": False, "skip_maybe": True,
    "overwrite": False,
    "print": {}, "print_presets": {}, "devmodes": {}, "print_last": [], "print_defaults_v": 1,
    "my_decks_seen": [], "decks": {},
}


def load_settings():
    s = dict(DEFAULT_SETTINGS)
    try:
        with open(os.path.join(app_data_dir(), "settings.json"), "r", encoding="utf-8") as f:
            saved = json.load(f)
        if "filter_mode" not in saved and "use_filter" in saved:      # settings from 1.x
            saved["filter_mode"] = "normal" if saved.get("use_filter") else "off"
        s.update({k: v for k, v in saved.items() if k in DEFAULT_SETTINGS})
    except (OSError, ValueError, AttributeError):
        pass
    if s.get("filter_mode") not in FILTER_MODES:
        s["filter_mode"] = "normal"
    return s


def save_settings(s):
    try:
        with open(os.path.join(app_data_dir(), "settings.json"), "w", encoding="utf-8") as f:
            json.dump(s, f, indent=1)
    except OSError:
        pass


def read_text_file(path):
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


# ===========================================================================
# GUI
# ===========================================================================

ICON_PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAASx0lEQVR42tWbeZAkR3XGfy8zq6rv6emZndVKWiEEugEBQnZwrrgPgxSBPKAAAsuOMJcxwnYE+A+IRUDYEYRxhG0ZGxuDjQMfGmOQwMahAKSVsDFgZBRIQqtbq0WrnZ3pmT6mu+vITP9RNdce2umRMKJ6Kqanj5rMr15+3/devRLG2wRm1Z49F0i/f0h4Cm212i4/s+8uP8ecA/yTfPhZne+/KNvWxysnf3+vwDUO4NlnvG0ykeAi8ZzjcDvF85QAxQtORM0rz702TW6/59A/LuTv7FXwMQ/itwHArIY5C3D27qteqhXv8t6/WonaKaLHwPBnPv31Z97hvV3wqG953F/fc+DvvnX0XLYIQP6Fs3a+YyYsmU8L8g4RjfMZ3luHF/eUjHzxStBKKYP3DnBfTtLh79z/6D8/MsusnjsOCHKiyZ9z+tsv0Sa6Tok507qR8x4viEKQp/Ty93gPTvCidaSst4+RpVfeffDv9x0vEo6azF4F17jzzvi1i5XobyPScC7LRMTwC7h5fKZEG5CRz9LX/uTgF285GgTZPHk4Z9ehlg6z25So3danmfCLOfkNDGGVaI33C0mmnnffTz/3043ErtYCn7sErnE6SP7UqHC39VmmUCbHaOu7IGgliAhK8ueru5L8dRnzmE9kV4j23mZKBdNGp58F/N5jl0AeFuc97TdeaET/l/XWCn5siRMB54RhLIQBZBYym7O0FtC62JVHSf75NR73+W/vfybsiMdbrULtffraOx/6/I2rpGjysw9zgHjeL0qDz/y48iYC1kGgPe98U4dzz+jRW9HMLwXMLwUcWQ5odwzLPc3KUDGIBWtl7btG+wIcUKr473IsMNsFSBAviHfOXw3cuDECBPAXn/WuiZFLHxDRLe+dXz8/WwcgTuADb1vkVy4F1XgOuCF21CaNuySjIYNBQn/FstwT2h3DkeUcnIWlkIWOodMz9AaKOBGyTPCAEo9WbAZHikF7cH4cOhDxuIFz8TPvPvClQ7BXmVlm1RxzdmSz5ysVtpzPHIgad/JJCqfusFx8fo/glLcxfdbLsckKzllsNsQmfWzcwcZL2HgRG7ex8RLZqEsS9xluBKdrOFJEzZGlgMXlgKWeoT9QDOMCHA+B8ZSjLYMgHm+Niioe9UvA9Xu4WZn5PRcI+0BQ5yox3vnMyZgAKAFroTWRUiqFlBun4dIu3iYopdFhCaIK0thVYCt477A2xaUjbLpCVoDjNoCTjjok8QqjQUx/4Oj0YKmjObIcsNgJ+fH9FfY/GFCOZCOfP04MeC8onPfnA9f3Lz5XzFpWJ+ws2GLc6EcA52C6mVAql1BBNQ84pdYsKs7iSI4CTlBhSBCVkfrOTeA4m2GzOI+cpLs5ckZLpKM2g9481/7TBN/67zL1qsF7tTVrns+VWm2XN+vxsSpQ41s9KVbYzGRKENXRYQXv7ebByAmO7D3ep/m+wdeLCCYwBOEUIjtAdAGOx9kUax1L93+Vt776P/n+j4U0LRMYtRUyBL9+htdNjirOvMjYEeAlH9+OyRQTNdE6BBePcRwpfuQE4LAJHLwnKtUpt84jCm+lXB4xGBmCwJx8KYjkTHoMAGs2Zhv5nYfQeKabKbrUQrTGOf8kpQ3HguNxOYcMj9DtO5a7CUrZgudPHq0bIVKbn27PbVknVEqeyYZDRa3/l3zJe8ElbRY7jv7QodVqYryVMXNsBKi1CBiPBUQgy6DRtDRqYKIpwI0xkbFXHILk8hovcWQJskzQorc09vwT6ngRsO0AxVqYbGRUKgYdNcHbEw7Ee7DW50tEwBgpLHT+2lZRd1lMFnd4rC14pxFRmya21c1sXAKymqyMcUpE5UZkuplSKpfQYSOXvWP5DOc8UaiJKgZvHYNBSr+fUC4Z6o0I76HfSwoelhMSjojBpl3SUY/5RYVSCqWKCDjJ2OUoi3MMCTImDa5a0h2TCUFUQwcVvHObjmGtJwgUtWbIoUf63HL9Qb7znUe5574B3V5KpWx4zrObXPHmM3nhC0/DWsdoZNFajm9otcImPUbDIfNLisAU7C+ytTIn6vgcwNjTX3eCO5oppjSBNtGaBHqfl2cazYjFI0M+9zd38NWv3MtDDw8IA7jk2X1ecPaI3orhu9+pc/0ND/GmN57Ghz50CbtOqdLvp8eA4HMEsEmHlUFMuyMEWucRvAX2OloFNi+BbUSA9xAEnqlmgo4mEZVLIB5KJYM2iq/dcD+f+fPbeeCBZaJSxJm7Ne9764Nc+IwelZIwHMZc+bqAL9xwNtff8Ah33rHIH316D8997g46ywnGyDHTsHGbTs/S7YcExuSZ/xbGfjRE6okSoHNQjhyTDYuOphDJExUTaB54sMvVV9/Ehz90K4cOrTA1VUIpxdvfcICLzuny6HzAF2+w3L9wDtOnnsWvX3YvF54jHDo04r3v/ib/84PDTDRDsswfUwd2cZt2xzMYKUwRAdupUKvNBCGM9RDBOaFetTTqoAsJ9D5f848c6PLv//Yg9XpIuawZDOC0mSHPPrvHwpLhU3+b8dG/7PFg+kaqT5ulGq7wvPOWUCYiTjKuvvpm7rxzkcZEuKYQguDtugSmmUIrPdaYOa4MriXaW99FchPUrGdUK7qQQIdWipV+yitfeyZ/8IcvodOJwXucF+rVjHLkmV+C2/dbnn5KjU/u/SxfuPbPaExUaVQTrHWUSppeL+H3fncfDz3UJQw1vjAN1ibYeJnDbYX3hQLIGONXciwA2/KBAtYKU82UUjnChI08CRLQWui2R7zlynP54AefT3spJgxhsRPR7St274TXvEjRGwi7WiMuODMms8LhxSgPcwf1esAddyzyqU/9AG3ypYUobDokGfU43C4MkCjGqTSqE8kgY5KgFJZ0RzMmjGrosLpJArUWessx73nvRcSJ5S8+8yNGcYXv/niKyy89xG9fGfL6FztOmVacNmN54GCJH9wxSb3qGQwtaZryjnecz3ve+xySxBV5jMYmPeLhgCNLCqMNgt6iBHJiK7wuI+NZYSW5BzClaZSJwCWbvK2I0OvGXP3B5zPZjPj0p2/j81/egVael13c5uILIE49dz5Q4/Nf2c2RtuDdkPPPn+a33n8Rr3rlGaSpI45tYQIUNu6wMkhoL2sCoxEUaoskKCfyAdtLSMCYdQlUyuBcvAnAVVfX68S886oLufBZU/zxH/8v1/6D5l/+o86pMwm9Fc19BypoYzj//DpXvPkcLrv8LBqNkG4nKeipWAIoXNKm28vo9AMCbZ6QmG1Ohsa0wt5DueSYbGRrEnjCSFFCdznmec+d4QuffzXf//4hbrr5MQ7+dMiukuJ1l1d4wcUzPOeiGeqNkEE/odtJjusG7ahNu5tLYK1UcMAWq3gi8ngcMF4hNLPQqFsaNY+OWiftS9BaWFlJERFe/OLTeMmlu/NaesHOPnMMhxnd5Ril5JjJ577DYeMlFpaENFXoqn5CV6i3zQECOCs06ynVqsoBeJwscGMkAPT76VoqvFrrz0lOjp8DFJmXyxJsssx8W/Beo0Wj2Po126PT4W2rQH4hRGhNJJTKETranAWeLM9XSsYuO4lobDYgHfU43NYo0bkCjGXfH7cgsvVDqUKrp5sxYamKDqprhVAR0EZw1uMcuYHZ+O9Fxi6C5AKgsUmfeLSSS6DSyJoP2M70NxVF1VhFUS95LWB6MsZEO9CmBD5BRMgyz6CTUq0ZSiWNNlKwuMdZj7Uea8E7jzseOMcZqceDKiRwJWaxExAEeq2OseUIOHlRdIs+oJDA6YkEHbVQ2mCTEeVqyD13L/HFzz1AvR5QqxsmWxFTOyKmd0RMTUc0JwNq9YBSSWOCjeCsV4tWd9kULQobt+n1Ld1+NFYWuHGOG+Nl2yrgHJRCx+REio5a+VkQYTS0nHFmlave9QzaCwkLCzGLCzH3/KTLbd9PieO8XhhFilo9YLIVHgVOSL1uKJU1QahJYrcpG7Rxm6WuZ2WoqEVFDvBkqcBmJjgJAVpoVC2NmiuyQI/WQqmsqdUNrV3lAikPmSeJHcNBRq+XsbyU0F6MWTgSs7iQ8MC9fW7/4RJxbPEewlBRrRkmWyFvuuJ0pqYisnRVAtssLEOaaHTZbCMNfhJIMC+EChMbJFCJozfIuO5LB4gizY6dJaamQpqtkEYjoFIzNCYCJqYjTn9mrQAHsI40dgyHll43pbOcroGz3E5ya1FkXs6m2HiZ+bbCOb0hDd7u9Lcpg6uNELkEhkUh1KKUwhjFowcH7P9Jl9HQ4pzHGKFaM0w0Q1pT4Xq4t0IaEyHVah41jVbIaUrW+gKwntFKRpY6lNIk8Ygs7jG/QQJlWxGgnlhVWAk4hOnmiDCqYKIaNrOUypq3X/V0rM3P6Eo/o7OcstSOWTiSsLgQc/ixEffu7zEcWKz1mECoVAwTzYDWVE6WU9MRrVZIYyInUaVW0+BeIYEaYwr5U+Nex3iyrDAw1YwxpWYugaR4J/T7udWtVA31ZsgpT9t8Rm2SV3w3grO4sMoHMQ/e12cwyLDW471n9xlVrnr3WYSRxsYdBisxi8thkQTp7V7KfWJXhrzPW1qmmiNMNInSBpcla9ETBMLX/vUgRw6POPX0Cq2pkNZUxEQzoFozlMuGaj1gZndlEzguzcEZrFj6vZQj8zHOeZQCj8LGS/RWMjr90loaLGOX8R9nCWyVA7yHKHRMNlYlUB3zfrVqeHhguf22Jfq9lCzLG6NKZU19ImCyFTE9HTK1o0RrKmSiGVKrGyoVTamsaUwE7D6zCsBwkG6WwIGmGpoN6/9JUIGtUuBqFlirZjRqFl3eCVI0QRRblsErXrOTV772FJLEMRzkDL+0lPPAwnwe7nf+uEO/v0haVHvKZUMYKX75RVO89OU7Welna8bUOY+L2ywuC0mqmSivl8LYNgVuoz/AF655GCvSTBN3HiSduQStK4jWxXA8o9jivUXwlEpCpRpx6uklVNFD6Dxk6ar85d5gaTHm4CMDSuW8PXG1EAJHS2BeCN1OL0P+neMsAS3it+oDtIbuiuLrN+9k187vkfUfJihP51WhqIWOWuioiQ6LS2U6wjmN9UWk5F3dCJ4wFGZ2hpyyK0TrBkrlucRoZNfVqCiEpnG3kECDWkuDt0GBst4+b2q1Xb4wJUfycvHJIXAOqiXhlh80OLSQ8KyzD9OaeITppmdyQpioayqVkFK5TBDVMVETFU0WwKyCU0cHFZQJ8c4gHpIsBwfvcl7xeSOE0gqXDoiHhQSq7aTBmyA4ktckDomZ2Xehzx2r3KO8RQS1tXWlqVci9t/f5La7DJ4hxmRUSo5GzdGasExP9phpLTPTepgdk55WAxp1TbVagFOqY6IJdDSJDltF9DQxYQMdVlAmQolChxVGh/cTj4YsLpeLJGgbHCAI3iP4/WtNUnPMOoAsMLeJTZcVpunzzjs52WVm5SOaNaFRDclsQuYyssyy2M54bN6SWYtzFpQlMI5yAc5kw7Fjss9Mq8tM60AOzgRM1DXVakCpXCYs1QpwWqBruO6PuPM+xYFHFY1yUFSwxm1lUjpz8UjZ7HsA+/bhBGB29jo9N/cW+7LzPjoXqNIVqR3arbbIe+/XenaKmxTwrP62ecubt1iXA5JmGWlmyWyGdQ4RizGOcuSoVx2TE5bppmOmZdnRcsxMOho1uP9gwJe+bojjCSYq0wS6hlbBGBVsb40uKWtH39y3/5Ov2ctedQ3XuGKSc6tCcK3H/ep6M+rWrKVQtImxoZvL++J57ujQDh/4fF1j14BybhWcjG7PsrhkuTvLsM6COIxxGOMZDj3VUolaqYFWJZSMWwz1XkTEw7UAd81eKMxtOMJq9/TLzv3IV0NTvTzJBpkSMY+3FvwW7r/xx/krL5EVAK1GEK6ojtri73z5OOew3hXt9iFaldAqKpKhk99NJIDzPgt02WRudNO+uz/+itWzv0kG57jAg5eQj73P2uSFRoUz1qVWNt8hNdYtZ8d+Zr07fONL6z2AvvgpAJIicoqpCGrtGsBWK9d5m7zRzmddlQW/efSQNv2xFgVnf/SlgYlu9PiSc2nGz/2WGb+9O9S8z5QyBpTLbPzGW+75xDeOvnlqk4mfY87Ocp2+5d5P3Jq59PUg84GpGMACtui5/zk81Fris4WHXx1vYCpGUMvOx5fdcs8nvjE7e90xd44dF9JVVdhz7ofPNKr+J0qZywCsS3A4K148T8HNixeF0lqFRTUuu9HZ0Qdu2v/J/Xv27DX79l2TbXkZbwyVV53/8Td41LvBX6pV0HgcWvj5AuAdmUtWFHKr8/zVt+/+yFfyuVyn53iL3QaP7S2WSM6Yrzj7k6epQF3svD0PZKf3Xo/TFfqz2kSUU8K8OLPfK/nhN+/6/QPrVy8+tnaH2La3WWb13jUwnvrbXvaqWa57Um6ePiYi9uzhKQ3Evn24cc74/wHB2QF8OGz8MAAAAABJRU5ErkJggg=="  # 64px window icon

QUALITY_LABELS = OrderedDict([("normal", "Normal - JPG, 488x680"),
                              ("large", "Large - JPG, 672x936"),
                              ("png", "Highest - PNG, 745x1040")])
ART_LABELS = OrderedDict([("newest", "Newest normal printing"),
                          ("oldest", "Original printing"),
                          ("classic", "Classic old-border look")])
NAME_LABELS = OrderedDict([("name", "Card Name"),
                           ("name_set", "Card Name (Set Name)"),
                           ("set_num", "SET 123 - Card Name")])
DECK_FILETYPES = [("Decklists", "*.txt *.dek *.dck *.mwdeck"), ("All files", "*.*")]


class ScrybeApp:
    def __init__(self, root):
        self.root = root
        self.s = load_settings()
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.worker = None
        self.index_cache = {}
        self.batch_files = []
        self.archidekt = None
        self.last_out = None
        self.counts = [0, 0]

        root.title(f"{APP_NAME} {__version__} — By {__author__}")
        root.geometry("1180x820")
        root.minsize(940, 680)
        self._set_icon()
        self._style()

        v = self.s
        self.v_out = tk.StringVar(value=v["out_dir"])
        self.v_deckname = tk.StringVar()
        self.v_source = tk.StringVar(value=v["source"])
        self.v_local = tk.StringVar(value=v["local_bulk"])
        self.v_quality = tk.StringVar(value=QUALITY_LABELS.get(v["quality"], QUALITY_LABELS["normal"]))
        self.v_art = tk.StringVar(value=ART_LABELS.get(v["art_pref"], ART_LABELS["newest"]))
        self.v_names = tk.StringVar(value=NAME_LABELS.get(v["name_style"], NAME_LABELS["name"]))
        self.bools = {k: tk.BooleanVar(value=bool(v[k])) for k in
                      ("vary_basics", "back_faces", "tokens", "sort_types",
                       "copies", "skip_maybe", "overwrite")}
        self.v_fnormal = tk.BooleanVar(value=v["filter_mode"] == "normal")
        self.v_ffull = tk.BooleanVar(value=v["filter_mode"] == "fullart")
        self.v_status = tk.StringVar(value="Ready. Paste a decklist or open deck files.")
        self.v_source.trace_add("write", lambda *a: self.lbl_data.config(text=self._data_label())
                                if hasattr(self, "lbl_data") else None)

        self._build()
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.after(100, self._poll)

    # ---------- look ----------

    def _set_icon(self):
        if ICON_PNG_B64:
            try:
                self._icon = tk.PhotoImage(data=ICON_PNG_B64)
                self.root.iconphoto(True, self._icon)
            except tk.TclError:
                pass

    def _style(self):
        st = ttk.Style(self.root)
        if sys.platform.startswith("win") and "vista" in st.theme_names():
            st.theme_use("vista")
        elif "clam" in st.theme_names():
            st.theme_use("clam")
        st.configure("Go.TButton", font=("Segoe UI", 10, "bold"), padding=(18, 6))
        st.configure("Hint.TLabel", foreground="#666666", font=("Segoe UI", 8))
        st.configure("Credit.TLabel", foreground="#7a6a9a", font=("Segoe UI", 9, "italic"))
        st.configure("Banner.TLabel", foreground="#1d5fa8", font=("Segoe UI", 9, "bold"))

    # ---------- layout ----------

    def _build(self):
        nb = ttk.Notebook(self.root)
        nb.pack(fill="both", expand=True, padx=8, pady=8)
        self.nb = nb
        self.tab_decks = ttk.Frame(nb)
        self.tab_deck = ttk.Frame(nb)
        self.tab_print = ttk.Frame(nb)
        self.tab_opts = ttk.Frame(nb)
        self.tab_issues = ttk.Frame(nb)
        nb.add(self.tab_decks, text="  Decks  ")
        nb.add(self.tab_deck, text="  Scrape  ")
        nb.add(self.tab_print, text="  Printing  ")
        nb.add(self.tab_opts, text="  Options  ")
        nb.add(self.tab_issues, text="  Issues  ")
        self._build_deck_tab()
        self._build_options_tab()
        self._build_issues_tab()
        self.printtab = PrintTab(self, self.tab_print)
        self.deckstab = DecksTab(self, self.tab_decks)

    def _build_deck_tab(self):
        t = self.tab_deck
        bar = ttk.Frame(t)
        bar.pack(fill="x", padx=10, pady=(10, 4))
        ttk.Button(bar, text="Open deck file(s)…", command=self.open_files).pack(side="left")
        ttk.Button(bar, text="Batch folder…", command=self.open_folder).pack(side="left", padx=6)
        ttk.Button(bar, text="Import Archidekt URL…", command=self.import_url).pack(side="left")
        ttk.Button(bar, text="Clear", command=self.clear_input).pack(side="right")

        row = ttk.Frame(t)
        row.pack(fill="x", padx=10, pady=4)
        ttk.Label(row, text="Deck name:").pack(side="left")
        ttk.Entry(row, textvariable=self.v_deckname, width=40).pack(side="left", padx=6)
        ttk.Label(row, text="(optional - images go in a subfolder with this name)",
                  style="Hint.TLabel").pack(side="left")

        self.banner = ttk.Label(t, text="", style="Banner.TLabel")
        self.banner.pack(fill="x", padx=10)
        self.text = scrolledtext.ScrolledText(t, height=16, wrap="none", undo=True,
                                              font=("Consolas", 10))
        self.text.pack(fill="both", expand=True, padx=10, pady=(2, 6))

        out = ttk.Frame(t)
        out.pack(fill="x", padx=10, pady=4)
        ttk.Label(out, text="Save to:").pack(side="left")
        ttk.Entry(out, textvariable=self.v_out).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(out, text="Browse…", command=self._browse_out).pack(side="left")

        act = ttk.Frame(t)
        act.pack(fill="x", padx=10, pady=(6, 2))
        self.btn_go = ttk.Button(act, text="Download", style="Go.TButton", command=self.start)
        self.btn_go.pack(side="left")
        self.btn_cancel = ttk.Button(act, text="Cancel", command=self.stop, state="disabled")
        self.btn_cancel.pack(side="left", padx=6)
        self.btn_open = ttk.Button(act, text="Open output folder", command=self.open_output)
        self.btn_open.pack(side="left")
        ttk.Label(act, text=f"{APP_NAME} {__version__} — By {__author__}",
                  style="Credit.TLabel").pack(side="right")

        self.bar = ttk.Progressbar(t, mode="determinate")
        self.bar.pack(fill="x", padx=10, pady=(6, 2))
        ttk.Label(t, textvariable=self.v_status, anchor="w").pack(fill="x", padx=10, pady=(0, 10))

    def _build_options_tab(self):
        t = self.tab_opts
        t.columnconfigure(0, weight=1)
        t.columnconfigure(1, weight=1)

        data = ttk.LabelFrame(t, text=" Card data ")
        data.grid(row=0, column=0, columnspan=2, sticky="ew", padx=10, pady=(10, 6))
        for val, text in (("auto", "Automatic - download Scryfall's card data once, keep it up to date (recommended)"),
                          ("api", "Live API only - no big download, slower for large decks"),
                          ("local", "My own bulk data file (.jsonl.gz):")):
            ttk.Radiobutton(data, text=text, value=val, variable=self.v_source).pack(anchor="w", padx=8, pady=1)
        lf = ttk.Frame(data)
        lf.pack(fill="x", padx=28, pady=(0, 4))
        ttk.Entry(lf, textvariable=self.v_local).pack(side="left", fill="x", expand=True)
        ttk.Button(lf, text="Browse…", command=self._browse_bulk).pack(side="left", padx=6)
        df = ttk.Frame(data)
        df.pack(fill="x", padx=8, pady=(0, 8))
        self.lbl_data = ttk.Label(df, text=self._data_label(), style="Hint.TLabel")
        self.lbl_data.pack(side="left")
        ttk.Button(df, text="Check for new card data now", command=self.refresh_data).pack(side="right")

        img = ttk.LabelFrame(t, text=" Images ")
        img.grid(row=1, column=0, sticky="nsew", padx=(10, 5), pady=6)
        ttk.Label(img, text="Quality:").grid(row=0, column=0, sticky="w", padx=8, pady=4)
        ttk.Combobox(img, textvariable=self.v_quality, values=list(QUALITY_LABELS.values()),
                     state="readonly", width=28).grid(row=0, column=1, sticky="w", padx=4)
        ttk.Label(img, text="Art preference:").grid(row=1, column=0, sticky="w", padx=8, pady=4)
        ttk.Combobox(img, textvariable=self.v_art, values=list(ART_LABELS.values()),
                     state="readonly", width=28).grid(row=1, column=1, sticky="w", padx=4)
        ttk.Label(img, text="File names:").grid(row=2, column=0, sticky="w", padx=8, pady=4)
        ttk.Combobox(img, textvariable=self.v_names, values=list(NAME_LABELS.values()),
                     state="readonly", width=28).grid(row=2, column=1, sticky="w", padx=4)
        ttk.Checkbutton(img, text="Back faces of double-faced cards",
                        variable=self.bools["back_faces"]).grid(row=3, column=0, columnspan=2, sticky="w", padx=8, pady=(6, 1))
        ttk.Checkbutton(img, text="Tokens and emblems the deck makes (Tokens folder)",
                        variable=self.bools["tokens"]).grid(row=4, column=0, columnspan=2, sticky="w", padx=8, pady=(1, 8))

        org = ttk.LabelFrame(t, text=" Folders & files ")
        org.grid(row=1, column=1, sticky="nsew", padx=(5, 10), pady=6)
        for key, text in (("sort_types", "Sort into card-type subfolders"),
                          ("copies", "One file per copy (for printing proxies)"),
                          ("skip_maybe", "Skip maybeboard / considering"),
                          ("overwrite", "Replace images that already exist")):
            ttk.Checkbutton(org, text=text, variable=self.bools[key]).pack(anchor="w", padx=8, pady=2)
        ttk.Label(org, text="A scrybe_manifest.csv listing every printing is\nsaved with each deck.",
                  style="Hint.TLabel").pack(anchor="w", padx=8, pady=(4, 8))

        flt = ttk.LabelFrame(t, text=" Printing filter ")
        flt.grid(row=2, column=0, columnspan=2, sticky="ew", padx=10, pady=6)
        left = ttk.Frame(flt)
        left.pack(side="left", fill="both", expand=True)
        row = ttk.Frame(left)
        row.pack(anchor="w", padx=8, pady=(6, 0))
        ttk.Checkbutton(row, text="Normal", variable=self.v_fnormal,
                        command=lambda: self.v_ffull.set(False) if self.v_fnormal.get() else None).pack(side="left")
        ttk.Checkbutton(row, text="Normal Fullart", variable=self.v_ffull,
                        command=lambda: self.v_fnormal.set(False) if self.v_ffull.get() else None).pack(side="left", padx=(18, 0))
        ttk.Label(row, text="(tick one, or neither for no filter)", style="Hint.TLabel").pack(side="left", padx=10)
        ttk.Label(left, style="Hint.TLabel", justify="left",
                  text="Normal: Magic's own universe, standard frame and art. Skips Universes Beyond and D&D printings\n"
                       "when an in-universe one exists, plus promos, borderless, showcase, extended and full art,\n"
                       "Secret Lair, The List, Un-sets, retro frames, textless and foreign or missing scans.\n"
                       "Normal Fullart: the same rules, but picks full-art and borderless art first (then extended art),\n"
                       "never comic, poster, serialized, Japanese-showcase or other odd treatments.\n"
                       "If a card has no clean printing, the closest one is used and listed under Issues.").pack(anchor="w", padx=26)
        ttk.Checkbutton(left, text="Vary basic land art", variable=self.bools["vary_basics"]).pack(anchor="w", padx=8, pady=(8, 0))
        ttk.Label(left, style="Hint.TLabel", justify="left",
                  text="\"16 Forest\" gets 16 random different arts, one set each where possible, saved as\n"
                       "\"Forest (Set Name).jpg\". Write \"16 Forest (ZNR)\" to vary inside one set.").pack(anchor="w", padx=26, pady=(0, 8))
        ttk.Separator(flt, orient="vertical").pack(side="left", fill="y", pady=8)
        ttk.Label(flt, text=f"By {__author__}", style="Credit.TLabel").pack(side="left", padx=16)

        about = ttk.Label(t, style="Hint.TLabel", justify="left",
                          text=f"{APP_NAME} {__version__} — By {__author__}.   Card data and images courtesy of Scryfall.\n"
                               "Unofficial Fan Content - not approved or endorsed by Wizards of the Coast or Scryfall.")
        about.grid(row=3, column=0, columnspan=2, sticky="w", padx=12, pady=(8, 10))

    def _build_issues_tab(self):
        t = self.tab_issues
        top = ttk.Frame(t)
        top.pack(fill="x", padx=10, pady=(10, 4))
        self.lbl_issues = ttk.Label(top, text="Nothing yet.")
        self.lbl_issues.pack(side="left")
        ttk.Button(top, text="Save as CSV…", command=self.save_issues).pack(side="right")
        ttk.Button(top, text="Copy", command=self.copy_issues).pack(side="right", padx=6)
        frame = ttk.Frame(t)
        frame.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        cols = ("deck", "card", "kind", "detail")
        self.tree = ttk.Treeview(frame, columns=cols, show="headings")
        for c, w, txt in (("deck", 150, "Deck"), ("card", 210, "Card"), ("kind", 110, "Type"), ("detail", 420, "Detail")):
            self.tree.heading(c, text=txt)
            self.tree.column(c, width=w, anchor="w", stretch=(c == "detail"))
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("hard", foreground="#b3261e")
        self.tree.tag_configure("soft", foreground="#555555")

    # ---------- input ----------

    def _set_batch(self, files):
        self.batch_files = files
        self.archidekt = None
        if files:
            self.banner.config(text=f"Batch mode: {len(files)} deck file(s) queued - the text box is ignored. "
                                    "Each deck gets its own subfolder. Click Clear to paste instead.")
            self.text.config(state="disabled", background="#eeeeee")
        else:
            self.banner.config(text="")
            self.text.config(state="normal", background="white")

    def open_files(self):
        files = filedialog.askopenfilenames(title="Open decklist(s)", filetypes=DECK_FILETYPES)
        if not files:
            return
        if len(files) == 1:
            self._set_batch([])
            self.text.delete("1.0", "end")
            self.text.insert("1.0", read_text_file(files[0]))
            self.v_deckname.set(os.path.splitext(os.path.basename(files[0]))[0])
        else:
            self._set_batch(list(files))

    def open_folder(self):
        d = filedialog.askdirectory(title="Folder of decklists")
        if not d:
            return
        files = sorted(os.path.join(d, f) for f in os.listdir(d)
                       if f.lower().endswith((".txt", ".dek", ".dck", ".mwdeck")))
        if not files:
            messagebox.showinfo(APP_NAME, "No .txt, .dek or .dck files in that folder.")
            return
        self._set_batch(files)

    def import_url(self):
        url = simpledialog.askstring(APP_NAME, "Paste a public Archidekt deck link:", parent=self.root)
        if not url:
            return
        if "moxfield" in url.lower():
            messagebox.showinfo(APP_NAME, "Moxfield blocks automated downloads.\n\nOn Moxfield use "
                                          "More → Export → Copy for MTGA (or Plain Text), then paste it here.")
            return
        self.v_status.set("Fetching deck from Archidekt...")

        def work():
            try:
                self.events.put(("imported",) + fetch_archidekt(url))
            except Exception as e:
                self.events.put(("import_failed", str(e)))
        threading.Thread(target=work, daemon=True).start()

    def clear_input(self):
        self._set_batch([])
        self.text.delete("1.0", "end")
        self.v_deckname.set("")

    def _data_label(self):
        if self.v_source.get() == "local":
            return "Using your own bulk data file (its index is cached after the first run)."
        if self.v_source.get() == "api":
            return "Live API mode - no card data is stored on this computer."
        return BulkManager(app_data_dir(), lambda *a: None, self.cancel).status_text()

    def _browse_out(self):
        d = filedialog.askdirectory(title="Save images to")
        if d:
            self.v_out.set(d)

    def _browse_bulk(self):
        f = filedialog.askopenfilename(title="Scryfall bulk data file",
                                       filetypes=[("Scryfall bulk data", "*.jsonl.gz *.json.gz *.jsonl *.json *.gz"),
                                                  ("All files", "*.*")])
        if f:
            self.v_local.set(f)
            self.v_source.set("local")

    # ---------- run ----------

    def _collect_settings(self):
        inv = lambda d, label: next((k for k, v in d.items() if v == label), next(iter(d)))
        s = {"out_dir": self.v_out.get().strip(), "source": self.v_source.get(),
             "local_bulk": self.v_local.get().strip(),
             "quality": inv(QUALITY_LABELS, self.v_quality.get()),
             "art_pref": inv(ART_LABELS, self.v_art.get()),
             "name_style": inv(NAME_LABELS, self.v_names.get())}
        s.update({k: v.get() for k, v in self.bools.items()})
        s["filter_mode"] = "normal" if self.v_fnormal.get() else ("fullart" if self.v_ffull.get() else "off")
        if hasattr(self, "printtab"):
            s.update(self.printtab.settings())
            if hasattr(self, "deckstab"):
                s.update(self.deckstab.settings())
        return s

    def start(self):
        if self.worker and self.worker.is_alive():
            return
        s = self._collect_settings()
        out = s["out_dir"]
        if not out:
            messagebox.showwarning(APP_NAME, "Choose a folder to save images to.")
            return
        decks = []
        self._clear_issues()
        if self.batch_files:
            for path in self.batch_files:
                text = read_text_file(path)
                name = os.path.splitext(os.path.basename(path))[0]
                if not looks_like_decklist(text):
                    self._add_issue("-", name, "Note", "Doesn't look like a decklist - skipped.")
                    continue
                entries = parse_decklist(text)
                if entries:
                    decks.append(Deck(name, entries, os.path.join(out, safe_filename(name))))
        else:
            text = self.text.get("1.0", "end")
            entries = parse_decklist(text)
            if entries:
                name = self.v_deckname.get().strip()
                decks.append(Deck(name or "Pasted list", entries,
                                  os.path.join(out, safe_filename(name)) if name else out))
        if not decks:
            messagebox.showwarning(APP_NAME, "No cards found. Paste a decklist or open deck files.")
            return
        try:
            os.makedirs(out, exist_ok=True)
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Can't use that folder:\n{e}")
            return
        self.s = s
        save_settings(s)
        self.last_out = decks[0].out_dir if len(decks) == 1 else out
        self.printtab.begin_download_run()
        self.cancel.clear()
        self.btn_go.config(state="disabled")
        self.btn_cancel.config(state="normal")
        self.bar.config(mode="determinate", value=0, maximum=1)
        opts = Options(**{k: s[k] for k in s if k != "out_dir"})
        engine = Engine(opts, lambda *ev: self.events.put(ev), self.cancel, self.index_cache)
        n = sum(len(d.entries) for d in decks)
        self.v_status.set(f"Starting - {len(decks)} deck(s), {n} entries...")
        self.worker = threading.Thread(target=engine.run, args=(decks,), daemon=True)
        self.worker.start()

    def stop(self):
        self.cancel.set()
        self.v_status.set("Cancelling - finishing the images already in flight...")

    def refresh_data(self):
        if self.worker and self.worker.is_alive():
            return
        self.btn_go.config(state="disabled")
        self.cancel.clear()

        def work():
            emit = lambda *ev: self.events.put(ev)
            bm = BulkManager(app_data_dir(), emit, self.cancel)
            try:
                emit("mode", "indeterminate")
                raw = bm.ensure_auto(force_check=True)
                bm.load_index(raw)
                self.index_cache.clear()
                emit("data_ready", bm.status_text())
            except Exception as e:
                emit("data_ready", f"Card data update failed: {e}")
        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def filter_quality(self):
        mode = "normal" if self.v_fnormal.get() else ("fullart" if self.v_ffull.get() else "off")
        q = next((k for k, v in QUALITY_LABELS.items() if v == self.v_quality.get()), "normal")
        return mode, q

    def open_output(self):
        path = self.last_out or self.v_out.get().strip()
        if not path or not os.path.isdir(path):
            messagebox.showinfo(APP_NAME, "The output folder doesn't exist yet.")
            return
        try:
            if sys.platform.startswith("win"):
                os.startfile(path)  # noqa
            elif sys.platform == "darwin":
                os.system(f'open "{path}"')
            else:
                os.system(f'xdg-open "{path}" >/dev/null 2>&1 &')
        except OSError as e:
            messagebox.showerror(APP_NAME, str(e))

    # ---------- issues ----------

    def _clear_issues(self):
        self.tree.delete(*self.tree.get_children())
        self.counts = [0, 0]
        self._update_issue_label()

    def _add_issue(self, deck, card, kind, detail):
        soft = kind in SOFT_KINDS
        self.counts[1 if soft else 0] += 1
        self.tree.insert("", "end", values=(deck, card, kind, detail), tags=("soft" if soft else "hard",))
        self._update_issue_label()

    def _update_issue_label(self):
        hard, soft = self.counts
        self.nb.tab(self.tab_issues, text=f"  Issues ({hard}) · Notes ({soft})  " if hard or soft else "  Issues  ")
        self.lbl_issues.config(text=(f"{hard} problem(s) in red, {soft} note(s) in grey "
                                     "(fallback printings, corrected names, repeats)." if hard or soft
                                     else "No issues."))

    def _issue_rows(self):
        return [self.tree.item(i, "values") for i in self.tree.get_children()]

    def copy_issues(self):
        rows = self._issue_rows()
        self.root.clipboard_clear()
        self.root.clipboard_append("\n".join("\t".join(r) for r in rows))

    def save_issues(self):
        rows = self._issue_rows()
        if not rows:
            return
        f = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                         initialfile="scrybe_issues.csv")
        if f:
            with open(f, "w", newline="", encoding="utf-8-sig") as fh:
                w = csv.writer(fh)
                w.writerow(["Deck", "Card", "Type", "Detail"])
                w.writerows(rows)

    # ---------- event pump ----------

    def _poll(self):
        try:
            while True:
                ev = self.events.get_nowait()
                kind = ev[0]
                if kind == "status":
                    self.v_status.set(ev[1])
                elif kind == "mode":
                    if ev[1] == "indeterminate":
                        self.bar.config(mode="indeterminate")
                        self.bar.start(12)
                    else:
                        self.bar.stop()
                        self.bar.config(mode="determinate")
                elif kind == "progress":
                    if str(self.bar.cget("mode")) != "determinate":
                        self.bar.stop()
                        self.bar.config(mode="determinate")
                    self.bar.config(maximum=ev[2], value=ev[1])
                    self.v_status.set(ev[3])
                elif kind == "issue":
                    self._add_issue(*ev[1:5])
                elif kind == "done":
                    self._finish(ev[1])
                elif kind == "data_ready":
                    self.bar.stop()
                    self.bar.config(mode="determinate", value=0)
                    self.lbl_data.config(text=ev[1])
                    self.v_status.set(ev[1])
                    self.btn_go.config(state="normal")
                elif kind == "imported":
                    self._imported(*ev[1:])
                elif kind == "import_failed":
                    self.v_status.set("Import failed.")
                    messagebox.showerror(APP_NAME, f"Couldn't import that deck:\n{ev[1]}")
                elif kind == "printables":
                    self.printtab.add_download(*ev[1:])
                elif kind.startswith("print_"):
                    self.printtab.handle(ev)
                elif kind.startswith("decks_"):
                    self.deckstab.handle(ev)
        except queue.Empty:
            pass
        except Exception:                      # never let one bad event stop the event pump
            traceback.print_exc()
        self.root.after(80, self._poll)

    def _imported(self, name, pinned, plain):
        keep = messagebox.askyesno(APP_NAME, f"Imported \"{name}\".\n\nKeep the exact printings chosen on "
                                              "Archidekt?\n\nNo = let Scrybe pick the best normal printing.")
        self._set_batch([])
        self.text.delete("1.0", "end")
        self.text.insert("1.0", pinned if keep else plain)
        self.v_deckname.set(name)
        self.v_status.set(f"Imported {name}. Press Download when ready.")

    def _finish(self, r):
        self.bar.stop()
        self.bar.config(mode="determinate", maximum=max(r["total"], 1), value=r["ok"] + r["skipped"] + r["failed"])
        self.btn_go.config(state="normal")
        self.btn_cancel.config(state="disabled")
        self.lbl_data.config(text=self._data_label())
        head = "Cancelled" if r["cancelled"] else "Done"
        msg = f"{head} in {r['seconds']:.0f}s - {r['ok']} saved"
        if r["skipped"]:
            msg += f", {r['skipped']} already existed"
        if r["failed"]:
            msg += f", {r['failed']} failed"
        hard, soft = self.counts
        if hard or soft:
            msg += f". {hard} problem(s), {soft} note(s) - see Issues."
        self.v_status.set(msg)
        if hard:
            self.nb.select(self.tab_issues)

    def _on_close(self):
        save_settings(self._collect_settings())
        self.cancel.set()
        self.root.destroy()


class PrintCard:
    __slots__ = ("path", "name", "copies", "checked", "kind")

    def __init__(self, path, name, copies=1, kind="card"):
        self.path, self.name, self.copies, self.kind = path, name, max(0, int(copies)), kind
        self.checked = True


def scan_print_folder(folder, recursive=True):
    """Images in a folder, in deck order when Scrybe's manifest is there."""
    info, order = {}, []
    man = os.path.join(folder, "scrybe_manifest.csv")
    if os.path.exists(man):
        try:
            with open(man, newline="", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    rel = os.path.normpath(row.get("File") or "")
                    if not rel:
                        continue
                    try:
                        copies = int(row.get("Copies") or 1)
                    except ValueError:
                        copies = 1
                    kind = row.get("Kind") or ("back" if row.get("Face") == "back" else
                                               "token" if rel.lower().startswith("tokens") else "card")
                    info[rel.lower()] = (row.get("Card") or "", copies, kind)
                    order.append(rel.lower())
        except (OSError, csv.Error):
            info, order = {}, []
    found = []
    for base, dirs, files in os.walk(folder):
        dirs.sort()
        for fn in sorted(files):
            if fn.lower().endswith((".jpg", ".jpeg", ".png")):
                found.append(os.path.relpath(os.path.join(base, fn), folder))
        if not recursive:
            break
    rank = {r: i for i, r in enumerate(order)}
    found.sort(key=lambda r: (rank.get(os.path.normpath(r).lower(), len(rank)), r.lower()))
    cards = []
    for rel in found:
        key = os.path.normpath(rel).lower()
        label, copies, kind = info.get(key, ("", 1, ""))
        stem = os.path.splitext(os.path.basename(rel))[0]
        if not kind:
            parts = [p.lower() for p in os.path.normpath(rel).split(os.sep)[:-1]]
            kind = "back" if "[back - " in stem else ("token" if "tokens" in parts else "card")
        cards.append(PrintCard(os.path.join(folder, rel), stem, copies, kind))
    return cards


FILL_LABELS = OrderedDict([("deck_basics", "the deck's basic lands"), ("even_basics", "basic lands, evenly"),
                           ("tokens", "the deck's tokens"), ("card", "a card I choose"),
                           ("off", "nothing (warn me)")])


def _has_images(folder, deep=True):
    try:
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            if name.lower().endswith((".jpg", ".jpeg", ".png")) and os.path.isfile(path):
                return True
            if deep and os.path.isdir(path) and _has_images(path, deep=False):
                return True
    except OSError:
        pass
    return False


def open_path(path):
    try:
        if WIN:
            os.startfile(path)  # noqa
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


ORIENT_LABELS = OrderedDict([("portrait", "Portrait"), ("landscape", "Landscape")])
ALIGN_H = OrderedDict([("left", "Left"), ("center", "Centre"), ("right", "Right")])
ALIGN_V = OrderedDict([("top", "Top"), ("center", "Middle"), ("bottom", "Bottom")])
ORDER_LABELS = OrderedDict([("list", "Deck / folder order"), ("az", "A to Z"), ("kind", "Cards, then tokens")])
OUTPUT_LABELS = OrderedDict([("pdf", "Save as a PDF file"), ("images", "Save each sheet as an image"),
                             ("print_confirm", "Print - ask before each sheet"),
                             ("print_all", "Print - all sheets automatically")])
CORNER_LABELS = OrderedDict([("", "Off"), ("#000000", "Black"), ("#ffffff", "White")])
DRIVER_DEFAULT = "(as chosen in Printer settings)"


class PrintTab:
    def __init__(self, app, frame):
        self.app, self.root, self.frame = app, app.root, frame
        cfg = dict(PRINT_DEFAULTS)
        saved = app.s.get("print") or {}
        if int(_num(app.s.get("print_defaults_v"), 1)) < 2:      # 1.1.0 settings: adopt the new defaults
            saved = {k: v for k, v in saved.items() if k not in PRINT_DEFAULTS_V2}
        cfg.update({k: v for k, v in saved.items() if k in PRINT_DEFAULTS})
        for k in ("driver_paper", "driver_media"):             # 1.x stored these as numbers
            if str(cfg.get(k)) in ("0", "None"):
                cfg[k] = ""
        self.user_presets = dict(app.s.get("print_presets") or {})
        self.devmodes = dict(app.s.get("devmodes") or {})
        self.choices = []                  # (label, folder) for the "Print from" list
        self.all_cards = []
        self.cards = []
        self.state = {}                    # path -> (checked, copies) the user changed
        self.sheet_no = 0
        self.thumbs = {}
        self.printer_page = None
        self.papers, self.medias = [], []
        self.busy = False
        self.cancel = threading.Event()
        self.answer = queue.Queue()
        self._applying = False
        self._jobs = {}
        self.win = WinPrint.get()
        self.cups = CupsPrint.get()
        self.printing = bool(self.win or self.cups)
        self.can_images = bool(self.win or shutil.which("pdftoppm"))
        self.v = {}
        for k, d in PRINT_DEFAULTS.items():
            val = cfg.get(k, d)
            if isinstance(d, bool):
                var = tk.BooleanVar(value=bool(val))
            else:
                var = tk.StringVar(value=str(val if val is not None else d))
            var.trace_add("write", lambda *a, k=k: self._changed(k))
            self.v[k] = var
        self.v_src = tk.StringVar()
        self.v_status = tk.StringVar(value="")
        self.v_sheet = tk.StringVar(value="")
        self.v_info = tk.StringVar(value="")
        self.v_summary = tk.StringVar(value="")
        self._build()
        self._sync_choice_widgets()
        if self.printing:
            self.root.after(300, self.refresh_printers)
        self.refresh_sources(select=cfg.get("folder") or None)

    # ================= config =================

    def cfg(self):
        out = {}
        for k, d in PRINT_DEFAULTS.items():
            raw = self.v[k].get()
            if isinstance(d, bool):
                out[k] = bool(raw)
            elif isinstance(d, int):
                try:
                    out[k] = int(float(raw))
                except ValueError:
                    out[k] = d
            elif isinstance(d, float):
                out[k] = _num(raw, d)
            else:
                out[k] = raw
        return out

    def settings(self):
        return {"print": self.cfg(), "print_defaults_v": 2, "print_presets": self.user_presets,
                "devmodes": self.devmodes}

    def _changed(self, key):
        if key in LAYOUT_KEYS and not self._applying:
            name = self.v["preset"].get()
            if name != "Custom":
                vals = preset_values(name, self.user_presets)
                cur = self.cfg()
                if any(str(cur[k]) != str(type(PRINT_DEFAULTS[k])(vals[k])) for k in LAYOUT_KEYS):
                    self._applying = True
                    self.v["preset"].set("Custom")
                    self._applying = False
        if key in ("folder", "subfolders", "include_tokens", "include_backs", "order"):
            self._later("reload", 150, self.reload_cards)
        elif key in ("printer", "driver_paper", "driver_media", "orientation"):
            self._later("printer", 200, self.refresh_printer_page)
        if key == "paper":
            self._toggle_custom_paper()
        if key == "size_mode":
            self._toggle_size_mode()
        if key in ("mark_color", "label_color"):
            self._paint_swatches()
        if key in ("fill", "fill_card"):
            self._sync_fill_widgets()
        self._later("redraw", 120, self.redraw)

    def _later(self, name, ms, fn):
        if self._jobs.get(name):
            self.root.after_cancel(self._jobs[name])
        self._jobs[name] = self.root.after(ms, fn)

    # ================= layout of the tab =================

    def _build(self):
        f = self.frame
        src = ttk.Frame(f)
        src.pack(fill="x", padx=10, pady=(10, 4))
        ttk.Label(src, text="Print from:").pack(side="left")
        self.cb_src = ttk.Combobox(src, textvariable=self.v_src, state="readonly", width=46)
        self.cb_src.pack(side="left", padx=6)
        self.cb_src.bind("<<ComboboxSelected>>", self._src_picked)
        ttk.Button(src, text="Other folder\u2026", command=self._browse_folder).pack(side="left")
        ttk.Button(src, text="Refresh", command=lambda: self.refresh_sources(select=self.v["folder"].get())).pack(
            side="left", padx=4)
        ttk.Button(src, text="Open folder", command=self._open_src).pack(side="left")
        self.lbl_src = ttk.Label(src, text="", style="Hint.TLabel")
        self.lbl_src.pack(side="left", padx=8)

        pw = ttk.Panedwindow(f, orient="horizontal")
        pw.pack(fill="both", expand=True, padx=10, pady=(4, 10))
        left = ttk.Notebook(pw)
        right = ttk.Frame(pw)
        pw.add(left, weight=3)
        pw.add(right, weight=2)
        self.sub = left
        tabs = [ttk.Frame(left) for _ in range(4)]
        for t, name in zip(tabs, ("Cards", "Layout", "Marks & extras", "Printer & output")):
            left.add(t, text=f" {name} ")
        self._build_cards(tabs[0])
        self._build_layout(self._scrollable(tabs[1]))
        self._build_marks(self._scrollable(tabs[2]))
        self._build_output(self._scrollable(tabs[3]))
        self._build_preview(right)

    def _scrollable(self, parent):
        canvas = tk.Canvas(parent, highlightthickness=0, borderwidth=0)
        sb = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        def wheel(e):
            if e.widget.winfo_toplevel() is self.root and str(e.widget).startswith(str(canvas)):
                canvas.yview_scroll(int(-e.delta / 120) if e.delta else (1 if e.num == 5 else -1), "units")
        canvas.bind_all("<MouseWheel>", wheel, add="+")
        canvas.bind_all("<Button-4>", wheel, add="+")
        canvas.bind_all("<Button-5>", wheel, add="+")
        try:
            canvas.configure(background=ttk.Style().lookup("TFrame", "background") or "#f0f0f0")
        except tk.TclError:
            pass
        return inner

    # ---- small widget helpers ----
    def _num_field(self, parent, row, col, label, key, lo, hi, inc, unit="mm", width=7):
        ttk.Label(parent, text=label).grid(row=row, column=col, sticky="w", padx=(8, 4), pady=2)
        box = ttk.Frame(parent)
        box.grid(row=row, column=col + 1, sticky="w", pady=2)
        ttk.Spinbox(box, from_=lo, to=hi, increment=inc, textvariable=self.v[key], width=width).pack(side="left")
        if unit:
            ttk.Label(box, text=unit, style="Hint.TLabel").pack(side="left", padx=(3, 8))
        return box

    def _choice(self, parent, key, mapping, width=18):
        """A readonly combobox showing labels for stored keys."""
        var = tk.StringVar()
        cb = ttk.Combobox(parent, textvariable=var, values=list(mapping.values()), state="readonly", width=width)

        def pick(_e=None):
            for k, lab in mapping.items():
                if lab == var.get():
                    self.v[key].set(k)
        cb.bind("<<ComboboxSelected>>", pick)
        self._choices = getattr(self, "_choices", [])
        self._choices.append((key, mapping, var))
        return cb

    def _sync_choice_widgets(self):
        for key, mapping, var in getattr(self, "_choices", []):
            cur = self.v[key].get()
            var.set(mapping.get(cur, next(iter(mapping.values()))))
        self._sync_corner()
        self._toggle_custom_paper()
        self._toggle_size_mode()
        self._paint_swatches()

    # ---- Cards ----
    def _build_cards(self, t):
        top = ttk.Frame(t)
        top.pack(fill="x", padx=8, pady=(8, 2))
        for key, text in (("include_tokens", "Tokens"), ("include_backs", "Back faces"),
                          ("subfolders", "Subfolders")):
            ttk.Checkbutton(top, text=text, variable=self.v[key]).pack(side="left", padx=(0, 10))
        ttk.Label(top, text="Order:").pack(side="left", padx=(6, 4))
        self._choice(top, "order", ORDER_LABELS, 18).pack(side="left")

        tf = ttk.Frame(t)
        tf.pack(fill="both", expand=True, padx=8, pady=4)
        self.tree = ttk.Treeview(tf, columns=("use", "card", "copies", "kind"), show="headings", selectmode="extended")
        for col, w, txt, anchor in (("use", 46, "Print", "center"), ("card", 250, "Card", "w"),
                                    ("copies", 60, "Copies", "center"), ("kind", 70, "Type", "w")):
            self.tree.heading(col, text=txt)
            self.tree.column(col, width=w, anchor=anchor, stretch=(col == "card"))
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("off", foreground="#9a9a9a")
        self.tree.bind("<Button-1>", self._tree_click)
        self.tree.bind("<Double-1>", self._tree_double)
        self.tree.bind("<space>", lambda e: self._toggle(self.tree.selection()))
        self.tree.bind("<plus>", lambda e: self._bump(1))
        self.tree.bind("<KP_Add>", lambda e: self._bump(1))
        self.tree.bind("<minus>", lambda e: self._bump(-1))
        self.tree.bind("<KP_Subtract>", lambda e: self._bump(-1))

        btns = ttk.Frame(t)
        btns.pack(fill="x", padx=8, pady=(2, 2))
        ttk.Button(btns, text="Check all", command=lambda: self._check_all(True)).pack(side="left")
        ttk.Button(btns, text="Uncheck all", command=lambda: self._check_all(False)).pack(side="left", padx=4)
        ttk.Button(btns, text="\u2212 1 copy", width=8, command=lambda: self._bump(-1)).pack(side="left", padx=(10, 0))
        ttk.Button(btns, text="+ 1 copy", width=8, command=lambda: self._bump(1)).pack(side="left", padx=4)
        ttk.Button(btns, text="Set copies\u2026", command=self._set_copies).pack(side="left")
        ttk.Button(btns, text="Reset", command=self._reset_state).pack(side="right")

        fill = ttk.Frame(t)
        fill.pack(fill="x", padx=8, pady=(6, 2))
        ttk.Label(fill, text="Fill empty slots on the last sheet with").pack(side="left")
        self._choice(fill, "fill", FILL_LABELS, 24).pack(side="left", padx=4)
        self.fill_card_box = ttk.Frame(fill)
        self.cb_fill_card = ttk.Combobox(self.fill_card_box, state="readonly", width=24)
        self.cb_fill_card.pack(side="left")
        self.cb_fill_card.bind("<<ComboboxSelected>>", self._fill_card_picked)
        ttk.Button(self.fill_card_box, text="Image\u2026", command=self._fill_card_browse).pack(side="left", padx=3)
        self.btn_get_basics = ttk.Button(fill, text="Get basic lands", command=self.get_basics)
        bottom = ttk.Frame(t)
        bottom.pack(fill="x", padx=8, pady=(2, 4))
        ttk.Label(bottom, text="Start on slot").pack(side="left")
        ttk.Spinbox(bottom, from_=1, to=64, textvariable=self.v["start_slot"], width=4).pack(side="left", padx=4)
        ttk.Label(bottom, text="of the first sheet (to finish a part-used sheet)", style="Hint.TLabel").pack(side="left")
        ttk.Label(t, textvariable=self.v_summary, style="Banner.TLabel").pack(anchor="w", padx=8, pady=(0, 4))
        ttk.Label(t, style="Hint.TLabel", text="Click a tick to include or skip a card. Double-click the copies "
                  "to change them, or select rows and press + / -.").pack(anchor="w", padx=8, pady=(0, 8))

    def _build_layout(self, t):
        pr = ttk.LabelFrame(t, text=" Preset ")
        pr.pack(fill="x", padx=8, pady=(8, 4))
        self.cb_preset = ttk.Combobox(pr, textvariable=self.v["preset"], state="readonly", width=44)
        self.cb_preset.pack(side="left", padx=8, pady=6)
        self.cb_preset.bind("<<ComboboxSelected>>", lambda e: self.apply_preset(self.v["preset"].get()))
        ttk.Button(pr, text="Save as…", command=self.save_preset).pack(side="left")
        ttk.Button(pr, text="Delete", command=self.delete_preset).pack(side="left", padx=4)
        self._fill_presets()

        pa = ttk.LabelFrame(t, text=" Paper ")
        pa.pack(fill="x", padx=8, pady=4)
        ttk.Label(pa, text="Size").grid(row=0, column=0, sticky="w", padx=(8, 4), pady=3)
        ttk.Combobox(pa, textvariable=self.v["paper"], values=list(PAPER_SIZES), state="readonly",
                     width=16).grid(row=0, column=1, sticky="w")
        ttk.Label(pa, text="Orientation").grid(row=0, column=2, sticky="w", padx=(12, 4))
        self._choice(pa, "orientation", ORIENT_LABELS, 11).grid(row=0, column=3, sticky="w")
        self.custom_box = ttk.Frame(pa)
        self.custom_box.grid(row=1, column=0, columnspan=4, sticky="w")
        self._num_field(self.custom_box, 0, 0, "Width", "custom_w", 20, 1000, 1)
        self._num_field(self.custom_box, 0, 2, "Height", "custom_h", 20, 1000, 1)
        ttk.Checkbutton(pa, text="When printing, use the page size the printer driver reports (best for borderless)",
                        variable=self.v["page_from_driver"]).grid(row=2, column=0, columnspan=4, sticky="w", padx=8, pady=(2, 6))

        mg = ttk.LabelFrame(t, text=" Margins ")
        mg.pack(fill="x", padx=8, pady=4)
        self._num_field(mg, 0, 0, "Top", "margin_t", 0, 200, 0.5)
        self._num_field(mg, 0, 2, "Bottom", "margin_b", 0, 200, 0.5)
        self._num_field(mg, 1, 0, "Left", "margin_l", 0, 200, 0.5)
        self._num_field(mg, 1, 2, "Right", "margin_r", 0, 200, 0.5)
        ttk.Button(mg, text="Same as top", command=self._margins_same).grid(row=0, column=4, rowspan=2, padx=8)

        gr = ttk.LabelFrame(t, text=" Cards on the sheet ")
        gr.pack(fill="x", padx=8, pady=4)
        ttk.Radiobutton(gr, text="Fit the grid into the margins", value="fit",
                        variable=self.v["size_mode"]).grid(row=0, column=0, columnspan=4, sticky="w", padx=8, pady=(4, 0))
        ttk.Radiobutton(gr, text="Exact card size", value="exact",
                        variable=self.v["size_mode"]).grid(row=1, column=0, columnspan=4, sticky="w", padx=8)
        self._num_field(gr, 2, 0, "Columns", "cols", 0, 20, 1, unit="")
        self._num_field(gr, 2, 2, "Rows", "rows", 0, 20, 1, unit="")
        self.exact_box = ttk.Frame(gr)
        self.exact_box.grid(row=3, column=0, columnspan=4, sticky="w")
        self._num_field(self.exact_box, 0, 0, "Card width", "card_w", 10, 400, 0.5)
        self._num_field(self.exact_box, 0, 2, "Card height", "card_h", 10, 400, 0.5)
        self.lbl_auto = ttk.Label(gr, style="Hint.TLabel", text="")
        self.lbl_auto.grid(row=4, column=0, columnspan=4, sticky="w", padx=8)
        self._num_field(gr, 5, 0, "Gap across", "gap_x", 0, 50, 0.5)
        self._num_field(gr, 5, 2, "Gap down", "gap_y", 0, 50, 0.5)
        self._num_field(gr, 6, 0, "Scale across", "scale_x", 50, 150, 0.1, unit="%")
        self._num_field(gr, 6, 2, "Scale down", "scale_y", 50, 150, 0.1, unit="%")
        ttk.Label(gr, text="Align across").grid(row=7, column=0, sticky="w", padx=(8, 4), pady=2)
        self._choice(gr, "align_h", ALIGN_H, 9).grid(row=7, column=1, sticky="w")
        ttk.Label(gr, text="Align down").grid(row=7, column=2, sticky="w", padx=(8, 4))
        self._choice(gr, "align_v", ALIGN_V, 9).grid(row=7, column=3, sticky="w")
        self._num_field(gr, 8, 0, "Nudge right", "offset_x", -50, 50, 0.1)
        self._num_field(gr, 8, 2, "Nudge down", "offset_y", -50, 50, 0.1)
        ttk.Label(gr, style="Hint.TLabel", justify="left",
                  text="Card size 63 x 88 mm is standard Magic size. Nudge moves everything to correct a printer\n"
                       "that prints off-centre. Scale is set for you by the calibration sheet.").grid(
            row=9, column=0, columnspan=5, sticky="w", padx=8, pady=(4, 8))

    # ---- Marks & extras ----
    def _build_marks(self, t):
        mk = ttk.LabelFrame(t, text=" Cut marks ")
        mk.pack(fill="x", padx=8, pady=(8, 4))
        ttk.Checkbutton(mk, text="Draw cut marks in the empty margins (never between or over cards)",
                        variable=self.v["marks"]).grid(row=0, column=0, columnspan=4, sticky="w", padx=8, pady=(4, 2))
        self._num_field(mk, 1, 0, "Length", "mark_len", 0, 100, 0.5)
        self._num_field(mk, 1, 2, "Gap from cards", "mark_gap", 0, 20, 0.5)
        self._num_field(mk, 2, 0, "Thickness", "mark_width", 0.05, 2, 0.05)
        ttk.Label(mk, text="Colour").grid(row=2, column=2, sticky="w", padx=(8, 4))
        self.sw_mark = tk.Label(mk, text="      ", relief="solid", borderwidth=1, cursor="hand2")
        self.sw_mark.grid(row=2, column=3, sticky="w")
        self.sw_mark.bind("<Button-1>", lambda e: self._pick_color("mark_color"))
        ttk.Label(mk, style="Hint.TLabel", text="Length 0 = run the marks all the way to the paper edge.").grid(
            row=3, column=0, columnspan=4, sticky="w", padx=8, pady=(2, 6))

        cf = ttk.LabelFrame(t, text=" Card corners ")
        cf.pack(fill="x", padx=8, pady=4)
        ttk.Label(cf, text="Fill the rounded corners").grid(row=0, column=0, sticky="w", padx=(8, 4), pady=4)
        self.v_corner = tk.StringVar()
        self.cb_corner = ttk.Combobox(cf, textvariable=self.v_corner, state="readonly", width=14,
                                      values=list(CORNER_LABELS.values()) + ["Custom colour…"])
        self.cb_corner.grid(row=0, column=1, sticky="w")
        self.cb_corner.bind("<<ComboboxSelected>>", self._corner_pick)
        ttk.Label(cf, style="Hint.TLabel", text="Scryfall images have rounded corners (white in JPGs, see-through "
                  "in PNGs).\nFilling them stops white nubs where cards meet. Black suits black-bordered cards.").grid(row=1, column=0, columnspan=3, sticky="w", padx=8, pady=(0, 6))

        ex = ttk.LabelFrame(t, text=" Extras ")
        ex.pack(fill="x", padx=8, pady=4)
        ttk.Checkbutton(ex, text="Turn sideways images (planes, some battles) to fit the card slot",
                        variable=self.v["rotate_sideways"]).grid(row=0, column=0, columnspan=4, sticky="w", padx=8, pady=(4, 2))
        ttk.Checkbutton(ex, text="Sheet label in the bottom margin (deck name, sheet number)",
                        variable=self.v["label"]).grid(row=1, column=0, columnspan=4, sticky="w", padx=8)
        self._num_field(ex, 2, 0, "Label size", "label_size", 4, 20, 0.5, unit="pt")
        ttk.Label(ex, text="Colour").grid(row=2, column=2, sticky="w", padx=(8, 4))
        self.sw_label = tk.Label(ex, text="      ", relief="solid", borderwidth=1, cursor="hand2")
        self.sw_label.grid(row=2, column=3, sticky="w", pady=(0, 6))
        self.sw_label.bind("<Button-1>", lambda e: self._pick_color("label_color"))

    # ---- Printer & output ----
    def _build_output(self, t):
        out = ttk.LabelFrame(t, text=" When I press the button ")
        out.pack(fill="x", padx=8, pady=(8, 4))
        for i, (k, lab) in enumerate(OUTPUT_LABELS.items()):
            rb = ttk.Radiobutton(out, text=lab, value=k, variable=self.v["output"])
            rb.grid(row=i, column=0, columnspan=4, sticky="w", padx=8, pady=1)
            if (k.startswith("print") and not self.printing) or (k == "images" and not self.can_images):
                rb.state(["disabled"])
        ttk.Label(out, text="Image type").grid(row=4, column=0, sticky="w", padx=(26, 4), pady=(4, 6))
        ttk.Combobox(out, textvariable=self.v["img_format"], values=["png", "jpg"], state="readonly",
                     width=6).grid(row=4, column=1, sticky="w", pady=(4, 6))
        ttk.Label(out, text="Resolution").grid(row=4, column=2, sticky="w", padx=(12, 4))
        ttk.Combobox(out, textvariable=self.v["img_dpi"], values=["150", "300", "600"], width=6).grid(
            row=4, column=3, sticky="w")
        notes = []
        if not self.printing:
            notes.append("Direct printing needs Windows, or CUPS (the 'lp' command) on Linux / macOS.")
        if not self.can_images:
            notes.append("Sheet images need Windows, or poppler-utils (pdftoppm) on Linux.")
        if notes:
            ttk.Label(out, style="Hint.TLabel", justify="left", text="\n".join(notes) + "\nSaving a PDF always works."
                      ).grid(row=5, column=0, columnspan=4, sticky="w", padx=8, pady=(0, 6))

        pr = ttk.LabelFrame(t, text=" Printer ")
        pr.pack(fill="x", padx=8, pady=4)
        ttk.Label(pr, text="Printer").grid(row=0, column=0, sticky="w", padx=(8, 4), pady=3)
        self.cb_printer = ttk.Combobox(pr, textvariable=self.v["printer"], state="readonly", width=34)
        self.cb_printer.grid(row=0, column=1, columnspan=2, sticky="w")
        ttk.Button(pr, text="Refresh", command=self.refresh_printers).grid(row=0, column=3, padx=6)
        text = ("Printer settings\u2026 (borderless, photo paper, quality)" if self.win or not self.cups
                else "Printer settings\u2026 (opens CUPS in your browser)")
        self.btn_driver = ttk.Button(pr, text=text, command=self.driver_dialog)
        self.btn_driver.grid(row=1, column=0, columnspan=4, sticky="w", padx=8, pady=3)
        ttk.Label(pr, text="Paper").grid(row=2, column=0, sticky="w", padx=(8, 4), pady=3)
        self.v_dpaper = tk.StringVar(value=DRIVER_DEFAULT)
        self.cb_dpaper = ttk.Combobox(pr, textvariable=self.v_dpaper, state="readonly", width=34)
        self.cb_dpaper.grid(row=2, column=1, columnspan=3, sticky="w")
        self.cb_dpaper.bind("<<ComboboxSelected>>", lambda e: self._driver_pick("driver_paper", self.papers, self.v_dpaper))
        ttk.Label(pr, text="Media type").grid(row=3, column=0, sticky="w", padx=(8, 4), pady=3)
        self.v_dmedia = tk.StringVar(value=DRIVER_DEFAULT)
        self.cb_dmedia = ttk.Combobox(pr, textvariable=self.v_dmedia, state="readonly", width=34)
        self.cb_dmedia.grid(row=3, column=1, columnspan=3, sticky="w")
        self.cb_dmedia.bind("<<ComboboxSelected>>", lambda e: self._driver_pick("driver_media", self.medias, self.v_dmedia))
        row = 4
        if self.cups and not self.win:
            ttk.Label(pr, text="Extra lp options").grid(row=4, column=0, sticky="w", padx=(8, 4), pady=3)
            ttk.Entry(pr, textvariable=self.v["lp_options"], width=36).grid(row=4, column=1, columnspan=3, sticky="w")
            row = 5
        self.lbl_page = ttk.Label(pr, style="Hint.TLabel", text="", justify="left")
        self.lbl_page.grid(row=row, column=0, columnspan=4, sticky="w", padx=8, pady=(2, 6))
        if not self.printing:
            for w in (self.cb_printer, self.btn_driver, self.cb_dpaper, self.cb_dmedia):
                w.state(["disabled"])
            self.lbl_page.config(text="No printing system found on this computer.")

        cal = ttk.LabelFrame(t, text=" Calibration (for exact-size printing) ")
        cal.pack(fill="x", padx=8, pady=4)
        b = ttk.Frame(cal)
        b.grid(row=0, column=0, columnspan=4, sticky="w", padx=8, pady=(6, 2))
        self.btn_cal_print = ttk.Button(b, text="Print calibration sheet", command=lambda: self.calibration("print"))
        self.btn_cal_print.pack(side="left")
        if not self.printing:
            self.btn_cal_print.state(["disabled"])
        ttk.Button(b, text="Save calibration PDF\u2026", command=lambda: self.calibration("pdf")).pack(side="left", padx=6)
        self.v_meas_h, self.v_meas_v = tk.StringVar(), tk.StringVar()
        self.lbl_meas_h = ttk.Label(cal, text="Horizontal line measured")
        self.lbl_meas_h.grid(row=1, column=0, sticky="w", padx=(8, 4), pady=2)
        ttk.Entry(cal, textvariable=self.v_meas_h, width=8).grid(row=1, column=1, sticky="w")
        self.lbl_meas_v = ttk.Label(cal, text="Vertical line measured")
        self.lbl_meas_v.grid(row=2, column=0, sticky="w", padx=(8, 4), pady=2)
        ttk.Entry(cal, textvariable=self.v_meas_v, width=8).grid(row=2, column=1, sticky="w")
        ttk.Button(cal, text="Apply", command=self.apply_calibration).grid(row=1, column=2, rowspan=2, padx=8)
        ttk.Label(cal, style="Hint.TLabel", justify="left",
                  text="Print the sheet with your usual paper and settings, measure both lines in mm,\n"
                       "type them in and press Apply. Not needed for the Brother preset.").grid(
            row=3, column=0, columnspan=4, sticky="w", padx=8, pady=(2, 8))

    def _build_preview(self, t):
        nav = ttk.Frame(t)
        nav.pack(fill="x", padx=(8, 0), pady=(0, 4))
        ttk.Button(nav, text="◀", width=3, command=lambda: self.go_sheet(-1)).pack(side="left")
        ttk.Label(nav, textvariable=self.v_sheet, width=16, anchor="center").pack(side="left", padx=4)
        ttk.Button(nav, text="▶", width=3, command=lambda: self.go_sheet(1)).pack(side="left")
        self.canvas = tk.Canvas(t, background="#8f8f96", highlightthickness=0, width=320, height=420)
        self.canvas.pack(fill="both", expand=True, padx=(8, 0))
        self.canvas.bind("<Configure>", lambda e: self._later("redraw", 60, self.redraw))
        ttk.Label(t, textvariable=self.v_info, style="Hint.TLabel", wraplength=330, justify="left").pack(
            fill="x", padx=(8, 0), pady=(4, 2))
        act = ttk.Frame(t)
        act.pack(fill="x", padx=(8, 0), pady=(4, 0))
        self.btn_go = ttk.Button(act, text="Save PDF…", style="Go.TButton", command=self.run_output)
        self.btn_go.pack(side="left")
        self.btn_stop = ttk.Button(act, text="Stop", command=self.stop, state="disabled")
        self.btn_stop.pack(side="left", padx=6)
        self.bar = ttk.Progressbar(t, mode="determinate")
        self.bar.pack(fill="x", padx=(8, 0), pady=(6, 2))
        ttk.Label(t, textvariable=self.v_status, wraplength=330, justify="left").pack(fill="x", padx=(8, 0))

    # ================= cards =================

    def add_download(self, deck, rows, folder=None):
        """A download run finished: list its folder and show it."""
        self.refresh_sources(select=folder)

    def begin_download_run(self):
        self.state.clear()

    def deck_folders(self):
        """Every folder in the Scrybe save folder that holds card images, newest first."""
        out = self.app.v_out.get().strip()
        found = []
        if out and os.path.isdir(out):
            if _has_images(out, deep=False):
                found.append(("(Scrybe save folder)", out, os.path.getmtime(out)))
            for name in os.listdir(out):
                path = os.path.join(out, name)
                if os.path.isdir(path) and not name.startswith(".") and _has_images(path):
                    found.append((name, path, os.path.getmtime(path)))
        found.sort(key=lambda x: -x[2])
        return [(label, path) for label, path, _ in found]

    def refresh_sources(self, select=None):
        choices = self.deck_folders()
        known = {os.path.normcase(os.path.abspath(p)) for _, p in choices}
        for extra in [select, self.v["folder"].get()]:
            if extra and os.path.isdir(extra) and os.path.normcase(os.path.abspath(extra)) not in known:
                choices.append((f"{os.path.basename(os.path.normpath(extra))}  (other folder)", extra))
                known.add(os.path.normcase(os.path.abspath(extra)))
        self.choices = choices
        self.cb_src.config(values=[lab for lab, _ in choices])
        target = select or self.v["folder"].get()
        pick = next((i for i, (_, p) in enumerate(choices)
                     if target and os.path.normcase(os.path.abspath(p)) == os.path.normcase(os.path.abspath(target))),
                    0 if choices else None)
        if pick is None:
            self.v_src.set("")
            self.v["folder"].set("")
            self.lbl_src.config(text="Nothing downloaded yet - use the Scrape tab, or pick another folder.")
        else:
            self.v_src.set(choices[pick][0])
            if self.v["folder"].get() != choices[pick][1]:
                self.v["folder"].set(choices[pick][1])
            self.lbl_src.config(text=f"{len(choices)} deck folder(s)")
        self.reload_cards()

    def _src_picked(self, _e=None):
        lab = self.v_src.get()
        for label, path in self.choices:
            if label == lab:
                self.state.clear()
                self.v["folder"].set(path)
                return

    def _open_src(self):
        path = self.v["folder"].get()
        if path and os.path.isdir(path):
            open_path(path)

    def _browse_folder(self):
        d = filedialog.askdirectory(title="Folder of card images")
        if d:
            self.state.clear()
            self.refresh_sources(select=d)

    def reload_cards(self):
        c = self.cfg()
        folder = c["folder"].strip()
        cards = scan_print_folder(folder, c["subfolders"]) if folder and os.path.isdir(folder) else []
        self.all_cards = cards
        if not c["include_tokens"]:
            cards = [x for x in cards if x.kind != "token"]
        if not c["include_backs"]:
            cards = [x for x in cards if x.kind != "back"]
        for x in cards:
            if x.path in self.state:
                x.checked, x.copies = self.state[x.path]
        if c["order"] == "az":
            cards.sort(key=lambda x: x.name.lower())
        elif c["order"] == "kind":
            cards.sort(key=lambda x: {"card": 0, "back": 1, "token": 2}.get(x.kind, 0))
        self.cards = cards
        self._fill_tree()
        self._sync_fill_widgets()
        self.sheet_no = 0
        self.redraw()

    def _fill_tree(self, keep=None):
        self.tree.delete(*self.tree.get_children())
        for i, x in enumerate(self.cards):
            self.tree.insert("", "end", iid=str(i), values=("\u2714" if x.checked else "\u2014", x.name, x.copies,
                                                            {"card": "Card", "token": "Token", "back": "Back"}.get(x.kind, "Card")),
                             tags=() if x.checked and x.copies else ("off",))
        if keep:
            self.tree.selection_set([k for k in keep if self.tree.exists(k)])
        if not self.cards:
            msg = ("Download a deck on the Scrape tab, or choose another folder of card images."
                   if not self.v["folder"].get() else "No JPG or PNG images in that folder.")
            self.tree.insert("", "end", iid="empty", values=("", msg, "", ""), tags=("off",))

    def _touch(self, idxs):
        for i in idxs:
            x = self.cards[i]
            self.state[x.path] = (x.checked, x.copies)
        self._fill_tree(keep=[str(i) for i in idxs])
        self.redraw()

    def _sel(self):
        return [int(i) for i in self.tree.selection() if i.isdigit()]

    def _tree_click(self, e):
        if self.tree.identify_region(e.x, e.y) == "cell" and self.tree.identify_column(e.x) == "#1":
            row = self.tree.identify_row(e.y)
            if row.isdigit():
                self._toggle([row])
                return "break"

    def _tree_double(self, e):
        if self.tree.identify_column(e.x) == "#3" and self.tree.identify_row(e.y).isdigit():
            self.tree.selection_set(self.tree.identify_row(e.y))
            self._set_copies()
            return "break"

    def _toggle(self, rows):
        idxs = [int(r) for r in rows if str(r).isdigit()]
        if not idxs:
            return
        new = not all(self.cards[i].checked for i in idxs)
        for i in idxs:
            self.cards[i].checked = new
        self._touch(idxs)

    def _check_all(self, on):
        for x in self.cards:
            x.checked = on
        self._touch(range(len(self.cards)))

    def _bump(self, d):
        idxs = self._sel()
        for i in idxs:
            self.cards[i].copies = max(0, self.cards[i].copies + d)
        if idxs:
            self._touch(idxs)
        return "break"

    def _set_copies(self):
        idxs = self._sel()
        if not idxs:
            messagebox.showinfo(APP_NAME, "Select one or more cards first.")
            return
        n = simpledialog.askinteger(APP_NAME, "Copies of each selected card:", parent=self.root,
                                    minvalue=0, maxvalue=999, initialvalue=self.cards[idxs[0]].copies)
        if n is not None:
            for i in idxs:
                self.cards[i].copies = n
            self._touch(idxs)

    def _reset_state(self):
        self.state.clear()
        self.reload_cards()

    # ================= presets & choices =================

    def _fill_presets(self):
        self.cb_preset.config(values=list(BUILTIN_PRESETS) + sorted(self.user_presets) + ["Custom"])

    def apply_preset(self, name):
        if name == "Custom":
            return
        vals = preset_values(name, self.user_presets)
        self._applying = True
        try:
            for k in LAYOUT_KEYS:
                v = vals[k]
                self.v[k].set(bool(v) if isinstance(PRINT_DEFAULTS[k], bool) else str(v))
            self.v["preset"].set(name)
        finally:
            self._applying = False
        self._sync_choice_widgets()
        self.redraw()

    def save_preset(self):
        name = simpledialog.askstring(APP_NAME, "Name for this layout preset:", parent=self.root)
        if not name or not name.strip():
            return
        name = name.strip()
        if name in BUILTIN_PRESETS or name == "Custom":
            messagebox.showinfo(APP_NAME, "That name is taken by a built-in preset - choose another.")
            return
        cur = self.cfg()
        self.user_presets[name] = {k: cur[k] for k in LAYOUT_KEYS}
        self._fill_presets()
        self._applying = True
        self.v["preset"].set(name)
        self._applying = False

    def delete_preset(self):
        name = self.v["preset"].get()
        if name not in self.user_presets:
            messagebox.showinfo(APP_NAME, "Only presets you saved yourself can be deleted.")
            return
        if messagebox.askyesno(APP_NAME, f"Delete the preset \"{name}\"?"):
            del self.user_presets[name]
            self._fill_presets()
            self.v["preset"].set("Custom")

    def _toggle_custom_paper(self):
        if hasattr(self, "custom_box"):
            (self.custom_box.grid if self.v["paper"].get() == "Custom" else self.custom_box.grid_remove)()

    def _toggle_size_mode(self):
        if hasattr(self, "lbl_auto"):
            fit = self.v["size_mode"].get() == "fit"
            self.lbl_auto.config(text="Card width / height set the shape (63 : 88); the grid is stretched to fill "
                                      "the margins." if fit else "Columns or rows 0 = as many as fit.")

    def _margins_same(self):
        t = self.v["margin_t"].get()
        for k in ("margin_r", "margin_b", "margin_l"):
            self.v[k].set(t)

    def _sync_corner(self):
        cur = (self.v["corner_fill"].get() or "").lower()
        self.v_corner.set(CORNER_LABELS.get(cur, f"Custom {cur}"))

    def _corner_pick(self, _e=None):
        lab = self.v_corner.get()
        for k, v in CORNER_LABELS.items():
            if v == lab:
                self.v["corner_fill"].set(k)
                return
        from tkinter import colorchooser
        res = colorchooser.askcolor(color=self.v["corner_fill"].get() or "#000000", parent=self.root)
        if res and res[1]:
            self.v["corner_fill"].set(res[1])
        self._sync_corner()

    def _pick_color(self, key):
        from tkinter import colorchooser
        res = colorchooser.askcolor(color=self.v[key].get() or "#000000", parent=self.root)
        if res and res[1]:
            self.v[key].set(res[1])

    def _paint_swatches(self):
        for key, w in (("mark_color", getattr(self, "sw_mark", None)), ("label_color", getattr(self, "sw_label", None))):
            if w is not None:
                try:
                    w.config(background=self.v[key].get() or "#000000")
                except tk.TclError:
                    pass

    # ================= printer =================

    def refresh_printers(self):
        backend = self.win or self.cups
        if not backend:
            return
        try:
            names = backend.printers()
            default = backend.default_printer()
        except Exception as e:
            self.lbl_page.config(text=f"Couldn't list printers: {e}")
            return
        self.cb_printer.config(values=names)
        cur = self.v["printer"].get()
        if cur not in names:
            brother = next((n for n in names if "t520" in n.lower() or "brother" in n.lower()), "")
            self.v["printer"].set(brother or default or (names[0] if names else ""))
        self.refresh_printer_page()

    def _devmode(self, prompt_hwnd=None):
        """Windows: the printer's settings (DEVMODE bytes). Elsewhere: None."""
        import base64
        p = self.v["printer"].get()
        if not (self.win and p):
            return None
        saved = self.devmodes.get(p)
        saved = base64.b64decode(saved) if saved else None
        c = self.cfg()
        paper = int(c["driver_paper"]) if str(c["driver_paper"]).isdigit() else 0
        media = int(c["driver_media"]) if str(c["driver_media"]).isdigit() else 0
        return self.win.devmode(p, saved, c["orientation"], paper, media, prompt_hwnd)

    def send_to_printer(self, pages, page_w, page_h, title):
        """Print sheets on whichever printing system this computer has (called from a worker)."""
        c = self.cfg()
        if self.win:
            self.win.print_pages(c["printer"], self._dm, pages, title)
        else:
            self.cups.print_pages(c["printer"], pages, page_w, page_h, title, c["driver_paper"],
                                  c["driver_media"], c["lp_options"])

    def refresh_printer_page(self):
        backend = self.win or self.cups
        if not backend:
            return
        p = self.v["printer"].get()
        self.printer_page = None
        if not p:
            self.lbl_page.config(text="No printer found.")
            return
        try:
            self.papers = backend.papers(p)
            self.medias = backend.media_types(p)
            self._fill_driver_box(self.cb_dpaper, self.v_dpaper, self.papers, "driver_paper")
            self._fill_driver_box(self.cb_dmedia, self.v_dmedia, self.medias, "driver_media")
            if self.win:
                dm = self._devmode()
                self.printer_page = self.win.page_info(p, dm)
                w, h, ox, oy = self.printer_page
                self.lbl_page.config(text=f"The driver reports a {w:.1f} x {h:.1f} mm page"
                                          + (" (borderless)." if ox < 0.5 and oy < 0.5 else
                                             f", printable from {ox:.1f} mm left / {oy:.1f} mm top."))
            else:
                self.lbl_page.config(text="Sheets are sent to CUPS as a PDF at 100% scale. For borderless, pick a\n"
                                          "borderless paper size above (if the driver offers one).")
        except Exception as e:
            self.lbl_page.config(text=f"Couldn't read the printer: {e}")
        self.redraw()

    def _fill_driver_box(self, cb, var, items, key):
        cb.config(values=[DRIVER_DEFAULT] + [n for _, n in items])
        cur = str(self.v[key].get())
        var.set(next((n for i, n in items if str(i) == cur), DRIVER_DEFAULT) if cur else DRIVER_DEFAULT)

    def _driver_pick(self, key, items, var):
        name = var.get()
        self.v[key].set(str(next((i for i, n in items if n == name), "")))

    def driver_dialog(self):
        import base64
        p = self.v["printer"].get()
        if not p:
            return
        if not self.win:
            import webbrowser
            webbrowser.open(f"http://localhost:631/printers/{urllib.parse.quote(p)}")
            return
        try:
            hwnd = int(self.root.wm_frame(), 16)
        except (tk.TclError, ValueError):
            hwnd = 0
        try:
            dm = self._devmode(prompt_hwnd=hwnd)
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Couldn't open the printer settings:\n{e}")
            return
        if dm:
            self.devmodes[p] = base64.b64encode(dm).decode()
            # the driver window is now the authority for paper and media
            self.v["driver_paper"].set("")
            self.v["driver_media"].set("")
            self.refresh_printer_page()

    # ================= sheets & preview =================

    def page_size(self, for_print=False):
        c = self.cfg()
        if (for_print or c["output"].startswith("print")) and c["page_from_driver"] and self.printer_page:
            return self.printer_page[0], self.printer_page[1]
        return paper_size(c)

    def layout(self, for_print=False):
        w, h = self.page_size(for_print)
        return Layout(self.cfg(), w, h)

    def sheets(self, layout, fill_mode=None):
        """([sheet, ...], prints, filled, empty) - each sheet a list of PrintCard or None."""
        seq = []
        for x in self.cards:
            if x.checked:
                seq += [x] * x.copies
        per = len(layout.slots)
        start = min(max(int(_num(self.v["start_slot"].get(), 1)) - 1, 0), per - 1)
        if not seq:
            return [], 0, 0, 0
        prints = len(seq)
        seq = [None] * start + seq
        empty = (-len(seq)) % per
        filler = self.fill_cards(empty, fill_mode) if empty else []
        seq += filler
        sheets = [seq[i:i + per] for i in range(0, len(seq), per)]
        return sheets, prints, len(filler), empty - len(filler)

    def title(self):
        folder = self.v["folder"].get()
        return os.path.basename(os.path.normpath(folder)) if folder else "Scrybe"

    def go_sheet(self, d):
        self.sheet_no += d
        self.redraw()

    def redraw(self):
        self._jobs["redraw"] = None
        out = self.v["output"].get()
        self.btn_go.config(text={"pdf": "Save PDF…", "images": "Save sheet images…",
                                 "print_confirm": "Print…", "print_all": "Print all"}.get(out, "Go"))
        cv = self.canvas
        cv.delete("all")
        try:
            lay = self.layout()
        except ValueError as e:
            self.v_info.set(str(e))
            self.v_sheet.set("")
            self.v_summary.set("")
            return
        sheets, prints, filled, empty = self.sheets(lay)
        n = max(1, len(sheets))
        self.sheet_no = min(max(self.sheet_no, 0), n - 1)
        cards = sheets[self.sheet_no] if sheets else []
        self.v_sheet.set(f"Sheet {self.sheet_no + 1} of {n}" if sheets else "No cards")
        checked = sum(1 for x in self.cards if x.checked and x.copies)
        extra = (f" \u00b7 +{filled} filler" if filled else "") + \
            (f" \u00b7 \u26a0 {empty} empty slot(s) on the last sheet" if empty else "")
        self.v_summary.set(f"{checked} card(s) ticked \u00b7 {prints} print(s) \u00b7 {len(sheets)} sheet(s) "
                           f"of {len(lay.slots)}{extra}")
        info = lay.describe()
        if lay.warnings:
            info = "⚠ " + " ".join(lay.warnings) + "\n" + info
        if out.startswith("print") and self.cfg()["page_from_driver"] and self.printer_page:
            info += f"\nPage from the printer driver: {lay.page_w:.1f} x {lay.page_h:.1f} mm."
        self.v_info.set(info)

        W, H = max(cv.winfo_width(), 50), max(cv.winfo_height(), 50)
        s = min((W - 24) / lay.page_w, (H - 24) / lay.page_h)
        ox, oy = (W - lay.page_w * s) / 2, (H - lay.page_h * s) / 2
        X = lambda v: ox + v * s
        Y = lambda v: oy + v * s
        cv.create_rectangle(X(0) + 3, Y(0) + 3, X(lay.page_w) + 3, Y(lay.page_h) + 3, fill="#5c5c63", outline="")
        cv.create_rectangle(X(0), Y(0), X(lay.page_w), Y(lay.page_h), fill="white", outline="#444")
        cv.create_rectangle(X(lay.ml), Y(lay.mt), X(lay.page_w - lay.mr), Y(lay.page_h - lay.mb),
                            outline="#8fb3e0", dash=(3, 3))
        label = f"{self.title()} - sheet {self.sheet_no + 1}/{n}"
        for op in sheet_ops(lay, cards, label):
            kind = op[0]
            if kind == "rect":
                _, x, y, w, h, color = op
                cv.create_rectangle(X(x), Y(y), X(x + w), Y(y + h), fill=color, outline="")
            elif kind == "image":
                _, path, x, y, w, h, rot, name = op
                img = self._thumb(path, int(w * s), int(h * s), rot)
                if img is not None:
                    cv.create_image(X(x + w / 2), Y(y + h / 2), image=img)
                else:
                    cv.create_rectangle(X(x) + 1, Y(y) + 1, X(x + w) - 1, Y(y + h) - 1, fill="#efe8d8", outline="#7c6f57")
                    cv.create_text(X(x + w / 2), Y(y + h / 2), text=name, width=max(20, w * s - 8),
                                   font=("Segoe UI", 7), fill="#3d3526")
            elif kind == "line":
                _, x1, y1, x2, y2, lw, color = op
                cv.create_line(X(x1), Y(y1), X(x2), Y(y2), fill=color, width=max(1, lw * s))
            elif kind == "poly":
                _, pts, color = op
                cv.create_polygon(*[v for px, py in pts for v in (X(px), Y(py))], fill=color, outline="")
            elif kind == "text":
                _, x, y, size, color, text, anchor = op
                cv.create_text(X(x), Y(y), text=text, fill=color,
                               font=("Arial", -max(4, int(round(size * 25.4 / 72 * s * 0.72)))))
        self.cv_scale = s

    def _thumb(self, path, tw, th, rotate):
        key = (path, tw, th, rotate)
        if key in self.thumbs:
            return self.thumbs[key]
        if len(self.thumbs) > 300:
            self.thumbs.clear()
        img = None
        size = image_size(path)
        sideways = bool(size and (size[0] > size[1]) != (tw > th))
        try:
            if self.win or magick_tool():
                cache = os.path.join(app_data_dir(), "thumbs")
                os.makedirs(cache, exist_ok=True)
                dest = os.path.join(cache, hashlib.sha1(f"{path}|{tw}|{th}|{sideways}|{rotate}|"
                                                         f"{os.path.getmtime(path)}".encode()).hexdigest()[:20] + ".png")
                if not os.path.exists(dest):
                    if self.win:
                        self.win.thumbnail(path, tw, th, dest, rotate=sideways and bool(rotate))
                    else:
                        magick_thumbnail(path, tw, th, dest, rotate=sideways and bool(rotate))
                img = tk.PhotoImage(file=dest)
            elif path.lower().endswith(".png") and not (sideways and rotate):
                full = tk.PhotoImage(file=path)
                f = max(1, -(-full.width() // max(1, tw)))
                img = full.subsample(f, f) if f > 1 else full
        except Exception:
            img = None
        self.thumbs[key] = img
        return img

    # ================= output =================

    def run_output(self):
        if self.busy:
            return
        c = self.cfg()
        mode = c["output"]
        try:
            lay = self.layout(for_print=mode.startswith("print"))
        except ValueError as e:
            messagebox.showerror(APP_NAME, str(e))
            return
        sheets, prints, filled, empty = self.sheets(lay)
        if not sheets:
            messagebox.showinfo(APP_NAME, "There's nothing ticked to print.")
            return
        if lay.warnings and not messagebox.askyesno(APP_NAME, lay.warnings[0] + "\n\nContinue anyway?"):
            return
        title = self.title()
        n = len(sheets)
        labels = [f"{title} - sheet {i}/{n}" for i in range(1, n + 1)]
        pages = [sheet_ops(lay, sh, lab) for sh, lab in zip(sheets, labels)]
        filled_last = None
        if empty:
            alt, _, alt_filled, alt_empty = self.sheets(lay, "deck_basics")
            if alt_filled and len(alt) == n:
                filled_last = sheet_ops(lay, alt[-1], labels[-1])
            if mode != "print_confirm":
                msg = (f"The last sheet has {empty} empty slot(s).\n\n"
                       + ("Yes: fill them with the deck's basic lands\nNo: leave them empty\n" if filled_last
                          else "Press OK to leave them empty.\n"))
                if filled_last:
                    ans = messagebox.askyesnocancel(APP_NAME, msg)
                    if ans is None:
                        return
                    if ans:
                        pages[-1] = filled_last
                elif not messagebox.askokcancel(APP_NAME, msg):
                    return
        if mode == "pdf":
            path = filedialog.asksaveasfilename(title="Save PDF", defaultextension=".pdf",
                                                initialfile=f"{safe_filename(title)} - print.pdf",
                                                filetypes=[("PDF", "*.pdf")])
            if path:
                self._start(self._job_pdf, path, pages, lay.page_w, lay.page_h, title)
        elif mode == "images":
            folder = filedialog.askdirectory(title="Save sheet images to")
            if folder:
                self._start(self._job_images, folder, pages, lay.page_w, lay.page_h, title, c)
        else:
            if not (self.printing and c["printer"]):
                messagebox.showerror(APP_NAME, "Choose a printer on the Printer & output tab first.")
                return
            try:
                self._dm = self._devmode()
            except Exception as e:
                messagebox.showerror(APP_NAME, f"Couldn't read the printer settings:\n{e}")
                return
            if mode == "print_all" and not messagebox.askyesno(
                    APP_NAME, f"Send {n} sheet(s) to {c['printer']}?\n\n"
                              "Make sure there's enough photo paper in the tray."):
                return
            self._start(self._job_print, c["printer"], pages, lay.page_w, lay.page_h, title,
                        mode == "print_confirm", empty, filled_last)

    def _start(self, fn, *args):
        self.busy = True
        self.cancel.clear()
        self.btn_go.state(["disabled"])
        self.btn_stop.state(["!disabled"])
        self.bar.config(value=0, maximum=1)
        threading.Thread(target=self._wrap, args=(fn,) + args, daemon=True).start()

    def _wrap(self, fn, *args):
        try:
            msg = fn(*args)
            self.post("print_done", msg or "Done.", None)
        except Exception as e:
            self.post("print_done", None, f"{type(e).__name__}: {e}")

    def post(self, *ev):
        self.app.events.put(ev)

    def stop(self):
        self.cancel.set()
        self.answer.put("stop")
        self.v_status.set("Stopping after the current sheet…")

    def _job_pdf(self, path, pages, pw, ph, title):
        pdf = PdfWriter(path, title)
        try:
            for i, ops in enumerate(pages, 1):
                if self.cancel.is_set():
                    pdf.abort()
                    return "Stopped - no PDF saved."
                self.post("print_progress", f"Writing sheet {i} of {len(pages)}…", i - 1, len(pages))
                pdf.add_page(pw, ph, ops)
            pdf.close()
        except Exception:
            pdf.abort()
            raise
        self.last_saved = path
        return f"Saved {len(pages)} sheet(s) to {path}"

    def _job_images(self, folder, pages, pw, ph, title, c):
        fmt = "jpg" if c["img_format"] == "jpg" else "png"
        dpi = max(72, min(1200, int(_num(c["img_dpi"], 300))))
        if not self.win:
            self.post("print_progress", f"Rendering {len(pages)} sheet(s) at {dpi} dpi\u2026", 0, 1)
            n = pdf_sheet_images(pages, pw, ph, dpi, folder, title, fmt)
            return f"Saved {n} sheet image(s) in {folder}"
        for i, ops in enumerate(pages, 1):
            if self.cancel.is_set():
                return f"Stopped after {i - 1} sheet(s)."
            self.post("print_progress", f"Rendering sheet {i} of {len(pages)} at {dpi} dpi\u2026", i - 1, len(pages))
            dest = os.path.join(folder, f"{safe_filename(title)} - sheet {i:02d}.{fmt}")
            self.win.save_page_image(ops, pw, ph, dpi, dest, fmt)
        self.last_saved = folder
        return f"Saved {len(pages)} sheet image(s) in {folder}"

    def _job_print(self, printer, pages, pw, ph, title, confirm, empty=0, filled_last=None):
        n, sent = len(pages), 0
        if not confirm:
            self.post("print_progress", f"Sending {n} sheet(s) to {printer}\u2026", 0, 1)
            self.send_to_printer(pages, pw, ph, f"Scrybe - {title}")
            return f"Sent {n} sheet(s) to {printer}."
        i = 0
        while i < n:
            if self.cancel.is_set():
                break
            while not self.answer.empty():
                self.answer.get_nowait()
            last_empty = empty if i == n - 1 else 0
            self.post("print_confirm", i + 1, n, last_empty, bool(filled_last))
            ans = self.answer.get()
            if ans == "stop" or self.cancel.is_set():
                break
            if ans == "skip":
                i += 1
                continue
            if ans == "fill" and filled_last:
                pages = pages[:-1] + [filled_last]
                ans = "print"
            batch = pages[i:] if ans == "all" else [pages[i]]
            self.post("print_progress", f"Printing sheet {i + 1}{'-' + str(n) if len(batch) > 1 else ''} of {n}\u2026", i, n)
            self.send_to_printer(batch, pw, ph, f"Scrybe - {title} - sheet {i + 1} of {n}")
            sent += len(batch)
            i += len(batch)
        return f"Sent {sent} of {n} sheet(s) to {printer}."

    def handle(self, ev):
        kind = ev[0]
        if kind == "print_progress":
            _, text, done, total = ev
            self.v_status.set(text)
            self.bar.config(maximum=max(total, 1), value=done)
        elif kind == "print_confirm":
            self.answer.put(self._confirm_dialog(*ev[1:]))
        elif kind == "print_done":
            _, msg, err = ev
            self.busy = False
            self.btn_go.state(["!disabled"])
            self.btn_stop.state(["disabled"])
            self.bar.config(value=self.bar.cget("maximum") if not err else 0)
            if err:
                self.v_status.set("Failed: " + err)
                messagebox.showerror(APP_NAME, err)
            else:
                self.v_status.set(msg)

    def _confirm_dialog(self, i, n, empty=0, can_fill=False):
        d = tk.Toplevel(self.root)
        d.title(APP_NAME)
        d.transient(self.root)
        d.resizable(False, False)
        result = {"v": "stop"}
        ttk.Label(d, text=f"Sheet {i} of {n}", font=("Segoe UI", 12, "bold")).pack(padx=20, pady=(16, 4))
        ttk.Label(d, text="Load a sheet of photo paper, then press Print.").pack(padx=20, pady=(0, 6))
        if empty:
            ttk.Label(d, text=f"\u26a0 This sheet has {empty} empty slot(s).", foreground="#b3261e").pack(padx=20, pady=(0, 8))
        row = ttk.Frame(d)
        row.pack(padx=16, pady=(4, 16))

        def done(v):
            result["v"] = v
            d.destroy()
        ttk.Button(row, text="Print", style="Go.TButton", command=lambda: done("print")).pack(side="left")
        if empty and can_fill:
            ttk.Button(row, text="Fill with basic lands and print", command=lambda: done("fill")).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="Skip this sheet", command=lambda: done("skip")).pack(side="left", padx=6)
        if i < n:
            ttk.Button(row, text="Print the rest without asking", command=lambda: done("all")).pack(side="left")
        ttk.Button(row, text="Stop", command=lambda: done("stop")).pack(side="left", padx=(6, 0))
        d.protocol("WM_DELETE_WINDOW", lambda: done("stop"))
        d.update_idletasks()
        d.geometry(f"+{self.root.winfo_rootx() + 120}+{self.root.winfo_rooty() + 160}")
        d.grab_set()
        d.focus_set()
        d.bind("<Return>", lambda e: done("print"))
        self.root.wait_window(d)
        return result["v"]

    # ================= calibration =================

    def calibration(self, how):
        if how == "pdf":
            w, h = paper_size(self.cfg())
            ops, hl, vl = calibration_ops(w, h)
            path = filedialog.asksaveasfilename(title="Save calibration PDF", defaultextension=".pdf",
                                                initialfile="Scrybe calibration.pdf", filetypes=[("PDF", "*.pdf")])
            if path:
                pdf = PdfWriter(path, "Scrybe calibration")
                pdf.add_page(w, h, ops)
                pdf.close()
                self.v_status.set(f"Saved {path}. Print it at 100% / actual size, not 'fit to page'.")
        else:
            c = self.cfg()
            if not (self.printing and c["printer"]):
                messagebox.showerror(APP_NAME, "Choose a printer on the Printer & output tab first.")
                return
            w, h = self.page_size(for_print=True)
            ops, hl, vl = calibration_ops(w, h)
            try:
                self._dm = self._devmode()
            except Exception as e:
                messagebox.showerror(APP_NAME, str(e))
                return
            self._start(lambda: (self.send_to_printer([ops], w, h, "Scrybe calibration")
                                 or "Calibration sheet sent. Measure both lines once it's dry."))
        self.cal_lengths = (hl, vl)
        self.lbl_meas_h.config(text=f"Horizontal line measured (should be {hl:g} mm)")
        self.lbl_meas_v.config(text=f"Vertical line measured (should be {vl:g} mm)")

    def apply_calibration(self):
        hl, vl = getattr(self, "cal_lengths", None) or calibration_ops(*paper_size(self.cfg()))[1:]
        try:
            mh = float(self.v_meas_h.get().replace(",", "."))
            mv = float(self.v_meas_v.get().replace(",", "."))
            if not (0.5 * hl < mh < 1.5 * hl and 0.5 * vl < mv < 1.5 * vl):
                raise ValueError
        except ValueError:
            messagebox.showerror(APP_NAME, f"Type the two measurements in mm - about {hl:g} and {vl:g}.")
            return
        sx, sy = hl / mh * 100, vl / mv * 100
        self.v["scale_x"].set(f"{sx:.2f}")
        self.v["scale_y"].set(f"{sy:.2f}")
        msg = f"Scale set to {sx:.2f}% across and {sy:.2f}% down."
        if self.v["size_mode"].get() == "fit" and messagebox.askyesno(
                APP_NAME, msg + "\n\nCalibration is meant for 'Exact card size'. Switch to it now?"):
            self.v["size_mode"].set("exact")
        self.v_status.set(msg + " Save it as a preset to keep it with this printer.")

    def _sync_fill_widgets(self):
        if not hasattr(self, "fill_card_box"):
            return
        mode = self.v["fill"].get()
        if mode == "card":
            names = [x.name for x in self.all_cards]
            self.cb_fill_card.config(values=names)
            cur = self.v["fill_card"].get()
            self.cb_fill_card.set(os.path.splitext(os.path.basename(cur))[0] if cur else "")
            self.fill_card_box.pack(side="left", padx=4)
        else:
            self.fill_card_box.pack_forget()
        if mode in ("deck_basics", "even_basics") and not find_basics_pack(*self.app.filter_quality()):
            self.btn_get_basics.pack(side="left", padx=4)
        else:
            self.btn_get_basics.pack_forget()

    def _fill_card_picked(self, _e=None):
        name = self.cb_fill_card.get()
        card = next((x for x in self.all_cards if x.name == name), None)
        if card:
            self.v["fill_card"].set(card.path)

    def _fill_card_browse(self):
        f = filedialog.askopenfilename(title="Card image to fill with",
                                       filetypes=[("Card images", "*.jpg *.jpeg *.png"), ("All files", "*.*")])
        if f:
            self.v["fill_card"].set(f)

    def fill_cards(self, n, mode=None):
        """`n` cards for the empty slots on the last sheet, per the chosen fill mode."""
        mode = mode or self.v["fill"].get()
        if n <= 0 or mode == "off":
            return []
        rng = random.Random(42)                    # stable, so the preview matches the print
        if mode == "card":
            path = self.v["fill_card"].get()
            if path and os.path.exists(path):
                return [PrintCard(path, os.path.splitext(os.path.basename(path))[0], 1, "fill")] * n
            return []
        if mode == "tokens":
            toks = [x for x in self.all_cards if x.kind == "token"]
            return [PrintCard(toks[i % len(toks)].path, toks[i % len(toks)].name, 1, "fill") for i in range(n)] if toks else []
        # basic lands: the deck's own mix, or all five evenly
        weights = OrderedDict()
        if mode == "deck_basics":
            for x in self.cards:
                m = BASIC_RE.match(x.name)
                if m and x.checked:
                    t = m.group(1).title()
                    weights[t] = weights.get(t, 0) + x.copies
        if not weights:
            weights = OrderedDict((t, 1) for t in BASIC_TYPES[:5])
        pack = find_basics_pack(*self.app.filter_quality())
        own = {}
        for x in self.all_cards:
            m = BASIC_RE.match(x.name)
            if m:
                own.setdefault(m.group(1).title(), []).append(x.path)
        total = sum(weights.values())
        alloc = {t: int(n * w / total) for t, w in weights.items()}
        rest = sorted(weights, key=lambda t: -(n * weights[t] / total - alloc[t]))
        for t in rest[:n - sum(alloc.values())]:
            alloc[t] += 1
        out = []
        for t, k in alloc.items():
            pool = list(pack.get(t) or own.get(t) or [])
            if not pool:
                continue
            rng.shuffle(pool)
            out += [PrintCard(pool[i % len(pool)], os.path.splitext(os.path.basename(pool[i % len(pool)]))[0], 1, "fill")
                    for i in range(k)]
        rng.shuffle(out)
        return out

    def get_basics(self):
        """Download the basic-land pack now (it normally comes with the card data)."""
        if self.busy:
            return
        s = self.app._collect_settings()
        opts = Options(**{k: s[k] for k in s if k != "out_dir"})

        def emit(*ev):
            if ev[0] == "progress":
                self.post("print_progress", ev[3], ev[1], ev[2])
            elif ev[0] == "status":
                self.post("print_progress", ev[1], 0, 1)
            elif ev[0] == "issue":
                self.app.events.put(ev)

        def job():
            eng = Engine(opts, emit, self.cancel, self.app.index_cache)
            folder = eng.ensure_basics(eng.prepare_source())
            self.root.after(0, self._sync_fill_widgets)
            self.root.after(0, self.redraw)
            return "Basic lands are ready." if folder else "Couldn't get the basic lands - check your connection."
        self._start(job)



# ---------- Decks tab ----------

DECK_SOURCES = OrderedDict([
    (COLLECTION, "Adromedary's own Commander decks and the Ultimate MTG Cube, shipped with Scrybe. Works offline."),
    ("My Decks", "Decks you saved with Save to My Decks, or .txt files you put in the My Decks folder. Works offline."),
    ("EDHREC", "Average Commander decks built from thousands of real lists, with budget and theme versions."),
    ("Archidekt", "Search millions of public decks by name, format, colours and power bracket."),
    ("MTGGoldfish", "The current metagame for each format, with meta share and price."),
    ("MTGTop8", "Recent tournament top 8 decks by format."),
    ("Link or paste", "Load a deck link (Archidekt, Moxfield, MTGGoldfish, MTGTop8, TappedOut, Deckstats) "
                      "or paste a decklist you copied anywhere."),
])
COLOR_MODES = OrderedDict([("exact", "exactly"), ("includes", "including"), ("atmost", "at most")])
EDHREC_PERIODS = OrderedDict([("week", "This week"), ("month", "This month"), ("year", "This year")])
MY_FORMATS = ["Any", "Commander", "Cube", "Constructed"]
OPEN_SITES = OrderedDict([("Moxfield", "https://www.moxfield.com/decks/public"), ("Archidekt", "https://archidekt.com/search/decks"),
                          ("TappedOut", "https://tappedout.net/mtg-decks/"), ("MTGDecks", "https://mtgdecks.net/"),
                          ("AetherHub", "https://aetherhub.com/Metagame/"), ("Deckstats", "https://deckstats.net/decks/search/")])


PREVIEW_W, PREVIEW_H = 250, 349      # card preview on the Decks tab (63 x 88 ratio)


class DecksTab:
    def __init__(self, app, frame):
        self.app, self.root, self.frame = app, app.root, frame
        c = dict(app.s.get("decks") or {})
        self.v_source = tk.StringVar(value=c.get("source") if c.get("source") in DECK_SOURCES else COLLECTION)
        self.v_text = tk.StringVar(value=c.get("text", ""))
        self.v_myfmt = tk.StringVar(value=c.get("myfmt", "Any"))
        self.v_cmode = tk.StringVar(value=COLOR_MODES.get(c.get("cmode"), "exactly"))
        self.colors = {k: tk.BooleanVar(value=k in (c.get("colors") or "")) for k in "WUBRGC"}
        self.v_variant = tk.StringVar(value=EDHREC_VARIANTS.get(c.get("variant", ""), "Average deck"))
        self.v_theme = tk.StringVar(value="")
        self.v_period = tk.StringVar(value=EDHREC_PERIODS.get(c.get("period", "week"), "This week"))
        self.v_afmt = tk.StringVar(value=ARCHIDEKT_FORMATS.get(c.get("afmt", "3"), "Commander"))
        self.v_bracket = tk.StringVar(value=c.get("bracket", "Any"))
        self.v_sort = tk.StringVar(value=ARCHIDEKT_SORTS.get(c.get("sort", "-viewCount"), "Most viewed"))
        self.v_keep = tk.BooleanVar(value=bool(c.get("keep_printings", False)))
        self.v_gfmt = tk.StringVar(value=GOLDFISH_FORMATS.get(c.get("gfmt", "modern"), "Modern"))
        self.v_tfmt = tk.StringVar(value=TOP8_FORMATS.get(c.get("tfmt", "MO"), "Modern"))
        self.v_events = tk.StringVar(value=str(c.get("events", 3)))
        self.v_link = tk.StringVar()
        self.v_status = tk.StringVar(value="")
        self.rows, self.current, self.current_row = [], None, None
        self.req = 0
        self.page = 1
        self.index = None
        self.image = None
        self._themes_for = None
        self._build()
        self.root.after(300, self.load_index)
        self._source_changed()

    # ---------- settings ----------
    def settings(self):
        inv = lambda d, lab, dflt: next((k for k, v in d.items() if v == lab), dflt)
        return {"decks": {
            "source": self.v_source.get(), "text": self.v_text.get(), "myfmt": self.v_myfmt.get(),
            "cmode": inv(COLOR_MODES, self.v_cmode.get(), "exact"),
            "colors": "".join(k for k, v in self.colors.items() if v.get()),
            "variant": inv(EDHREC_VARIANTS, self.v_variant.get(), ""), "period": inv(EDHREC_PERIODS, self.v_period.get(), "week"),
            "afmt": inv(ARCHIDEKT_FORMATS, self.v_afmt.get(), "3"), "bracket": self.v_bracket.get(),
            "sort": inv(ARCHIDEKT_SORTS, self.v_sort.get(), "-viewCount"), "keep_printings": self.v_keep.get(),
            "gfmt": inv(GOLDFISH_FORMATS, self.v_gfmt.get(), "modern"), "tfmt": inv(TOP8_FORMATS, self.v_tfmt.get(), "MO"),
            "events": self.v_events.get()}}

    # ---------- layout ----------
    def _build(self):
        f = self.frame
        top = ttk.Frame(f)
        top.pack(fill="x", padx=10, pady=(10, 2))
        ttk.Label(top, text="Source:").pack(side="left")
        cb = ttk.Combobox(top, textvariable=self.v_source, values=list(DECK_SOURCES), state="readonly", width=24)
        cb.pack(side="left", padx=6)
        cb.bind("<<ComboboxSelected>>", lambda e: self._source_changed())
        self.lbl_about = ttk.Label(top, text="", style="Hint.TLabel")
        self.lbl_about.pack(side="left", padx=6)
        self.filters = ttk.Frame(f)
        self.filters.pack(fill="x", padx=10, pady=(2, 0))
        self.filters2 = ttk.Frame(f)
        self.filters2.pack(fill="x", padx=10, pady=(2, 4))

        pw = ttk.Panedwindow(f, orient="horizontal")
        pw.pack(fill="both", expand=True, padx=10, pady=(2, 4))
        left, mid, right = ttk.Frame(pw), ttk.Frame(pw), ttk.Frame(pw)
        pw.add(left, weight=3)
        pw.add(mid, weight=3)
        pw.add(right, weight=0)

        def _sashes():
            w = pw.winfo_width()
            right_w = PREVIEW_W + 24
            pw.sashpos(1, max(500, w - right_w))
            pw.sashpos(0, max(300, (w - right_w) * 47 // 100))
        self.root.after(250, _sashes)

        # left: the deck browser
        tf = ttk.Frame(left)
        tf.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(tf, columns=("title", "detail", "fmt", "colors"), show="headings", selectmode="browse")
        for col, w, txt in (("title", 130, "Deck"), ("detail", 120, "Details"), ("fmt", 68, "Format"),
                            ("colors", 52, "Colours")):
            self.tree.heading(col, text=txt)
            self.tree.column(col, width=w, minwidth=40, anchor="w", stretch=col in ("title", "detail"))
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._row_selected())
        self.tree.bind("<Double-1>", lambda e: self.send_to_scrape())
        lb = ttk.Frame(left)
        lb.pack(fill="x", pady=(4, 0))
        self.btn_more = ttk.Button(lb, text="More results", command=lambda: self.search(more=True))
        ttk.Label(lb, textvariable=self.v_status, style="Hint.TLabel", wraplength=360).pack(side="left")

        # middle: the decklist and what to do with it
        body = ttk.Frame(mid)
        body.pack(fill="both", expand=True, padx=(6, 0))
        self.text = tk.Text(body, wrap="none", font=("Consolas", 10), width=34, height=12, cursor="arrow")
        tsb = ttk.Scrollbar(body, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=tsb.set)
        self.text.pack(side="left", fill="both", expand=True)
        tsb.pack(side="right", fill="y")
        act = ttk.Frame(mid)
        act.pack(fill="x", padx=(6, 0), pady=(6, 0))
        act2 = ttk.Frame(mid)
        act2.pack(fill="x", padx=(6, 0), pady=(4, 0))

        # right: name, notes and warnings on top of a large card preview
        side = ttk.Frame(right)
        side.pack(fill="both", expand=True, padx=(8, 0))
        self.head_text = tk.Text(side, width=10, height=9, wrap="word", relief="flat", borderwidth=0,
                                 font=("Segoe UI", 9), background=self.root.cget("background") if WIN else "#f4f4f4")
        hsb = ttk.Scrollbar(side, orient="vertical", command=self.head_text.yview)
        self.head_text.configure(yscrollcommand=hsb.set)
        self.img_canvas = tk.Canvas(side, width=PREVIEW_W, height=PREVIEW_H, background="#2b2b30",
                                    highlightthickness=0)
        self.img_canvas.pack(side="bottom", pady=(6, 0))
        self.curve = tk.Canvas(side, width=PREVIEW_W, height=86, highlightthickness=0,
                               background=self.root.cget("background") if WIN else "#f4f4f4")
        self.curve.pack(side="bottom", fill="x", pady=(4, 0))
        hsb.pack(side="right", fill="y")
        self.head_text.pack(side="top", fill="both", expand=True)

        for t in (self.head_text, self.text):
            t.tag_configure("h1", font=("Segoe UI", 13, "bold"))
            t.tag_configure("h2", font=("Segoe UI", 9, "bold"), foreground="#1d5fa8")
            t.tag_configure("muted", foreground="#666666")
            t.tag_configure("warn", foreground="#b3261e")
            t.tag_configure("card", foreground="#202020")
        self.text.tag_bind("card", "<Button-1>", self._card_clicked)
        self.text.tag_bind("card", "<Enter>", lambda e: self.text.config(cursor="hand2"))
        self.text.tag_bind("card", "<Leave>", lambda e: self.text.config(cursor="arrow"))
        self.actions = {}
        for key, text, fn in (("send", "Send to Scrape", self.send_to_scrape),
                              ("download", "Download images", lambda: self.send_to_scrape(start=True)),
                              ("copy", "Copy list", self.copy_list), ("save", "Save .txt\u2026", self.save_txt),
                              ("mine", "Save to My Decks", self.save_mine), ("web", "Open website", self.open_web),
                              ("delete", "Delete", self.delete_mine)):
            b = ttk.Button(act if key in ("send", "download", "copy") else act2, text=text, command=fn,
                           style="Go.TButton" if key == "download" else "TButton")
            b.pack(side="left", padx=(0, 4))
            self.actions[key] = b
        self.head_text.insert("end", "Pick a deck on the left to preview it.\n", "h2")
        self.head_text.insert("end", "Its list appears in the middle; its notes, curve and warnings here, above "
                                     "the card preview. Click a card name to see the card. Double-click a deck "
                                     "to send it to Scrape.", "muted")
        self.head_text.config(state="disabled")
        self._draw_curve(None)
        self._set_actions()

    def _draw_curve(self, curve):
        """Mana curve as upright bars, mana value 0 to 7+ along the bottom."""
        c = self.curve
        c.delete("all")
        w, h = int(c.cget("width")), int(c.cget("height"))
        c.create_text(2, 2, text="Mana curve", anchor="nw", font=("Segoe UI", 8, "bold"), fill="#1d5fa8")
        if not curve or not any(curve):
            c.create_text(w // 2, h // 2 + 6, text="\u2014", fill="#999999")
            return
        top, bottom = 28, h - 14
        peak = max(curve) or 1
        slot = (w - 8) / len(curve)
        for i, n in enumerate(curve):
            x0 = 4 + i * slot + slot * 0.18
            x1 = 4 + (i + 1) * slot - slot * 0.18
            y0 = bottom - (bottom - top) * n / peak
            if n:
                c.create_rectangle(x0, y0, x1, bottom, fill="#3a6fb0", outline="")
            c.create_text((x0 + x1) / 2, y0 - 2, text=str(n), anchor="s", font=("Segoe UI", 8), fill="#333333")
            c.create_text((x0 + x1) / 2, h - 1, text=str(i) if i < len(curve) - 1 else f"{i}+", anchor="s",
                          font=("Segoe UI", 8), fill="#666666")
        c.create_line(2, bottom, w - 2, bottom, fill="#999999")

    def _colors_widget(self, parent):
        box = ttk.Frame(parent)
        ttk.Label(box, text="Colours").pack(side="left")
        for k in "WUBRGC":
            ttk.Checkbutton(box, text=k, variable=self.colors[k], command=self._filters_changed).pack(side="left")
        cm = ttk.Combobox(box, textvariable=self.v_cmode, values=list(COLOR_MODES.values()), state="readonly", width=9)
        cm.pack(side="left", padx=(4, 0))
        cm.bind("<<ComboboxSelected>>", lambda e: self._filters_changed())
        return box

    def _source_changed(self):
        src = self.v_source.get()
        self.lbl_about.config(text=DECK_SOURCES.get(src, ""))
        for w in self.filters.winfo_children() + self.filters2.winfo_children():
            w.destroy()
        f, f2 = self.filters, self.filters2
        go = lambda: self.search()
        if src in LOCAL_SOURCES:
            ttk.Label(f, text="Search").pack(side="left")
            e = ttk.Entry(f, textvariable=self.v_text, width=24)
            e.pack(side="left", padx=4)
            e.bind("<KeyRelease>", lambda ev: self._filters_changed())
            ttk.Label(f, text="Format").pack(side="left", padx=(8, 2))
            cb = ttk.Combobox(f, textvariable=self.v_myfmt, values=MY_FORMATS, state="readonly", width=12)
            cb.pack(side="left")
            cb.bind("<<ComboboxSelected>>", lambda ev: self._filters_changed())
            self._colors_widget(f).pack(side="left", padx=10)
            if src == "My Decks":
                ttk.Button(f, text="Open My Decks folder", command=lambda: open_path(my_decks_dir())).pack(side="right")
        elif src == "EDHREC":
            ttk.Label(f, text="Commander").pack(side="left")
            e = ttk.Entry(f, textvariable=self.v_text, width=22)
            e.pack(side="left", padx=4)
            e.bind("<Return>", lambda ev: go())
            ttk.Combobox(f, textvariable=self.v_variant, values=list(EDHREC_VARIANTS.values()), state="readonly",
                         width=12).pack(side="left", padx=4)
            ttk.Label(f, text="Theme").pack(side="left", padx=(6, 2))
            self.cb_theme = ttk.Combobox(f, textvariable=self.v_theme, width=14)
            self.cb_theme.pack(side="left")
            self.cb_theme.bind("<<ComboboxSelected>>", lambda ev: self._theme_picked())
            ttk.Button(f, text="Search", command=go).pack(side="left", padx=8)
            ttk.Label(f2, text="No commander typed? Browse the top commanders of").pack(side="left")
            ttk.Combobox(f2, textvariable=self.v_period, values=list(EDHREC_PERIODS.values()), state="readonly",
                         width=10).pack(side="left", padx=4)
            self._colors_widget(f2).pack(side="left", padx=8)
        elif src == "Archidekt":
            ttk.Label(f, text="Search").pack(side="left")
            e = ttk.Entry(f, textvariable=self.v_text, width=18)
            e.pack(side="left", padx=4)
            e.bind("<Return>", lambda ev: go())
            ttk.Combobox(f, textvariable=self.v_afmt, values=list(ARCHIDEKT_FORMATS.values()), state="readonly",
                         width=12).pack(side="left", padx=2)
            ttk.Label(f, text="Bracket").pack(side="left", padx=(6, 2))
            ttk.Combobox(f, textvariable=self.v_bracket, values=["Any", "1", "2", "3", "4", "5"], state="readonly",
                         width=4).pack(side="left")
            ttk.Label(f, text="Sort").pack(side="left", padx=(8, 2))
            ttk.Combobox(f, textvariable=self.v_sort, values=list(ARCHIDEKT_SORTS.values()), state="readonly",
                         width=14).pack(side="left")
            ttk.Button(f, text="Search", command=go).pack(side="left", padx=8)
            self._colors_widget(f2).pack(side="left")
            ttk.Checkbutton(f2, text="Keep the deck's own printings (set codes)", variable=self.v_keep).pack(
                side="left", padx=12)
        elif src == "MTGGoldfish":
            ttk.Label(f, text="Format").pack(side="left")
            cb = ttk.Combobox(f, textvariable=self.v_gfmt, values=list(GOLDFISH_FORMATS.values()), state="readonly", width=12)
            cb.pack(side="left", padx=4)
            cb.bind("<<ComboboxSelected>>", lambda ev: go())
            self._colors_widget(f).pack(side="left", padx=10)
            ttk.Button(f, text="Load metagame", command=go).pack(side="left", padx=4)
        elif src == "MTGTop8":
            ttk.Label(f, text="Format").pack(side="left")
            cb = ttk.Combobox(f, textvariable=self.v_tfmt, values=list(TOP8_FORMATS.values()), state="readonly", width=16)
            cb.pack(side="left", padx=4)
            cb.bind("<<ComboboxSelected>>", lambda ev: go())
            ttk.Label(f, text="Latest events").pack(side="left", padx=(8, 2))
            ttk.Spinbox(f, from_=1, to=8, textvariable=self.v_events, width=3).pack(side="left")
            self._colors_widget(f).pack(side="left", padx=10)
            ttk.Button(f, text="Load decks", command=go).pack(side="left", padx=4)
        else:
            ttk.Label(f, text="Deck link").pack(side="left")
            e = ttk.Entry(f, textvariable=self.v_link, width=44)
            e.pack(side="left", padx=4)
            e.bind("<Return>", lambda ev: self.load_link())
            ttk.Button(f, text="Load link", command=self.load_link).pack(side="left")
            ttk.Button(f, text="Paste decklist from clipboard", command=self.paste_clipboard).pack(side="left", padx=6)
            ttk.Label(f, text="Open").pack(side="left", padx=(10, 2))
            site = ttk.Combobox(f, values=list(OPEN_SITES), state="readonly", width=11)
            site.pack(side="left")
            site.bind("<<ComboboxSelected>>", lambda ev: self._open_site(site.get()))
        self.btn_more.pack_forget()
        self.rows = []
        self._fill_rows()
        if src in LOCAL_SOURCES:
            self.search()
        elif src == "Link or paste":
            self.v_status.set("Paste a link above, or copy a decklist anywhere and press Paste from clipboard.")
        else:
            self.v_status.set("Press Search / Load to fetch decks.")

    def _filters_changed(self):
        if self.v_source.get() in LOCAL_SOURCES:
            self.search()
        elif self.rows and self.v_source.get() in ("MTGGoldfish", "MTGTop8"):
            self._fill_rows()                      # colour filter applies to what's loaded

    # ---------- searching ----------
    def _wanted_colors(self):
        return "".join(k for k, v in self.colors.items() if v.get())

    def _cmode(self):
        return next((k for k, v in COLOR_MODES.items() if v == self.v_cmode.get()), "exact")

    def search(self, more=False):
        src = self.v_source.get()
        if src in LOCAL_SOURCES:
            rows = my_decks(src == COLLECTION)
            text = self.v_text.get().strip().lower()
            fmt = self.v_myfmt.get()
            if text:
                rows = [r for r in rows if text in (r.title + " " + r.detail + " " + r.meta.get("text", "")).lower()]
            if fmt and fmt != "Any":
                rows = [r for r in rows if r.fmt == fmt]
            wanted = self._wanted_colors()
            if wanted:
                rows = [r for r in rows if colors_match(r.colors or ("C" if r.meta.get("colors_raw") == "C" else ""),
                                                        wanted, self._cmode())
                        or (wanted == "C" and r.meta.get("colors_raw") == "C")]
            self.rows = rows
            self._fill_rows()
            if src == "My Decks" and not rows and not (text or wanted or fmt != "Any"):
                self.v_status.set("No saved decks yet. Preview any deck and press Save to My Decks, or put "
                                  ".txt decklists in the My Decks folder.")
            else:
                self.v_status.set(f"{len(rows)} deck(s).")
            return
        if not more:
            self.page = 1
        else:
            self.page += 1
        self.req += 1
        req = self.req
        self.v_status.set("Searching…")
        params = self.settings()["decks"]
        wanted, cmode = self._wanted_colors(), self._cmode()
        text = self.v_text.get().strip()
        events = max(1, min(8, int(_num(self.v_events.get(), 3))))

        def work():
            try:
                more_avail = False
                if src == "EDHREC":
                    if text:
                        names = self._find_commanders(text)
                        if not names:
                            raise ValueError(f"No commander matches \"{text}\".")
                        rows = edhrec_commander_rows(names, params["variant"])
                    else:
                        rows = edhrec_top(params["period"], wanted)
                elif src == "Archidekt":
                    br = params["bracket"] if params["bracket"] != "Any" else ""
                    rows, more_avail = archidekt_search(text, params["afmt"], wanted, cmode, br, params["sort"], self.page)
                elif src == "MTGGoldfish":
                    rows = goldfish_meta(params["gfmt"])
                else:
                    rows = top8_decks(params["tfmt"], events)
                self.post("decks_rows", req, rows, more_avail, more, None)
            except Exception as e:
                self.post("decks_rows", req, [], False, more, f"{e}")
        threading.Thread(target=work, daemon=True).start()

    def _find_commanders(self, text):
        """Commander names matching what was typed - from the card data, or Scryfall's search."""
        q = norm(text)
        if self.index is not None:
            exact = self.index.by_name.get(q)
            if exact:
                return [exact[0].name]
        try:
            d = get_json(f"{API}/cards/search?" + urllib.parse.urlencode(
                {"q": f"is:commander {text} game:paper", "order": "edhrec"}))
            return [c["name"] for c in (d.get("data") or [])[:15]]
        except NotFound:
            return []

    def post(self, *ev):
        self.app.events.put(ev)

    def _visible_rows(self):
        wanted = self._wanted_colors()
        if self.v_source.get() in ("MTGGoldfish", "MTGTop8") and wanted:
            return [r for r in self.rows if colors_match(r.colors, wanted, self._cmode())]
        return self.rows

    def _fill_rows(self):
        self.tree.delete(*self.tree.get_children())
        for i, r in enumerate(self._visible_rows()):
            self.tree.insert("", "end", iid=str(i), values=(r.title, r.detail, r.fmt, r.colors or ""))

    # ---------- preview ----------
    def _row_selected(self):
        sel = self.tree.selection()
        if not sel or not sel[0].isdigit():
            return
        rows = self._visible_rows()
        if int(sel[0]) >= len(rows):
            return
        row = rows[int(sel[0])]
        self.current_row = row
        if row.source in LOCAL_SOURCES:
            dl = DeckList(row.title, row.meta["text"], row.source, row.fmt, "", row.meta.get("desc", ""),
                          row.meta.get("commander", ""), row.colors)
            self.show_deck(dl)
            return
        if row.source == "Pasted":
            self.show_deck(row.meta["deck"])
            return
        self.req += 1
        req = self.req
        self.v_status.set(f"Loading {row.title}…")
        variant = next((k for k, v in EDHREC_VARIANTS.items() if v == self.v_variant.get()), "")
        keep = self.v_keep.get()

        def work():
            try:
                if row.source == "EDHREC":
                    if "variant" not in row.meta:
                        row.meta["variant"] = variant
                    dl = edhrec_fetch(row)
                elif row.source == "Archidekt":
                    dl = archidekt_fetch(row, keep)
                elif row.source == "MTGGoldfish":
                    dl = goldfish_fetch(row)
                elif row.source == "MTGTop8":
                    dl = top8_fetch(row)
                else:
                    dl = fetch_link(row.url)
                self.post("decks_deck", req, dl, None)
            except Exception as e:
                self.post("decks_deck", req, None, f"{e}")
        threading.Thread(target=work, daemon=True).start()

    def _theme_picked(self):
        row = self.current_row
        if not (row and row.source == "EDHREC"):
            return
        theme = self.v_theme.get()
        slug = next((s for v, s, _ in getattr(self, "_themes", []) if v == theme), edhrec_slug(theme))
        new = edhrec_commander_rows([row.title if " - " not in row.title else row.title.split(" - ")[0]], "", theme)[0]
        new.key, new.meta["theme"] = row.key, slug
        new.detail = f"Average deck - {theme}"
        self.rows.insert(0, new)
        self._fill_rows()
        self.tree.selection_set("0")

    def show_deck(self, dl):
        self.current = dl
        a = analyse_deck(dl.text, self.index)
        ht, t = self.head_text, self.text
        for w in (ht, t):
            w.config(state="normal")
            w.delete("1.0", "end")
        ht.insert("end", dl.title + "\n", "h1")
        bits = [b for b in (dl.source, dl.fmt, a["colors"] or dl.colors) if b]
        ht.insert("end", " · ".join(bits) + "\n", "muted")
        if dl.commander or a["commander"]:
            ht.insert("end", "Commander: " + (", ".join(a["commander"]) or dl.commander) + "\n")
        n_main = a["total"] - sum(e.qty for e in a["sections"].get("commander", []))
        line = f"{a['total']} cards" + (f" ({n_main} + commander)" if a["commander"] else "")
        side = sum(e.qty for e in a["sections"].get("sideboard", []))
        if side:
            line += f" · sideboard {side}"
        if a["nonlands"]:
            line += f" · average mana value {a['cmc_sum'] / a['nonlands']:.2f}"
        if a["priced"]:
            line += f" · ≈ ${a['price']:,.0f}"
        ht.insert("end", line + "\n")
        if a["types"]:
            ht.insert("end", " \u00b7 ".join(f"{k} {v}" for k, v in a["types"].items()) + "\n", "muted")
        self._draw_curve(a["curve"] if a["nonlands"] else None)
        if dl.description:
            ht.insert("end", "\n")
            for ln in dl.description.strip().splitlines():
                head, sep, rest = ln.partition(":")
                if sep and len(head) < 20 and " " not in head.strip():
                    ht.insert("end", head + ": ", "h2")
                    ht.insert("end", rest.strip() + "\n")
                else:
                    ht.insert("end", ln + "\n")
        notes = [(label, items) for label, items in (
            ("Outside the commander's colour identity", a["off_identity"]), ("Un-set cards", a["funny"]),
            ("Not in the card data", a["unknown"])) if items]
        if notes or a["ub"]:
            ht.insert("end", "\n")
        for label, items in notes:
            ht.insert("end", f"\u26a0 {label}: " + ", ".join(items[:12]) + (" \u2026" if len(items) > 12 else "")
                      + "\n", "warn")
        if a["ub"]:
            ht.insert("end", f"\u2139 Only printed as Universes Beyond / D&D ({len(a['ub'])}): "
                      + ", ".join(a["ub"][:12]) + (" \u2026" if len(a["ub"]) > 12 else "") + "\n", "muted")
        if self.index is None:
            ht.insert("end", "Card types, curve, price and checks appear once the card data is loaded "
                             "(it downloads with your first image download).\n", "muted")
        if dl.url:
            ht.insert("end", dl.url + "\n", "muted")
        # the list itself, grouped
        names = {"commander": "Commander", "main": "Deck", "sideboard": "Sideboard", "maybe": "Maybeboard"}
        for sec, entries in a["sections"].items():
            groups = OrderedDict()
            if sec == "main" and self.index is not None:
                for e in entries:
                    ps = self.index.by_name.get(norm(e.name))
                    groups.setdefault(TYPE_FOLDERS.get(ps[0].ptype, "Other") if ps else "Other", []).append(e)
                order = ["Creatures", "Planeswalkers", "Battles", "Instants", "Sorceries", "Artifacts", "Enchantments",
                         "Other", "Lands"]
                groups = OrderedDict((k, groups[k]) for k in order if k in groups)
            else:
                groups[names.get(sec, sec.title())] = entries
            for g, es in groups.items():
                t.insert("end", f"{g} ({sum(e.qty for e in es)})\n", "h2")
                for e in es:
                    t.insert("end", f"{e.qty:>3} ", "muted")
                    t.insert("end", e.name + "\n", ("card", "c:" + e.name))
                t.insert("end", "\n")
        for w in (ht, t):
            w.config(state="disabled")
        self._set_actions()
        first = (a["commander"] or [e.name for e in a["entries"] if e.section == "main"] or [None])[0]
        if first:
            self.show_card(first)
        if dl.source == "EDHREC" and self.current_row is not None:
            self._load_themes(self.current_row.key)
        self.v_status.set(f"{dl.title}: {a['total']} cards.")

    def _load_themes(self, slug):
        if self._themes_for == slug or not hasattr(self, "cb_theme"):
            return
        self._themes_for = slug

        def work():
            try:
                self.post("decks_themes", slug, edhrec_themes(slug))
            except Exception:
                pass
        threading.Thread(target=work, daemon=True).start()

    def _card_clicked(self, e):
        idx = self.text.index(f"@{e.x},{e.y}")
        for tag in self.text.tag_names(idx):
            if tag.startswith("c:"):
                self.show_card(tag[2:])
                return

    def show_card(self, name):
        """Show a card's image in the preview (downloaded once, then cached)."""
        self.img_canvas.delete("all")
        self.img_canvas.create_text(PREVIEW_W // 2, PREVIEW_H // 2, text=name, fill="#dddddd",
                                    width=PREVIEW_W - 30, font=("Segoe UI", 10))
        self.req_img = getattr(self, "req_img", 0) + 1
        req = self.req_img
        mode, _q = self.app.filter_quality()

        def work():
            try:
                p = None
                if self.index is not None and norm(name) in self.index.by_name:
                    p = choose_best(self.index.by_name[norm(name)], mode, "newest")
                else:
                    card = get_json(f"{API}/cards/named?" + urllib.parse.urlencode({"fuzzy": name}))
                    p = make_print(card)
                if not p:
                    return
                use_png = not (WinPrint.get() or magick_tool())
                url = image_url(p.img, "png" if use_png else "normal")
                cache = os.path.join(app_data_dir(), "cardcache")
                os.makedirs(cache, exist_ok=True)
                path = os.path.join(cache, p.id + (".png" if use_png else ".jpg"))
                if not os.path.exists(path):
                    data = http_bytes(url)
                    with open(path, "wb") as fh:
                        fh.write(data)
                self.post("decks_image", req, path)
            except Exception:
                self.post("decks_image", req, None)
        threading.Thread(target=work, daemon=True).start()

    def _draw_image(self, path):
        img = None
        if path:
            try:
                win = WinPrint.get()
                if win or magick_tool():
                    dest = path + f".thumb{PREVIEW_W}.png"
                    if not os.path.exists(dest):
                        (win.thumbnail if win else magick_thumbnail)(path, PREVIEW_W, PREVIEW_H, dest)
                    img = tk.PhotoImage(file=dest)
                else:
                    full = tk.PhotoImage(file=path)
                    k = max(1, -(-full.width() // PREVIEW_W))
                    img = full.subsample(k, k)
            except Exception:
                img = None
        if img is not None:
            self.image = img
            self.img_canvas.delete("all")
            self.img_canvas.create_image(PREVIEW_W // 2, PREVIEW_H // 2, image=img)

    # ---------- events ----------
    def handle(self, ev):
        kind = ev[0]
        if kind == "decks_rows":
            _, req, rows, more_avail, appended, err = ev
            if req != self.req:
                return
            if err:
                self.v_status.set("⚠ " + err)
                if not appended:
                    self.rows = []
                    self._fill_rows()
                return
            self.rows = (self.rows + rows) if appended else rows
            self._fill_rows()
            if more_avail:
                self.btn_more.pack(side="right")
            else:
                self.btn_more.pack_forget()
            self.v_status.set(f"{len(self._visible_rows())} deck(s). Select one to preview it.")
        elif kind == "decks_deck":
            _, req, dl, err = ev
            if req != self.req:
                return
            if err:
                self.v_status.set("⚠ " + err)
                if "refused automated access" in err:
                    messagebox.showinfo(APP_NAME, f"{err}.\n\nOpen the deck in your browser, use the site's "
                                                  "Export / Copy option, then use Link or paste → Paste decklist "
                                                  "from clipboard.")
                return
            self.show_deck(dl)
        elif kind == "decks_image":
            _, req, path = ev
            if req == getattr(self, "req_img", 0):
                self._draw_image(path)
        elif kind == "decks_index":
            _, index, msg = ev
            if index is not None:
                self.index = index
                if self.current is not None:
                    self.show_deck(self.current)
        elif kind == "decks_themes":
            _, slug, themes = ev
            if hasattr(self, "cb_theme") and self.cb_theme.winfo_exists():
                self._themes = themes
                self.cb_theme.config(values=[t[0] for t in themes])

    # ---------- card data ----------
    def load_index(self):
        """Use the card data already on this computer (never downloads it by itself)."""
        def work():
            try:
                s = self.app.s
                bm = BulkManager(app_data_dir(), lambda *a: None, threading.Event())
                if s.get("source") == "local" and os.path.exists(s.get("local_bulk") or ""):
                    raw = s["local_bulk"]
                else:
                    meta = bm._meta()
                    raw = os.path.join(app_data_dir(), meta.get("file", "")) if meta.get("file") else ""
                if not raw or not os.path.exists(raw):
                    return
                st = os.stat(raw)
                key = (os.path.abspath(raw), st.st_size, int(st.st_mtime))
                index = self.app.index_cache.get(key)
                if index is None:
                    index = bm.load_index(raw)
                    self.app.index_cache.clear()
                    self.app.index_cache[key] = index
                self.post("decks_index", index, "")
            except Exception as e:
                self.post("decks_index", None, str(e))
        threading.Thread(target=work, daemon=True).start()

    # ---------- links & paste ----------
    def load_link(self):
        url = self.v_link.get().strip()
        if not url:
            return
        self.req += 1
        req = self.req
        self.v_status.set("Loading link…")

        def work():
            try:
                dl = fetch_link(url)
                self.post("decks_deck", req, dl, None)
                self.root.after(0, lambda: self._add_pasted(dl))
            except Exception as e:
                self.post("decks_deck", req, None, f"{e}")
        threading.Thread(target=work, daemon=True).start()

    def paste_clipboard(self):
        try:
            text = self.root.clipboard_get()
        except tk.TclError:
            text = ""
        if not text.strip():
            messagebox.showinfo(APP_NAME, "The clipboard is empty. Copy a decklist first.")
            return
        if re.match(r"^\s*https?://", text):
            self.v_link.set(text.strip())
            self.load_link()
            return
        if not looks_like_decklist(text):
            messagebox.showinfo(APP_NAME, "That doesn't look like a decklist (lines like \"1 Sol Ring\").")
            return
        name = simpledialog.askstring(APP_NAME, "Name for this deck:", parent=self.root) or "Pasted deck"
        dl = DeckList(name, text, "Pasted", "", "")
        self._add_pasted(dl)
        self.show_deck(dl)

    def _add_pasted(self, dl):
        self.rows.insert(0, DeckRow("Pasted", dl.title, dl.source or "", dl.fmt, "", meta={"deck": dl}, url=dl.url))
        self._fill_rows()

    def _open_site(self, name):
        import webbrowser
        webbrowser.open(OPEN_SITES.get(name, ""))

    # ---------- actions ----------
    def _set_actions(self):
        has = self.current is not None
        for k, b in self.actions.items():
            on = has
            if k == "web":
                on = has and bool(self.current.url)
            if k == "delete":
                on = has and self.current_row is not None and self.current_row.source == "My Decks" \
                    and not self.current_row.meta.get("builtin")
            if k == "mine":
                on = has and self.current.source != "My Decks"
            b.state(["!disabled"] if on else ["disabled"])

    def send_to_scrape(self, start=False):
        if self.current is None:
            return
        app = self.app
        app.clear_input()
        app.text.insert("1.0", self.current.text)
        app.v_deckname.set(safe_filename(self.current.title)[:80])
        app.nb.select(app.tab_deck)
        app.v_status.set(f"Loaded \"{self.current.title}\" from {self.current.source}. Press Download when ready.")
        if start:
            app.start()

    def copy_list(self):
        if self.current is not None:
            self.root.clipboard_clear()
            self.root.clipboard_append(self.current.text)
            self.v_status.set("Decklist copied.")

    def save_txt(self):
        if self.current is None:
            return
        f = filedialog.asksaveasfilename(defaultextension=".txt", filetypes=[("Decklist", "*.txt")],
                                         initialfile=safe_filename(self.current.title) + ".txt")
        if f:
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(self.current.text)
            self.v_status.set(f"Saved {f}")

    def save_mine(self):
        if self.current is None:
            return
        a = analyse_deck(self.current.text, self.index)
        if not self.current.commander and a["commander"]:
            self.current.commander = ", ".join(a["commander"])
        path = save_my_deck(self.current, a["colors"] or self.current.colors)
        self.v_status.set(f"Saved to My Decks: {os.path.basename(path)}")

    def delete_mine(self):
        row = self.current_row
        if not (row and row.source == "My Decks" and not row.meta.get("builtin")):
            return
        if messagebox.askyesno(APP_NAME, f"Delete \"{row.title}\" from My Decks?"):
            try:
                os.remove(row.key)
            except OSError as e:
                messagebox.showerror(APP_NAME, str(e))
            self.current = None
            self.search()

    def open_web(self):
        if self.current is not None and self.current.url:
            import webbrowser
            webbrowser.open(self.current.url)


def main():
    if tk is None:
        print("Tkinter isn't available in this Python installation.")
        sys.exit(1)
    if sys.platform.startswith("win"):
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Adromedary.Scrybe")
        except Exception:
            pass
    root = tk.Tk()
    ScrybeApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
